#!/usr/bin/env python3
"""OAuth-protected Streamable HTTP passthrough for Exa's hosted MCP server.

Unlike the sibling services in this repository, this one wraps no CLI binary:
Exa ships no CLI, and its official MCP server is itself a remote HTTP service.
So this is a proxy. Every tool is fetched from https://mcp.exa.ai/mcp at request
time and forwarded verbatim -- names, descriptions, and schemas are never
redeclared here, which is what keeps "usage identical to the official MCP" true
even after Exa changes its API.

What this deployment adds on top of the upstream server:
  * The Exa API key lives here, server-side, so no client ever needs one and
    none of them hit the anonymous free tier's rate limits.
  * Inbound access is gated on GitHub OAuth plus a login allowlist, or on a
    static bearer token for clients that cannot perform the OAuth dance.
"""
from __future__ import annotations

import argparse
import asyncio
import hmac
import json
import logging
import os
import re
import secrets
import time
from urllib.parse import urlparse

import anyio
from cryptography.fernet import Fernet
from fastmcp.client import Client
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.server.auth import AccessToken, AuthContext, MultiAuth, TokenVerifier
from fastmcp.server.auth.jwt_issuer import JWTIssuer
from fastmcp.server.auth.oauth_proxy.models import (
    JTIMapping,
    ProxyDCRClient,
    RefreshTokenMetadata,
    RotatedRefreshToken,
    _hash_token,
)
from fastmcp.server.auth.oauth_proxy.upstream import OAuthError
from fastmcp.server.auth.providers.github import GitHubProvider
from fastmcp.server.middleware import AuthMiddleware, CallNext, Middleware, MiddlewareContext
from mcp.server.auth.provider import TokenError
from mcp.shared.auth import OAuthToken
from pydantic import AnyHttpUrl, ConfigDict, TypeAdapter
from starlette.routing import Route
from fastmcp.server.providers.proxy import FastMCPProxy, ProxyClient
from key_value.aio.stores.redis import RedisStore
from key_value.aio.wrappers.encryption import FernetEncryptionWrapper

LOGGER = logging.getLogger("exa_mcp")

BASE_URL_ENV = "EXA_MCP_BASE_URL"
GITHUB_CLIENT_ID_ENV = "EXA_MCP_GITHUB_CLIENT_ID"
GITHUB_CLIENT_SECRET_ENV = "EXA_MCP_GITHUB_CLIENT_SECRET"
GITHUB_USERS_ENV = "EXA_MCP_GITHUB_USERS"
JWT_SIGNING_KEY_ENV = "EXA_MCP_JWT_SIGNING_KEY"
STORAGE_KEY_ENV = "EXA_MCP_STORAGE_KEY"
REDIS_PASSWORD_ENV = "EXA_MCP_REDIS_PASSWORD"
REDIS_HOST_ENV = "EXA_MCP_REDIS_HOST"
STATIC_TOKENS_ENV = "EXA_MCP_STATIC_TOKENS"
UPSTREAM_URL_ENV = "EXA_MCP_UPSTREAM_URL"
UPSTREAM_TOOLS_ENV = "EXA_MCP_UPSTREAM_TOOLS"
BOOT_PROBE_ENV = "EXA_MCP_BOOT_PROBE"
API_KEY_ENV = "EXA_API_KEY"

SCOPES = ["read:user"]

CLAUDE_CODE_CLIENT_ID = "https://claude.ai/oauth/claude-code-client-metadata"
CLAUDE_CODE_REDIRECT_URI_PATTERN = "http://localhost:*"
WORKBUDDY_REDIRECT_URI = "workbuddy://workbuddy/mcp/custom-mcp%3Aexa-pro/oauth/callback"
GROK_REDIRECT_URI = "https://grok.com/connectors-oauth-exchange-code/"
CURSOR_REDIRECT_URI = "https://cursor.com/agents/mcp/oauth/callback"
# FastMCP 4 checks every DCR and CIMD redirect URI against this list, and one
# unknown URI fails the whole registration. Keep each client's full set.
# Loopback entries match any port (RFC 8252) and cover Claude Code, Codex CLI,
# Gemini CLI, Cursor desktop, VS Code and other local clients.
ALLOWED_CLIENT_REDIRECT_URIS = [
    # Claude web, Desktop connectors, mobile and Cowork; claude.com is the
    # announced successor domain.
    "https://claude.ai/api/mcp/auth_callback",
    "https://claude.com/api/mcp/auth_callback",
    # Claude Desktop plugin servers that register through DCR.
    "claude://claude.ai/mcp-auth-callback/sdk",
    # ChatGPT and Codex hosted connectors: stable callback when the server
    # supports RFC 9207 issuer identification, otherwise per connection.
    "https://chatgpt.com/connector_platform_oauth_redirect",
    "https://chatgpt.com/connector/oauth/*",
    # Gemini web registers all three hosts with both paths in one request.
    "https://oauth-redirect.googleusercontent.com/r/user_bound_custom-mcp-*",
    "https://oauth-redirect.googleusercontent.com/a/user_bound_custom-mcp-*",
    "https://oauth-redirect-sandbox.googleusercontent.com/r/user_bound_custom-mcp-*",
    "https://oauth-redirect-sandbox.googleusercontent.com/a/user_bound_custom-mcp-*",
    "https://oauth-redirect-test.googleusercontent.com/r/user_bound_custom-mcp-*",
    "https://oauth-redirect-test.googleusercontent.com/a/user_bound_custom-mcp-*",
    # Gemini Enterprise custom MCP data stores.
    "https://vertexaisearch.cloud.google.com/oauth-redirect",
    # Google Antigravity, for both its CIMD client and DCR.
    "https://antigravity.google/oauth-callback",
    # Grok and the xAI console.
    GROK_REDIRECT_URI,
    "https://console.x.ai/connectors-oauth-exchange-code/",
    # Cursor web and Cloud Agents, and older Cursor desktop releases.
    CURSOR_REDIRECT_URI,
    "https://www.cursor.com/agents/mcp/oauth/callback",
    "cursor://anysphere.cursor-mcp/oauth/callback",
    # VS Code for the web.
    "https://vscode.dev/redirect",
    WORKBUDDY_REDIRECT_URI,
    "http://localhost:*",
    "http://127.0.0.1:*",
    "http://[::1]:*",
]
CONFIDENTIAL_AUTH_METHODS = ("client_secret_post", "client_secret_basic")
AUTHORIZATION_SERVER_METADATA_PATH = "/.well-known/oauth-authorization-server"
LOCAL_ACCESS_TOKEN_EXPIRY_SECONDS = 365 * 24 * 3600
GITHUB_VERIFY_CACHE_TTL_SECONDS = 300

DEFAULT_UPSTREAM_URL = "https://mcp.exa.ai/mcp"
# The upstream server only enables web_search_exa and web_fetch_exa unless the
# rest are named explicitly, so this list is what makes the proxy expose Exa's
# full tool surface rather than just the two defaults.
DEFAULT_UPSTREAM_TOOLS = "web_search_exa,web_fetch_exa,agent_run,web_search_advanced_exa"
_TOOLS_PATTERN = re.compile(r"[A-Za-z0-9_-]+(?:,[A-Za-z0-9_-]+)*")

# agent_run holds its call open while the whole agent loop runs, and upstream
# only gives up at ~750s. The read timeout has to clear that, or long runs die
# here instead of returning the run id the client needs to resume them.
UPSTREAM_TIMEOUT_SECONDS = 800

# Caps concurrent upstream calls, not inbound requests: callers queue here
# rather than being refused, which keeps a burst from one client from eating
# the whole account's rate limit.
MAX_CONCURRENT_CALLS = max(1, int(os.environ.get("EXA_MCP_MAX_CONCURRENCY", "8")))
ACQUIRE_TIMEOUT_SECONDS = 5.0

# Short enough that a broken key surfaces as a failed boot, long enough not to
# trip on a slow cold start.
BOOT_PROBE_TIMEOUT_SECONDS = 20.0
MIN_STATIC_TOKEN_LENGTH = 32


_ORIGIN_URL_ADAPTER = TypeAdapter(
    AnyHttpUrl,
    config=ConfigDict(url_preserve_empty_path=True),
)


def _origin_url(url: AnyHttpUrl | str) -> AnyHttpUrl:
    return _ORIGIN_URL_ADAPTER.validate_python(str(url).rstrip("/"))


class _TrailingSlashCompatibleJWTIssuer(JWTIssuer):
    """Issue slashless-issuer JWTs while still verifying legacy trailing-slash tokens."""

    def __init__(self, issuer: str, audience: str, signing_key: bytes):
        canonical = issuer.rstrip("/")
        super().__init__(issuer=canonical, audience=audience, signing_key=signing_key)
        self._legacy_issuer = JWTIssuer(
            issuer=f"{canonical}/",
            audience=audience,
            signing_key=signing_key,
        )

    def verify_token(self, token: str, expected_token_use: str = "access") -> dict:
        try:
            return super().verify_token(token, expected_token_use=expected_token_use)
        except Exception as error:
            if "issuer" not in str(error).lower():
                raise
            return self._legacy_issuer.verify_token(
                token, expected_token_use=expected_token_use
            )


class _OriginCompatibleGitHubProvider(GitHubProvider):
    """Handle Claude Code's published CIMD client when metadata retrieval fails."""

    def __init__(self, *args, **kwargs):
        for key in ("base_url", "resource_base_url", "issuer_url"):
            if kwargs.get(key) is not None:
                kwargs[key] = _origin_url(kwargs[key])
        kwargs.setdefault(
            "fastmcp_access_token_expiry_seconds",
            LOCAL_ACCESS_TOKEN_EXPIRY_SECONDS,
        )
        kwargs.setdefault("cache_ttl_seconds", GITHUB_VERIFY_CACHE_TTL_SECONDS)
        super().__init__(*args, **kwargs)

    def set_mcp_path(self, mcp_path: str | None) -> None:
        super().set_mcp_path(mcp_path)
        self._jwt_issuer = _TrailingSlashCompatibleJWTIssuer(
            issuer=str(self.issuer_url),
            audience=str(self._resource_url),
            signing_key=self._jwt_signing_key,
        )

    async def _extract_upstream_claims(self, idp_tokens: dict) -> dict:
        """Verify GitHub identity once at login and embed it in FastMCP JWTs."""
        access_token = idp_tokens.get("access_token")
        if not isinstance(access_token, str) or not access_token:
            raise TokenError("invalid_grant", "Upstream access token missing")
        validated = await self._token_validator.verify_token(access_token)
        if validated is None:
            raise TokenError("invalid_grant", "GitHub token verification failed")
        login = (validated.claims or {}).get("login")
        if not isinstance(login, str) or not login.strip():
            raise TokenError("invalid_grant", "GitHub user login missing")
        return {
            "sub": str(validated.subject or ""),
            "login": login.strip(),
            "scopes": list(validated.scopes),
        }

    def _local_access_token(
        self, token: str, payload: dict, upstream_token_set, identity: dict
    ) -> AccessToken | None:
        login = identity.get("login")
        if not isinstance(login, str) or not login.strip():
            return None
        token_scope_str = payload.get("scope") or upstream_token_set.scope or ""
        token_scopes = token_scope_str.split() if isinstance(token_scope_str, str) else []
        raw_identity_scopes = identity.get("scopes")
        if isinstance(raw_identity_scopes, list) and all(isinstance(s, str) for s in raw_identity_scopes):
            scopes = (
                [s for s in token_scopes if s in raw_identity_scopes]
                if token_scopes
                else list(raw_identity_scopes)
            )
        else:
            scopes = token_scopes
        if self.required_scopes and not set(self.required_scopes).issubset(set(scopes)):
            return None
        sub = str(identity.get("sub") or "")
        exp = payload.get("exp")
        client_id = str(payload.get("client_id") or upstream_token_set.client_id or "")
        return AccessToken(
            token=token,
            client_id=client_id,
            scopes=scopes,
            expires_at=int(exp) if isinstance(exp, (int, float)) else None,
            subject=sub or None,
            claims={
                "sub": sub,
                "login": login.strip(),
                "upstream_claims": identity,
            },
        )

    async def load_access_token(self, token: str) -> AccessToken | None:
        """Validate FastMCP JWT locally after GitHub login verification.

        GitHub enforces a 10-token cap per user/OAuth App and expires user tokens
        on expiring apps. Because tools never call GitHub APIs, decoupling per-request
        validation from the upstream GitHub token prevents multi-client evictions
        while keeping local JWT signature, expiry, revocation, and allowlist checks.
        """
        try:
            payload = self.jwt_issuer.verify_token(token)
        except Exception:
            return None
        if payload.get("fastmcp_grant") == "id_jag":
            return await super().load_access_token(token)
        jti = payload.get("jti")
        if not isinstance(jti, str) or not jti:
            return None
        jti_mapping = await self._jti_mapping_store.get(key=jti)
        if not jti_mapping:
            return None
        upstream_token_set = await self._upstream_token_store.get(
            key=jti_mapping.upstream_token_id
        )
        if not upstream_token_set:
            return None
        stored_claims = upstream_token_set.upstream_claims
        identity = (
            stored_claims
            if isinstance(stored_claims, dict) and stored_claims.get("login")
            else payload.get("upstream_claims")
        )
        if isinstance(identity, dict) and isinstance(identity.get("login"), str) and identity["login"].strip():
            return self._local_access_token(token, payload, upstream_token_set, identity)

        # One-time migration for pre-upgrade JWTs that lack cached identity claims.
        validated = await super().load_access_token(token)
        if validated is None:
            return None
        login = (validated.claims or {}).get("login")
        if isinstance(login, str) and login.strip():
            reloaded = (
                await self._upstream_token_store.get(key=jti_mapping.upstream_token_id)
                or upstream_token_set
            )
            reloaded.upstream_claims = {
                "sub": str(validated.subject or ""),
                "login": login.strip(),
                "scopes": list(validated.scopes),
            }
            exp = payload.get("exp")
            max_deadline = max(
                reloaded.refresh_token_expires_at or 0,
                reloaded.expires_at,
                float(exp) if isinstance(exp, (int, float)) else 0,
            )
            ttl = max(int(max_deadline - time.time()), 1)
            await self._store_upstream_token_set(reloaded, ttl=ttl)
        return validated

    async def exchange_refresh_token(self, client, refresh_token, scopes):
        """Refresh FastMCP tokens locally once GitHub identity is verified."""
        self._maybe_cull_expired_state()
        try:
            refresh_payload = self.jwt_issuer.verify_token(
                refresh_token.token, expected_token_use="refresh"
            )
            refresh_jti = refresh_payload["jti"]
        except Exception as error:
            raise TokenError("invalid_grant", "Invalid refresh token") from error

        jti_mapping = await self._jti_mapping_store.get(key=refresh_jti)
        if not jti_mapping:
            raise TokenError("invalid_grant", "Refresh token mapping not found")
        upstream_token_set = await self._upstream_token_store.get(
            key=jti_mapping.upstream_token_id
        )
        if not upstream_token_set:
            raise TokenError("invalid_grant", "Upstream token not found")

        stored_claims = upstream_token_set.upstream_claims
        identity = (
            stored_claims
            if isinstance(stored_claims, dict) and stored_claims.get("login")
            else refresh_payload.get("upstream_claims")
        )
        if not (isinstance(identity, dict) and isinstance(identity.get("login"), str) and identity["login"].strip()):
            try:
                return await super().exchange_refresh_token(client, refresh_token, scopes)
            except OAuthError as error:
                raise TokenError("invalid_grant", "Upstream refresh token was rejected") from error

        if client.client_id is None:
            raise TokenError("invalid_client", "Client ID is required")
        refreshed_scopes = list(scopes) if scopes else list(refresh_token.scopes)
        if refresh_token.scopes and not set(refreshed_scopes).issubset(set(refresh_token.scopes)):
            raise TokenError("invalid_scope", "Requested scopes exceed original grant")
        if self.required_scopes and not set(self.required_scopes).issubset(set(refreshed_scopes)):
            raise TokenError("invalid_scope", "Requested scopes missing required scopes")

        now = time.time()
        fastmcp_access_expires_in = (
            self._fastmcp_access_token_expiry_seconds
            if self._fastmcp_access_token_expiry_seconds is not None
            else LOCAL_ACCESS_TOKEN_EXPIRY_SECONDS
        )
        if refresh_token.expires_at is not None:
            refresh_ttl = int(refresh_token.expires_at - now)
        elif upstream_token_set.refresh_token_expires_at is not None:
            refresh_ttl = int(upstream_token_set.refresh_token_expires_at - now)
        else:
            refresh_ttl = self._fallback_refresh_token_expiry_seconds
        if refresh_ttl <= 0:
            raise TokenError("invalid_grant", "Refresh token expired")

        upstream_token_set.upstream_claims = identity
        upstream_token_set.scope = " ".join(refreshed_scopes)
        if not await self._store_upstream_token_set(
            upstream_token_set,
            ttl=max(refresh_ttl, fastmcp_access_expires_in, 1),
        ):
            raise TokenError("invalid_grant", "Grant was revoked")

        if not await self._refresh_token_store.delete(key=_hash_token(refresh_token.token)):
            raise TokenError("invalid_grant", "Refresh token already used")

        new_access_jti = secrets.token_urlsafe(32)
        new_fastmcp_access = self.jwt_issuer.issue_access_token(
            client_id=client.client_id,
            scopes=refreshed_scopes,
            jti=new_access_jti,
            expires_in=fastmcp_access_expires_in,
            upstream_claims=identity,
        )
        await self._jti_mapping_store.put(
            key=new_access_jti,
            value=JTIMapping(
                jti=new_access_jti,
                upstream_token_id=upstream_token_set.upstream_token_id,
                created_at=now,
            ),
            ttl=fastmcp_access_expires_in,
        )

        new_refresh_jti = secrets.token_urlsafe(32)
        new_fastmcp_refresh = self.jwt_issuer.issue_refresh_token(
            client_id=client.client_id,
            scopes=refreshed_scopes,
            jti=new_refresh_jti,
            expires_in=refresh_ttl,
            upstream_claims=identity,
        )
        await self._jti_mapping_store.put(
            key=new_refresh_jti,
            value=JTIMapping(
                jti=new_refresh_jti,
                upstream_token_id=upstream_token_set.upstream_token_id,
                created_at=now,
            ),
            ttl=refresh_ttl,
        )
        await self._jti_mapping_store.delete(key=refresh_jti)
        await self._rotated_refresh_store.put(
            key=_hash_token(refresh_token.token),
            value=RotatedRefreshToken(
                client_id=client.client_id,
                upstream_token_id=upstream_token_set.upstream_token_id,
                rotated_at=now,
            ),
            ttl=refresh_ttl,
        )
        await self._refresh_token_store.put(
            key=_hash_token(new_fastmcp_refresh),
            value=RefreshTokenMetadata(
                client_id=client.client_id,
                scopes=refreshed_scopes,
                expires_at=int(now) + refresh_ttl,
                created_at=now,
            ),
            ttl=refresh_ttl,
        )
        await self._renew_client_registration(client)
        return OAuthToken(
            access_token=new_fastmcp_access,
            token_type="Bearer",
            expires_in=fastmcp_access_expires_in,
            refresh_token=new_fastmcp_refresh,
            scope=" ".join(refreshed_scopes),
        )

    async def get_client(self, client_id: str):
        if client_id != CLAUDE_CODE_CLIENT_ID:
            return await super().get_client(client_id)
        client = await self._client_store.get(key=client_id)
        if client is not None:
            client.allowed_redirect_uri_patterns = [CLAUDE_CODE_REDIRECT_URI_PATTERN]
            await self._client_store.put(key=client_id, value=client)
            return client
        client = ProxyDCRClient(
            client_id=CLAUDE_CODE_CLIENT_ID,
            client_secret=None,
            redirect_uris=None,
            grant_types=["authorization_code"],
            response_types=["code"],
            scope="read:user",
            token_endpoint_auth_method="none",
            client_name="Claude Code",
            allowed_redirect_uri_patterns=[CLAUDE_CODE_REDIRECT_URI_PATTERN],
        )
        await self._client_store.put(key=client_id, value=client)
        return client

    async def register_client(self, client_info) -> None:
        """Keep the secret the SDK issued to a confidential DCR client.

        FastMCP 4 stores every registered client as public and drops the issued
        secret. Gemini web registers with client_secret_post and expects a secret
        back. Store and return it so the token endpoint enforces it, as FastMCP 3
        did; public clients keep FastMCP's behavior.
        """
        method = client_info.token_endpoint_auth_method
        secret = client_info.client_secret
        expires_at = client_info.client_secret_expires_at
        await super().register_client(client_info)
        if method not in CONFIDENTIAL_AUTH_METHODS or not secret:
            return
        client = await self._client_store.get(key=client_info.client_id)
        if client is None:
            raise RuntimeError("registered client was not stored")
        for target in (client, client_info):
            target.token_endpoint_auth_method = method
            target.client_secret = secret
            target.client_secret_expires_at = expires_at
        await self._client_store.put(key=client_info.client_id, value=client)

    def get_routes(self, mcp_path: str | None = None) -> list[Route]:
        routes = super().get_routes(mcp_path)
        for index, route in enumerate(routes):
            if isinstance(route, Route) and route.path == AUTHORIZATION_SERVER_METADATA_PATH:
                routes[index] = Route(
                    route.path,
                    endpoint=_ConfidentialAuthMethodsMetadata(route.endpoint),
                    methods=route.methods,
                    name=route.name,
                    include_in_schema=route.include_in_schema,
                )
        return routes


class _ConfidentialAuthMethodsMetadata:
    """ASGI wrapper that adds the secret-based token endpoint auth methods."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("method") != "GET":
            await self.app(scope, receive, send)
            return
        start = None
        body = bytearray()

        async def capture(message):
            nonlocal start
            if message["type"] == "http.response.start":
                start = message
                return
            if message["type"] != "http.response.body":
                await send(message)
                return
            body.extend(message.get("body", b""))
            if message.get("more_body"):
                return
            payload = bytes(body)
            if start["status"] == 200:
                metadata = json.loads(payload)
                methods = metadata.get("token_endpoint_auth_methods_supported") or []
                metadata["token_endpoint_auth_methods_supported"] = [
                    *CONFIDENTIAL_AUTH_METHODS,
                    *(method for method in methods if method not in CONFIDENTIAL_AUTH_METHODS),
                ]
                payload = json.dumps(metadata, separators=(",", ":")).encode()
            headers = [
                (name, value) for name, value in start.get("headers", [])
                if name.lower() != b"content-length"
            ]
            headers.append((b"content-length", str(len(payload)).encode()))
            await send({**start, "headers": headers})
            await send({"type": "http.response.body", "body": payload})

        await self.app(scope, receive, capture)

class StaticTokenVerifier(TokenVerifier):
    """Bearer-token channel for clients that cannot run the OAuth flow.

    Trae's MCP client never opens a browser and never refreshes a token -- its
    only option for an authenticated HTTP server is a hardcoded header -- so an
    OAuth-only deployment locks it out no matter which redirect URIs are
    allowlisted. Each token carries the GitHub login it stands in for, so
    AuthMiddleware's allowlist check stays a single code path for both channels.
    """

    def __init__(self, tokens: dict[str, str]):
        super().__init__()
        self._tokens = tokens

    async def verify_token(self, token: str) -> AccessToken | None:
        login: str | None = None
        # Every entry is compared, and compared in constant time, so that a
        # wrong token costs the same no matter which prefix it happens to share
        # with a real one.
        for candidate, candidate_login in self._tokens.items():
            if hmac.compare_digest(token, candidate):
                login = candidate_login
        if login is None:
            return None
        return AccessToken(
            token=token,
            client_id=f"static-token:{login}",
            scopes=list(SCOPES),
            expires_at=None,
            claims={"login": login, "auth_channel": "static_token"},
        )


class ConcurrencyMiddleware(Middleware):
    """Bound the number of tool calls in flight against the upstream server."""

    def __init__(self, limit: int = MAX_CONCURRENT_CALLS):
        self._limit = limit
        self._limiter: anyio.Semaphore | None = None

    async def on_call_tool(self, context: MiddlewareContext, call_next: CallNext):
        # Built on first use, not in __init__: anyio primitives belong to the
        # event loop that runs them, and this object is constructed at import.
        if self._limiter is None:
            self._limiter = anyio.Semaphore(self._limit)
        try:
            with anyio.fail_after(ACQUIRE_TIMEOUT_SECONDS):
                await self._limiter.acquire()
        except TimeoutError:
            raise RuntimeError(
                f"server is at capacity ({self._limit} concurrent Exa calls); "
                "nothing ran, retry in a few seconds"
            ) from None
        try:
            return await call_next(context)
        finally:
            self._limiter.release()


def _required(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"missing required environment variable: {name}")
    return value


def _github_users() -> frozenset[str]:
    users = frozenset(
        user.strip().casefold()
        for user in _required(GITHUB_USERS_ENV).split(",")
        if user.strip()
    )
    if not users:
        raise RuntimeError(f"{GITHUB_USERS_ENV} must contain at least one GitHub login")
    return users


def _base_url() -> str:
    base_url = _required(BASE_URL_ENV).removesuffix("/")
    message = f"{BASE_URL_ENV} must be an HTTPS origin without a path"
    try:
        parsed = urlparse(base_url)
        port = parsed.port
    except ValueError:
        raise RuntimeError(message) from None
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or port == 0
        or parsed.netloc.endswith(":")
        or parsed.path
        or parsed.params
        or any(char.isspace() for char in base_url)
        or any(char in base_url for char in "?#\\")
    ):
        raise RuntimeError(message)
    return base_url


def _static_tokens() -> dict[str, str]:
    """Parse `login:token` pairs into a token -> login map."""
    raw = os.environ.get(STATIC_TOKENS_ENV, "").strip()
    if not raw:
        return {}
    allowed_logins = _github_users()
    tokens: dict[str, str] = {}
    for entry in raw.split(","):
        entry = entry.strip()
        if not entry:
            continue
        login, separator, token = entry.partition(":")
        login = login.strip().casefold()
        token = token.strip()
        if not separator or not login or not token:
            raise RuntimeError(f"{STATIC_TOKENS_ENV} entries must be formatted as 'github-login:token'")
        if len(token) < MIN_STATIC_TOKEN_LENGTH:
            raise RuntimeError(
                f"{STATIC_TOKENS_ENV} token for {login!r} is shorter than "
                f"{MIN_STATIC_TOKEN_LENGTH} characters; generate one with `openssl rand -hex 32`"
            )
        # A token for a login outside the allowlist authenticates but then has
        # every tool filtered away by AuthMiddleware, which looks like a broken
        # server rather than a misconfiguration. Refuse it at boot instead.
        if login not in allowed_logins:
            raise RuntimeError(
                f"{STATIC_TOKENS_ENV} maps a token to {login!r}, which is not in {GITHUB_USERS_ENV}"
            )
        if token in tokens:
            raise RuntimeError(f"{STATIC_TOKENS_ENV} reuses the same token for more than one login")
        tokens[token] = login
    return tokens


def _auth_provider():
    storage_key = _required(STORAGE_KEY_ENV).encode()
    try:
        fernet = Fernet(storage_key)
    except (ValueError, TypeError) as error:
        raise RuntimeError(f"{STORAGE_KEY_ENV} must be a valid Fernet key") from error
    redis = RedisStore(
        host=os.environ.get(REDIS_HOST_ENV, "redis"),
        password=_required(REDIS_PASSWORD_ENV),
    )
    github = _OriginCompatibleGitHubProvider(
        client_id=_required(GITHUB_CLIENT_ID_ENV),
        client_secret=_required(GITHUB_CLIENT_SECRET_ENV),
        jwt_signing_key=_required(JWT_SIGNING_KEY_ENV),
        client_storage=FernetEncryptionWrapper(key_value=redis, fernet=fernet),
        base_url=_base_url(),
        resource_base_url=_base_url(),
        required_scopes=list(SCOPES),
        allowed_client_redirect_uris=ALLOWED_CLIENT_REDIRECT_URIS,
    )
    tokens = _static_tokens()
    if not tokens:
        return github
    # MultiAuth delegates get_routes/get_well_known_routes to `server`, so the
    # OAuth metadata and callback endpoints stay exactly as they are without the
    # static channel -- it only adds a second way to verify a bearer token.
    return MultiAuth(server=github, verifiers=[StaticTokenVerifier(tokens)])


def _authorized_github_user(ctx: AuthContext) -> bool:
    login = ((ctx.token.claims or {}).get("login") if ctx.token else "") or ""
    return login.casefold() in _github_users()


def _upstream_url() -> str:
    base = os.environ.get(UPSTREAM_URL_ENV, "").strip() or DEFAULT_UPSTREAM_URL
    parsed = urlparse(base)
    if parsed.scheme != "https" or not parsed.netloc:
        raise RuntimeError(f"{UPSTREAM_URL_ENV} must be an HTTPS URL")
    if "?" in base or "#" in base:
        raise RuntimeError(
            f"{UPSTREAM_URL_ENV} must not carry a query string or fragment; select tools with {UPSTREAM_TOOLS_ENV}"
        )
    tools = os.environ.get(UPSTREAM_TOOLS_ENV, "").strip() or DEFAULT_UPSTREAM_TOOLS
    if not _TOOLS_PATTERN.fullmatch(tools):
        raise RuntimeError(
            f"{UPSTREAM_TOOLS_ENV} must be a comma-separated list of tool names, got {tools!r}"
        )
    # Interpolated rather than urlencoded so the query reads exactly as Exa
    # documents it (`?tools=a,b`); the pattern above is what makes that safe.
    return f"{base}?tools={tools}"


def _upstream_headers() -> dict[str, str]:
    return {"x-api-key": _required(API_KEY_ENV)}


def _make_upstream_client() -> ProxyClient:
    transport = StreamableHttpTransport(url=_upstream_url(), headers=_upstream_headers())
    client = ProxyClient(transport, timeout=UPSTREAM_TIMEOUT_SECONDS)
    # ProxyClient's constructor turns this on, which would ship the caller's
    # Authorization header -- a JWT this server issued, scoped to this server --
    # to Exa alongside the API key. That hands a third party a credential it has
    # no business holding, and invites it to authenticate against the bearer it
    # cannot validate instead of the key it can. The API key is the only
    # credential that should ever leave this process.
    transport.forward_incoming_headers = False
    return client


AUTH_PROVIDER = _auth_provider()
mcp = FastMCPProxy(
    client_factory=_make_upstream_client,
    name="exa-pro",
    version="0.1.0",
    instructions=(
        "Passthrough to Exa's official hosted MCP server. Every tool, parameter, and response "
        "is forwarded verbatim from https://mcp.exa.ai/mcp, so Exa's own documentation at "
        "https://exa.ai/docs/reference/exa-mcp applies unchanged. This deployment supplies the "
        "Exa API key server-side; never pass one. A 'server is at capacity' error means nothing "
        "ran -- retry in a few seconds."
    ),
    website_url=_base_url(),
    auth=AUTH_PROVIDER,
    middleware=[AuthMiddleware(auth=_authorized_github_user), ConcurrencyMiddleware()],
)


async def _probe_upstream() -> list[str]:
    """Return the tool names currently mirrored from upstream.

    This checks reachability and the handshake, not the API key: Exa's MCP
    gateway answers initialize and tools/list for any syntactically present
    key and only authenticates on an actual tool call, so a rejected key
    cannot be detected here. Use `scripts/apikey.sh verify`, which probes the
    REST API, to validate the key itself.
    """
    client = Client(
        transport=StreamableHttpTransport(url=_upstream_url(), headers=_upstream_headers()),
        timeout=BOOT_PROBE_TIMEOUT_SECONDS,
    )
    async with client:
        return [tool.name for tool in await client.list_tools()]


def _check_upstream() -> None:
    # The container healthcheck only opens a socket, so without this a server
    # that cannot reach Exa at all looks healthy while serving an empty tool
    # list. Logging the mirrored tools at boot makes that visible immediately.
    try:
        tools = asyncio.run(_probe_upstream())
    except Exception as error:  # noqa: BLE001 - classified below, not swallowed
        text = f"{type(error).__name__}: {error}".casefold()
        if any(marker in text for marker in ("401", "403", "unauthor", "forbidden", "api key")):
            raise RuntimeError(
                f"upstream refused the handshake with the configured {API_KEY_ENV}: {error}. "
                "Validate the key with scripts/apikey.sh verify."
            ) from error
        # A network blip at boot would otherwise crash-loop the container while
        # the key is perfectly fine; the proxy recovers on its own once reachable.
        LOGGER.warning("could not reach upstream Exa MCP at boot: %s", error)
        return
    LOGGER.info("proxying %d upstream Exa tools: %s", len(tools), ", ".join(sorted(tools)))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    # Fail at boot rather than on every call: a missing key or a malformed
    # static-token list otherwise leaves the container healthy while every tool
    # call fails.
    _required(API_KEY_ENV)
    _upstream_url()
    _static_tokens()
    if os.environ.get(BOOT_PROBE_ENV, "1") != "0":
        _check_upstream()
    mcp.run(transport="http", host=args.host, port=args.port)


if __name__ == "__main__":
    main()
