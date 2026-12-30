#!/usr/bin/env python3
"""OAuth-protected, search-only wrapper for the bx Brave Search CLI."""
from __future__ import annotations

import argparse
import json
import os
import secrets
import shutil
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

from cryptography.fernet import Fernet
from fastmcp import FastMCP
from fastmcp.server.auth import AccessToken, AuthContext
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
from fastmcp.server.middleware import AuthMiddleware
from mcp.server.auth.provider import TokenError
from mcp.shared.auth import OAuthToken
from pydantic import AnyHttpUrl, ConfigDict, TypeAdapter
from starlette.routing import Route
from key_value.aio.stores.redis import RedisStore
from key_value.aio.wrappers.encryption import FernetEncryptionWrapper

BASE_URL_ENV = "BRAVE_MCP_BASE_URL"
GITHUB_CLIENT_ID_ENV = "BRAVE_MCP_GITHUB_CLIENT_ID"
GITHUB_CLIENT_SECRET_ENV = "BRAVE_MCP_GITHUB_CLIENT_SECRET"
GITHUB_USERS_ENV = "BRAVE_MCP_GITHUB_USERS"
JWT_SIGNING_KEY_ENV = "BRAVE_MCP_JWT_SIGNING_KEY"
STORAGE_KEY_ENV = "BRAVE_MCP_STORAGE_KEY"
REDIS_PASSWORD_ENV = "BRAVE_MCP_REDIS_PASSWORD"
REDIS_HOST_ENV = "BRAVE_MCP_REDIS_HOST"
CLI_ENV = "BRAVE_MCP_BX_PATH"

CLAUDE_CODE_CLIENT_ID = "https://claude.ai/oauth/claude-code-client-metadata"
CLAUDE_CODE_REDIRECT_URI_PATTERN = "http://localhost:*"
WORKBUDDY_REDIRECT_URI = "workbuddy://workbuddy/mcp/custom-mcp%3Abrave-search-pro/oauth/callback"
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
MAX_ARGS = 128
MAX_ARG_BYTES = 16 * 1024
MAX_STDIN_BYTES = 1024 * 1024
MAX_OUTPUT_BYTES = 10 * 1024 * 1024
TIMEOUT_SECONDS = 180
BLOCKED_FLAGS = ("--api-key", "--base-url", "--config")

# Only these reach bx. The rest of its command set is either unavailable on this
# deployment's plan (context/answers/places/suggest/spellcheck) or manages the
# server's own credentials (config). Rejecting locally saves the round trip and,
# for `config`, is the security boundary.
ALLOWED_COMMANDS = {"web", "news", "images", "videos"}
NO_COMMAND_FLAGS = {"--help", "-h", "--version", "-V"}

# caps concurrent bx processes, not requests -- the anyio worker pool
# still admits 40 callers, they just queue here. Raise only together with the
# container's mem_limit/pids_limit.
MAX_CONCURRENT_CALLS = max(1, int(os.environ.get("BRAVE_MCP_MAX_CONCURRENCY", "16")))
ACQUIRE_TIMEOUT_SECONDS = 5
_CALL_SLOTS = threading.BoundedSemaphore(MAX_CONCURRENT_CALLS)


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


def _auth_provider() -> GitHubProvider:
    storage_key = _required(STORAGE_KEY_ENV).encode()
    try:
        fernet = Fernet(storage_key)
    except (ValueError, TypeError) as error:
        raise RuntimeError(f"{STORAGE_KEY_ENV} must be a valid Fernet key") from error
    redis = RedisStore(
        host=os.environ.get(REDIS_HOST_ENV, "redis"),
        password=_required(REDIS_PASSWORD_ENV),
    )
    return _OriginCompatibleGitHubProvider(
        client_id=_required(GITHUB_CLIENT_ID_ENV),
        client_secret=_required(GITHUB_CLIENT_SECRET_ENV),
        jwt_signing_key=_required(JWT_SIGNING_KEY_ENV),
        client_storage=FernetEncryptionWrapper(key_value=redis, fernet=fernet),
        base_url=_base_url(),
        resource_base_url=_base_url(),
        required_scopes=["read:user"],
        allowed_client_redirect_uris=ALLOWED_CLIENT_REDIRECT_URIS,
    )


def _authorized_github_user(ctx: AuthContext) -> bool:
    login = ((ctx.token.claims or {}).get("login") if ctx.token else "") or ""
    return login.casefold() in _github_users()


AUTH_PROVIDER = _auth_provider()
TOOL_META = {"securitySchemes": [{"type": "oauth2", "scopes": ["read:user"]}]}
mcp = FastMCP(
    name="brave-search-pro",
    version="0.1.0",
    instructions=(
        "Use brave_search_cli to run bx search commands. Pass arguments without the bx binary, "
        "and put the subcommand first (args[0]); a bare query is rejected. "
        "当前部署套餐（2026-07-22 实测）仅开放 web/news/images/videos 四个 search 命令，默认用 web；"
        "context/answers/places/suggest/spellcheck/config 均不可用，调用会被本 MCP 直接拒绝。"
        "本地 --goggles @文件 与 --api-key/--config/--base-url 也不可用。详见工具描述。"
    ),
    website_url=_base_url(),
    auth=AUTH_PROVIDER,
    middleware=[AuthMiddleware(auth=_authorized_github_user)],
)


def _is_blocked_flag(arg: str) -> bool:
    return any(arg == flag or arg.startswith(f"{flag}=") for flag in BLOCKED_FLAGS)


def _validate_args(args: list[str], stdin: str | None) -> None:
    if len(args) > MAX_ARGS:
        raise ValueError(f"args may contain at most {MAX_ARGS} values")
    if stdin is not None and len(stdin.encode()) > MAX_STDIN_BYTES:
        raise ValueError(f"stdin exceeds {MAX_STDIN_BYTES} bytes")
    for arg in args:
        if not isinstance(arg, str):
            raise ValueError("every argument must be a string")
        if len(arg.encode()) > MAX_ARG_BYTES:
            raise ValueError(f"each argument may contain at most {MAX_ARG_BYTES} bytes")
        if _is_blocked_flag(arg):
            raise ValueError(f"{arg.split('=', 1)[0]} is managed by the server and unavailable")
        if arg.startswith("--goggles=@") and arg != "--goggles=@-":
            raise ValueError("local @file Goggles are unavailable; use @- or an HTTPS URL")
    # Reject an @file anywhere after a bare --goggles. This over-rejects when
    # --goggles is itself some other flag's value, which clap refuses anyway.
    for previous, arg in zip(args, args[1:]):
        if previous == "--goggles" and arg.startswith("@") and arg != "@-":
            raise ValueError("local @file Goggles are unavailable; use @- or an HTTPS URL")

    if args and all(arg in NO_COMMAND_FLAGS for arg in args):
        return
    # The command must be args[0]. Inferring it by scanning for the first
    # non-flag token means this validator and clap can disagree about which
    # token is the command, which is exactly how an allowlist gets bypassed.
    if not args or args[0] not in ALLOWED_COMMANDS:
        found = args[0] if args else "nothing"
        raise ValueError(
            f"args must start with one of {sorted(ALLOWED_COMMANDS)}, or be exactly one of "
            f"{sorted(NO_COMMAND_FLAGS)}; got {found!r}. context/answers/places/suggest/"
            "spellcheck are not in this deployment's plan and config is server-managed. "
            "A bare [\"query\"] is rejected too: bx would route it to context."
        )


def _bx_path() -> str:
    configured = os.environ.get(CLI_ENV, "bx")
    path = shutil.which(configured) if not Path(configured).is_file() else configured
    if not path:
        raise RuntimeError(f"bx is not installed or not on PATH ({CLI_ENV}={configured})")
    return path


def _child_env() -> dict[str, str]:
    return {
        "BRAVE_SEARCH_API_KEY": _required("BRAVE_SEARCH_API_KEY"),
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": "/nonexistent",
        "LANG": os.environ.get("LANG", "C.UTF-8"),
    }


@mcp.tool(
    title="Run Brave Search CLI",
    meta=TOOL_META,
    annotations={
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": True,
    },
)
def brave_search_cli(args: list[str], stdin: str | None = None) -> dict:
    """Pass args and optional stdin to bx; returns its unmodified stdout, stderr, and exit code.

    `args` 是 bx 后的参数数组（不含 "bx" 本身，不用 shell 字符串）。**args[0] 必须是子命令**，
    不能前置任何标志，也不能只传查询词（bx 会把裸查询路由到不可用的 context）。仅需 stdin 时才传
    `stdin`，例如 `--goggles @-`。

    当前部署套餐仅开放四个 search 命令，默认用 web：

    | 目标 | args 示例 |
    |---|---|
    | 文档、错误、代码模式 | ["web", "Python asyncio gather vs wait", "--count", "5"] |
    | 传统网页结果 | ["web", "site:docs.rs axum middleware", "--count", "5"] |
    | 论坛讨论 | ["web", "Rust async runtime", "--result-filter", "discussions"] |
    | 时效新闻 | ["news", "npm security advisory", "--freshness", "pd"] |
    | 图片、视频 | ["images", "microservice diagram"] / ["videos", "Rust async tutorial"] |

    context/answers/places/suggest/spellcheck/config 会被本 MCP 直接拒绝（前五个不在套餐内，config 由
    服务端持有凭据），重试无用。web 用较小的 --count（如 5）控制 token；用 --include-site/--exclude-site
    或内联 --goggles 控制来源。--api-key/--config/--base-url 和本地 --goggles @文件 不可用。

    响应字段：总是有 `exit_code`、`stdout`、`stderr`（原样）、`timed_out`；输出超 10MiB 时另有
    `truncated`、`original_bytes` 和 `hint`（内容是截断不是丢弃，缩小 --count 后重试）。

    退出码：0 成功；timed_out=true 缩小查询后重试一次；1/2 修正参数；3 服务端凭据或套餐问题，报告 stderr
    不要改 API Key；4 限流，退避重试；5 网络或 Brave 端错误，退避重试一次。若报 "server is at capacity"，
    说明本次没有执行任何请求，等几秒重试即可。
    """
    _validate_args(args, stdin)
    if not _CALL_SLOTS.acquire(timeout=ACQUIRE_TIMEOUT_SECONDS):
        raise RuntimeError(
            f"server is at capacity ({MAX_CONCURRENT_CALLS} concurrent bx calls); "
            "nothing ran, retry in a few seconds"
        )
    try:
        result = subprocess.run(
            [_bx_path(), *args],
            input=stdin,
            text=True,
            capture_output=True,
            timeout=TIMEOUT_SECONDS,
            env=_child_env(),
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        return _normalize_output({
            "exit_code": None,
            "stdout": error.stdout,
            "stderr": error.stderr,
            "timed_out": True,
        })
    except OSError as error:
        raise RuntimeError(f"could not run bx: {error}") from error
    finally:
        _CALL_SLOTS.release()
    response: dict = {
        "exit_code": result.returncode,
        "stdout": result.stdout,
        "stderr": result.stderr,
        "timed_out": False,
    }
    return _normalize_output(response)


def _normalize_output(response: dict) -> dict:
    for key in ("stdout", "stderr"):
        text = response[key] or ""
        if isinstance(text, bytes):
            text = text.decode("utf-8", errors="replace")
        response[key] = text
        # 4 bytes is UTF-8's per-character ceiling, so anything shorter than a
        # quarter of the cap cannot be oversized -- skip the encode, which is a
        # full second copy of the output and is paid on every single call.
        if len(text) <= MAX_OUTPUT_BYTES // 4:
            continue
        encoded = text.encode()
        if len(encoded) > MAX_OUTPUT_BYTES:
            response[key] = encoded[:MAX_OUTPUT_BYTES].decode(errors="ignore")
            response["truncated"] = True
            response["original_bytes"] = len(encoded)
            if "hint" in response:
                continue
            response["hint"] = (
                f"Output exceeded {MAX_OUTPUT_BYTES} bytes and was truncated (not discarded). "
                "Narrow it with a smaller --count or with --result-filter."
            )
    return response


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    # Fail at boot rather than on every call: otherwise a missing key or a
    # missing bx leaves the container healthy (the healthcheck only opens a
    # socket) while every tool call fails.
    _required("BRAVE_SEARCH_API_KEY")
    _bx_path()
    mcp.run(transport="http", host=args.host, port=args.port)


if __name__ == "__main__":
    main()
