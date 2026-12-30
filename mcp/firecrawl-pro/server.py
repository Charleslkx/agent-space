#!/usr/bin/env python3
"""OAuth-protected, read-focused wrapper for the firecrawl CLI (firecrawl/cli)."""
from __future__ import annotations

import argparse
import json
import logging
import os
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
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

LOGGER = logging.getLogger("firecrawl_mcp")

BASE_URL_ENV = "FIRECRAWL_MCP_BASE_URL"
GITHUB_CLIENT_ID_ENV = "FIRECRAWL_MCP_GITHUB_CLIENT_ID"
GITHUB_CLIENT_SECRET_ENV = "FIRECRAWL_MCP_GITHUB_CLIENT_SECRET"
GITHUB_USERS_ENV = "FIRECRAWL_MCP_GITHUB_USERS"
JWT_SIGNING_KEY_ENV = "FIRECRAWL_MCP_JWT_SIGNING_KEY"
STORAGE_KEY_ENV = "FIRECRAWL_MCP_STORAGE_KEY"
REDIS_PASSWORD_ENV = "FIRECRAWL_MCP_REDIS_PASSWORD"
REDIS_HOST_ENV = "FIRECRAWL_MCP_REDIS_HOST"
CLI_ENV = "FIRECRAWL_MCP_CLI_PATH"
UPDATE_CHECK_ENV = "FIRECRAWL_MCP_UPDATE_CHECK"

CLAUDE_CODE_CLIENT_ID = "https://claude.ai/oauth/claude-code-client-metadata"
CLAUDE_CODE_REDIRECT_URI_PATTERN = "http://localhost:*"
WORKBUDDY_REDIRECT_URI = "workbuddy://workbuddy/mcp/custom-mcp%3Afirecrawl-pro/oauth/callback"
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

# caps concurrent firecrawl processes, not requests -- the anyio
# worker pool still admits 40 callers, they just queue here. Kept well under the
# container's mem_limit/pids_limit; raise both together or not at all.
MAX_CONCURRENT_CALLS = max(1, int(os.environ.get("FIRECRAWL_MCP_MAX_CONCURRENCY", "8")))
ACQUIRE_TIMEOUT_SECONDS = 5

# Subcommands that reach the CLI. Everything else either manages local
# credentials/config, writes to local disk, opens a persistent remote
# browser session, or builds standing infrastructure (scheduled jobs,
# webhooks) on Firecrawl's side -- all out of scope for a shared,
# credential-holding server. Bare `--help`/`--version`/`--status` (no
# subcommand) are allowed separately below.
ALLOWED_COMMANDS = {"search", "scrape", "map", "crawl", "agent", "research", "credit-usage"}
NO_COMMAND_FLAGS = {"--help", "-h", "--version", "-V", "--status"}

BLOCKED_COMMAND_REASONS = {
    "monitor": "builds a persistent scheduled job with webhook/email notifications; not exposed here. "
    "Poll with scrape/crawl from the client side instead.",
    "feedback": "sends usage feedback data back to Firecrawl; not exposed here.",
    "search-feedback": "sends usage feedback data back to Firecrawl; not exposed here.",
    "browser": "opens a persistent remote browser session on the shared server; not exposed here.",
    "launch": "opens a persistent remote browser session on the shared server; not exposed here.",
    "interact": "drives a live browser session (clicks/forms/login) on third-party sites; not exposed here. "
    "Use scrape to read content instead.",
    "download": "writes files to the server's local disk, which this MCP does not expose. "
    "Use crawl and read the response's stdout field instead.",
    "experimental": "wraps `download`, which writes to local disk; not exposed here.",
    "x": "alias for `experimental`/`download`, which writes to local disk; not exposed here.",
    "parse": "only accepts a local file path on the server's disk, which this MCP does not expose. "
    "Use scrape with the URL of the file instead.",
    "config": "manages stored CLI credentials; the server already holds the API key and this is unavailable.",
    "view-config": "manages stored CLI credentials; not exposed here.",
    "login": "manages stored CLI credentials; the server already holds the API key and this is unavailable.",
    "logout": "manages stored CLI credentials; not exposed here.",
    "init": "installs skills/config on a local machine; not applicable to this remote server.",
    "setup": "installs skills/config on a local machine; not applicable to this remote server.",
    "make": "changes local default-agent configuration; not applicable to this remote server.",
    "env": "pulls a project's local .env file; not applicable to this remote server.",
    "doctor": "diagnoses the local install/environment; not applicable to this remote server.",
    "version": "use `[\"--version\"]` instead; the installed and latest versions are also reported "
    "via the `update_available` field when a newer release exists.",
}

# Flags that would leak the server's credentials, write to local disk, or
# exfiltrate via webhook -- rejected in both `--flag value` and
# `--flag=value` form, wherever they appear in `args`.
BLOCKED_VALUE_FLAGS = {
    "-k": "the server holds the Firecrawl API key; a per-call key is not accepted.",
    "--api-key": "the server holds the Firecrawl API key; a per-call key is not accepted.",
    "--api-url": "the server's API endpoint is fixed and cannot be overridden.",
    "-o": "results are returned via this response's `stdout` field, not written to a file.",
    "--output": "results are returned via this response's `stdout` field, not written to a file.",
    "--schema-file": "local files are not available; pass the schema inline instead: --schema '{...}'.",
    "--actions-file": "local files are not available; pass actions inline instead: --actions '[...]'.",
    "--scrape-options-file": "local files are not available; pass options inline instead: --scrape-options '{...}'.",
    "--webhook": "outbound webhooks are not available on this server.",
    "--profile": "a persistent browser profile would leave shared login state on the server; not available.",
}
BLOCKED_BOOLEAN_FLAGS = {
    "--no-save-changes": "persistent browser profiles are not available on this server.",
}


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
    name="firecrawl-pro",
    version="0.1.0",
    instructions=(
        "Use firecrawl_cli to run search/scrape/map/crawl/agent/research/credit-usage through the "
        "Firecrawl CLI; other subcommands are unavailable (see tool description). The subcommand "
        "must be args[0] -- flags may not precede it. "
        "Use firecrawl_skill(name) for deeper reference docs when the compact tool description isn't enough."
    ),
    website_url=_base_url(),
    auth=AUTH_PROVIDER,
    middleware=[AuthMiddleware(auth=_authorized_github_user)],
)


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

        # Short flags can take attached values. Never echo the value in errors.
        flag_name = arg[:2] if arg[:2] in BLOCKED_VALUE_FLAGS else arg.partition("=")[0]
        blocked_reason = BLOCKED_VALUE_FLAGS.get(flag_name)
        if blocked_reason is not None:
            raise ValueError(f"{flag_name} is unavailable through this MCP: {blocked_reason}")
        if arg in BLOCKED_BOOLEAN_FLAGS:
            raise ValueError(f"{arg} is unavailable through this MCP: {BLOCKED_BOOLEAN_FLAGS[arg]}")

    if args and all(arg in NO_COMMAND_FLAGS for arg in args):
        return

    # The command must be args[0]. Scanning for the first non-flag token instead
    # would let this validator and the CLI's own parser disagree about which one
    # it is -- any root-level option taking a value would swallow the token this
    # sees as the command, and the CLI would run the *next* one.
    command = args[0] if args else None
    if command in BLOCKED_COMMAND_REASONS:
        raise ValueError(f"'{command}' is unavailable through this MCP: {BLOCKED_COMMAND_REASONS[command]}")
    if command not in ALLOWED_COMMANDS:
        raise ValueError(
            f"args[0] must be the subcommand, but got {command!r}. Allowed: {sorted(ALLOWED_COMMANDS)}, "
            f"or exactly one of {sorted(NO_COMMAND_FLAGS)}. Flags may not precede the subcommand -- "
            "move them after it, e.g. [\"search\", \"query\", \"--limit\", \"5\"]. "
            "See the tool description for the full list of blocked commands and why."
        )


def _cli_path() -> str:
    configured = os.environ.get(CLI_ENV, "firecrawl")
    path = shutil.which(configured) if not Path(configured).is_file() else configured
    if not path:
        raise RuntimeError(f"firecrawl is not installed or not on PATH ({CLI_ENV}={configured})")
    return path


def _child_env(workdir: str) -> dict[str, str]:
    return {
        "FIRECRAWL_API_KEY": _required("FIRECRAWL_API_KEY"),
        "FIRECRAWL_NO_UPDATE_CHECK": "1",
        "FIRECRAWL_NO_SEARCH_FEEDBACK": "1",
        "FIRECRAWL_NO_ENDPOINT_FEEDBACK": "1",
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": workdir,
        "TMPDIR": workdir,
        "LANG": os.environ.get("LANG", "C.UTF-8"),
    }


# ---------------------------------------------------------------------------
# Background, best-effort CLI version check. Never blocks or fails a tool
# call: any network/parse error is swallowed and simply retried later.
# ---------------------------------------------------------------------------
_CALL_SLOTS = threading.BoundedSemaphore(MAX_CONCURRENT_CALLS)
_VERSION_LOCK = threading.Lock()
_PROBE_LOCK = threading.Lock()
_UNPROBED = "<unprobed>"
# _UNPROBED vs None matters: None means "probed, could not tell", and caching it
# is what stops the probe from re-running on every single tool call.
_INSTALLED_VERSION: str | None = _UNPROBED
_LATEST_STATE = {"version": None, "checked_at": 0.0, "checking": False}
_UPDATE_CHECK_INTERVAL_SECONDS = 6 * 60 * 60
_LATEST_RELEASE_URL = "https://api.github.com/repos/firecrawl/cli/releases/latest"


def _installed_version() -> str | None:
    # NB: plain `firecrawl --version` (unlike `--version --auth-status`) still runs the CLI's
    # own update-notice check before Commander prints the version and exits, so this must go
    # through the same disposable-HOME + FIRECRAWL_NO_UPDATE_CHECK path as a real tool call.
    global _INSTALLED_VERSION
    if _INSTALLED_VERSION is not _UNPROBED:
        return _INSTALLED_VERSION
    # the lock serialises a cold start's concurrent callers onto one
    # probe instead of one each. It is held across a subprocess, which is fine
    # because it runs at most once per process.
    with _PROBE_LOCK:
        if _INSTALLED_VERSION is not _UNPROBED:
            return _INSTALLED_VERSION
        try:
            with tempfile.TemporaryDirectory(dir="/tmp") as workdir:
                result = subprocess.run(
                    [_cli_path(), "--version"],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    cwd=workdir,
                    env=_child_env(workdir),
                    check=False,
                )
            version = result.stdout.strip() or result.stderr.strip()
            _INSTALLED_VERSION = version or None
        except Exception:  # noqa: BLE001 - version probing must never break the server
            _INSTALLED_VERSION = None
        return _INSTALLED_VERSION


def _parse_version(text: str) -> tuple[int, ...] | None:
    cleaned = text.strip().lstrip("v")
    parts = cleaned.split(".")
    try:
        return tuple(int(part) for part in parts)
    except ValueError:
        return None


def _refresh_latest_version() -> None:
    try:
        request = urllib.request.Request(
            _LATEST_RELEASE_URL,
            headers={"Accept": "application/vnd.github+json", "User-Agent": "firecrawl-pro"},
        )
        with urllib.request.urlopen(request, timeout=5) as response:  # noqa: S310 - fixed https URL
            payload = json.loads(response.read())
        tag = str(payload.get("tag_name", "")).lstrip("v")
        if tag:
            with _VERSION_LOCK:
                _LATEST_STATE["version"] = tag
    except Exception as error:  # noqa: BLE001 - background check must never raise
        LOGGER.debug("firecrawl update check failed: %s", error)
    finally:
        with _VERSION_LOCK:
            _LATEST_STATE["checked_at"] = time.time()
            _LATEST_STATE["checking"] = False


def _maybe_start_update_check() -> None:
    with _VERSION_LOCK:
        stale = (time.time() - _LATEST_STATE["checked_at"]) > _UPDATE_CHECK_INTERVAL_SECONDS
        if not stale or _LATEST_STATE["checking"]:
            return
        _LATEST_STATE["checking"] = True
    try:
        threading.Thread(target=_refresh_latest_version, daemon=True).start()
    except RuntimeError:
        # Could not spawn the thread; clear the flag so a later call retries
        # instead of leaving the check wedged as "in progress" forever.
        with _VERSION_LOCK:
            _LATEST_STATE["checking"] = False


def _update_available() -> str | None:
    if os.environ.get(UPDATE_CHECK_ENV, "1") == "0":
        return None
    _maybe_start_update_check()
    with _VERSION_LOCK:
        latest = _LATEST_STATE["version"]
    # Probe the local CLI only when there is something to compare it against.
    # The probe is a subprocess on the critical path of every tool call.
    if not latest:
        return None
    installed = _installed_version()
    if not installed:
        return None
    installed_parsed = _parse_version(installed)
    latest_parsed = _parse_version(latest)
    if installed_parsed is None or latest_parsed is None:
        return None
    if latest_parsed > installed_parsed:
        return latest
    return None


@mcp.tool(
    title="Run Firecrawl CLI",
    meta=TOOL_META,
    annotations={
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": True,
    },
)
def firecrawl_cli(args: list[str], stdin: str | None = None) -> dict:
    """Pass args to the firecrawl CLI; returns its stdout, stderr, and exit code unmodified.

    `args` is the argument array after "firecrawl" (not a shell string, don't include "firecrawl"
    itself). **args[0] must be the subcommand** -- flags may not precede it. Pass URLs as a single
    element, unquoted. `stdin` is rarely needed by these commands.

    ## Allowed commands, key flags, and a ready-to-use example

    | command | positional | key flags |
    |---|---|---|
    | search | `<query>` | `--limit` (default 5, max 100), `--sources web,images,news`, `--categories github,research,pdf`, `--tbs qdr:h\\|d\\|w\\|m`, `--location`, `--country`, `--scrape`, `--scrape-formats`, `--json` |
    | scrape | `[urls...]` (one or more) | `-f/--format` (comma-separated, e.g. markdown,links), `--only-main-content`, `--wait-for <ms>`, `--include-tags`/`--exclude-tags`, `-Q/--query "<question>"`, `--schema '<inline json>'`, `--actions '<inline json>'`, `--max-age`, `--country`, `--languages`, `--json --pretty` |
    | map | `<url>` | `--search "<query>"` (filter URLs within the site), `--limit`, `--sitemap only\\|include\\|skip`, `--include-subdomains`, `--json` |
    | crawl | `<url>` or `<jobId>` | `--limit`, `--max-depth`, `--include-paths`/`--exclude-paths`, `--crawl-entire-domain`, `--allow-subdomains`, `--max-concurrency`, `--scrape-options '<inline json>'`, `--status` (check a job), `--cancel` |
    | agent | `<prompt>` | `--urls`, `--model spark-1-mini\\|spark-1-pro`, `--schema '<inline json>'`, `--max-credits`, `--status`, `--cancel` |
    | research | `search-papers <q>` \\| `inspect-paper <id>` \\| `related-papers <id>` \\| `read-paper <id>` \\| `search-github <q>` | see `firecrawl_skill("overview")` |
    | credit-usage | (none) | `--json --pretty` |

    Example: `["search", "site:docs.rs axum middleware", "--limit", "5"]`
    Example: `["scrape", "https://example.com/pricing", "--format", "markdown"]`
    Example: `["crawl", "https://example.com/docs", "--limit", "20"]` (async, see below)

    ## Async jobs (crawl / agent)

    `crawl` and `agent` return a job id immediately unless `--wait` is passed. This tool times out
    after 180s, so do NOT pass `--wait` on a large crawl. Instead: call once without `--wait` to get
    the job id, then poll with `["crawl", "<jobId>", "--status"]` (or `["agent", "<jobId>", "--status"]`).

    ## Unavailable commands and flags (with the alternative)

    Blocked commands: monitor (builds persistent scheduled jobs/webhooks — poll from the client
    instead), feedback/search-feedback (sends usage data), browser/launch/interact (persistent
    remote browser sessions), download/experimental/x (writes to local disk — use crawl),
    parse (needs a local file — scrape the file's URL instead), config/view-config/login/logout
    (server holds the API key), init/setup/make/env/doctor (local-machine only).

    Blocked flags (server-managed or local-file related): `-k/--api-key`, `--api-url` (server holds
    credentials), `-o/--output` (read the `stdout` field of this response instead), `--schema-file`/
    `--actions-file`/`--scrape-options-file` (pass inline JSON instead: `--schema '{...}'`),
    `--webhook` (no outbound webhooks), `--profile`/`--no-save-changes` (no persistent browser state).

    ## Response fields

    Always: `exit_code` (0 or 1 — the CLI only uses these two), `stdout`, `stderr` (unmodified),
    `timed_out`. May also include: `truncated` + `original_bytes` when output exceeded 10MiB (output
    is NOT discarded, just cut off — narrow with `--limit` or a single `--format` and retry);
    `hint` on truncation or timeout with a concrete next step; `update_available` with the latest
    version string when a newer firecrawl CLI release exists (mention it to the user, do not try to
    upgrade yourself). A "server is at capacity" error means nothing ran -- retry in a few seconds.

    ## Reading stderr

    The CLI has no exit-code taxonomy beyond 0/1 — the actionable detail is always in the stderr
    text, and wording varies by endpoint (observed: `Request failed with status code 401`,
    `Unauthorized: Invalid token`, `Error: ...`). Look for a 3-digit HTTP code first; if there
    isn't one, match on words: "unauthorized"/"invalid token"/"forbidden" -> bad key or missing
    permission, report it, don't retry; "credit"/402 -> credits exhausted, stop retrying;
    "rate limit"/429 -> back off and retry once; 5xx or a network/timeout message -> back off and
    retry once; anything else is almost always a bad argument -- fix it per the message and retry.

    For deeper usage (complex `--actions` sequences, schema design, crawl path strategy), call
    `firecrawl_skill(name)`.
    """
    _validate_args(args, stdin)
    update_available = _update_available()

    if not _CALL_SLOTS.acquire(timeout=ACQUIRE_TIMEOUT_SECONDS):
        raise RuntimeError(
            f"server is at capacity ({MAX_CONCURRENT_CALLS} concurrent firecrawl calls); "
            "nothing ran, retry in a few seconds"
        )
    try:
        with tempfile.TemporaryDirectory(dir="/tmp") as workdir:
            try:
                result = subprocess.run(
                    [_cli_path(), *args],
                    input=stdin,
                    text=True,
                    capture_output=True,
                    timeout=TIMEOUT_SECONDS,
                    cwd=workdir,
                    env=_child_env(workdir),
                    check=False,
                )
            except subprocess.TimeoutExpired as error:
                response = {
                    "exit_code": None,
                    "stdout": error.stdout,
                    "stderr": error.stderr,
                    "timed_out": True,
                    "hint": (
                        "Timed out after "
                        f"{TIMEOUT_SECONDS}s. For crawl/agent, drop --wait and poll with "
                        "[\"crawl\", \"<jobId>\", \"--status\"] instead."
                    ),
                }
                if update_available:
                    response["update_available"] = update_available
                return _normalize_output(response)
            except OSError as error:
                raise RuntimeError(f"could not run firecrawl: {error}") from error
    finally:
        _CALL_SLOTS.release()

    response: dict = {
        "exit_code": result.returncode,
        "stdout": result.stdout,
        "stderr": result.stderr,
        "timed_out": False,
    }
    if update_available:
        response["update_available"] = update_available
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
                "Output exceeded 10MiB and was truncated (not discarded). Narrow the result with "
                "--limit, a single --format, or by paging a crawl through its job id."
            )
    return response


_SKILLS_DIR = Path(__file__).resolve().parent / "skills"
_SKILL_NAMES = ("overview", "search", "scrape", "map", "crawl", "agent")


@mcp.tool(
    title="Firecrawl CLI reference",
    meta=TOOL_META,
    annotations={
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
def firecrawl_skill(name: str = "overview") -> str:
    """Return deeper reference documentation for one firecrawl command family.

    Optional: the firecrawl_cli description already covers common flags and a ready-to-use example
    for every allowed command. Call this only when you need more depth (complex --actions
    sequences, schema design, crawl path strategy, or the research subcommands).

    `name` must be one of: overview, search, scrape, map, crawl, agent.
    """
    if name not in _SKILL_NAMES:
        raise ValueError(f"unknown skill '{name}'; choose one of {_SKILL_NAMES}")
    return (_SKILLS_DIR / f"{name}.md").read_text()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    # Fail at boot rather than on every call: otherwise a missing key or a
    # missing CLI leaves the container healthy (the healthcheck only opens a
    # socket) while every tool call fails.
    _required("FIRECRAWL_API_KEY")
    _cli_path()
    mcp.run(transport="http", host=args.host, port=args.port)


if __name__ == "__main__":
    main()
