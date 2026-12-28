#!/usr/bin/env python3
"""OAuth-protected remote wrapper for the official Lark CLI."""
from __future__ import annotations

import argparse
import base64
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.request
from pathlib import Path, PurePosixPath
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

LOGGER = logging.getLogger("lark_cli_mcp")

BASE_URL_ENV = "LARK_CLI_MCP_BASE_URL"
GITHUB_CLIENT_ID_ENV = "LARK_CLI_MCP_GITHUB_CLIENT_ID"
GITHUB_CLIENT_SECRET_ENV = "LARK_CLI_MCP_GITHUB_CLIENT_SECRET"
GITHUB_USERS_ENV = "LARK_CLI_MCP_GITHUB_USERS"
JWT_SIGNING_KEY_ENV = "LARK_CLI_MCP_JWT_SIGNING_KEY"
STORAGE_KEY_ENV = "LARK_CLI_MCP_STORAGE_KEY"
REDIS_PASSWORD_ENV = "LARK_CLI_MCP_REDIS_PASSWORD"
REDIS_HOST_ENV = "LARK_CLI_MCP_REDIS_HOST"
CLI_ENV = "LARK_CLI_MCP_CLI_PATH"
STATE_DIR_ENV = "LARK_CLI_MCP_STATE_DIR"
UPDATE_CHECK_ENV = "LARK_CLI_MCP_UPDATE_CHECK"

CLAUDE_CODE_CLIENT_ID = "https://claude.ai/oauth/claude-code-client-metadata"
CLAUDE_CODE_REDIRECT_URI_PATTERN = "http://localhost:*"
WORKBUDDY_REDIRECT_URI = "workbuddy://workbuddy/mcp/custom-mcp%3Alark-cli-pro/oauth/callback"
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
MAX_EVENT_TIMEOUT_SECONDS = 150

# caps concurrent lark-cli processes, not requests -- the anyio worker
# pool still admits 40 callers, they just queue here. Every process shares one
# HOME/XDG state dir (the lark-state volume), so this also bounds how many can
# touch the credential store at once. If token corruption is ever observed,
# the upgrade path is a real lock around the refresh, not a smaller number.
MAX_CONCURRENT_CALLS = max(1, int(os.environ.get("LARK_CLI_MCP_MAX_CONCURRENCY", "8")))
ACQUIRE_TIMEOUT_SECONDS = 5
_CALL_SLOTS = threading.BoundedSemaphore(MAX_CONCURRENT_CALLS)

BLOCKED_COMMANDS = {
    "auth": "use begin_lark_auth and complete_lark_auth to (re)authorize the shared Lark user",
    "config": "server configuration is managed by the deployment administrator",
    "doctor": "diagnoses the server host and is not a remote business operation",
    "profile": "all callers use the deployment's shared Lark profile",
    "update": "use scripts/update-cli.sh on the server after reviewing the reported update",
}
BLOCKED_FILE_FLAGS = {
    "-o", "--output", "--output-dir", "--file", "--local-dir", "--from-clipboard",
}
BLOCKED_APPS_COMMANDS = {"+init", "+env-pull", "+git-credential-init", "+git-credential-list", "+git-credential-remove"}
SAFE_BARE_FLAGS = {"--help", "-h", "--version", "-v"}
_DURATION_RE = re.compile(r"^(\d+)(ms|s|m|h)$")
_AUTH_DOMAIN_RE = re.compile(r"^[a-z][a-z_-]*$")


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
    """Support Claude Code's published CIMD client when metadata fetches fail."""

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
    users = frozenset(user.strip().casefold() for user in _required(GITHUB_USERS_ENV).split(",") if user.strip())
    if not users:
        raise RuntimeError(f"{GITHUB_USERS_ENV} must contain at least one GitHub login")
    return users


def _base_url() -> str:
    base_url = _required(BASE_URL_ENV).rstrip("/")
    parsed = urlparse(base_url)
    hostname = parsed.hostname or ""
    valid_hostname = re.fullmatch(r"lark\.(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", hostname)
    if (
        parsed.scheme != "https" or not valid_hostname or parsed.username or parsed.password or parsed.port
        or parsed.path or parsed.params or parsed.query or parsed.fragment
    ):
        raise RuntimeError(f"{BASE_URL_ENV} must be an HTTPS origin using lark.<base-domain> without a port or path")
    return base_url


def _auth_provider() -> GitHubProvider:
    try:
        fernet = Fernet(_required(STORAGE_KEY_ENV).encode())
    except (ValueError, TypeError) as error:
        raise RuntimeError(f"{STORAGE_KEY_ENV} must be a valid Fernet key") from error
    redis = RedisStore(host=os.environ.get(REDIS_HOST_ENV, "redis"), password=_required(REDIS_PASSWORD_ENV))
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
    name="lark-cli-pro",
    version="0.1.0",
    instructions=(
        "Use lark_cli for Lark business commands and lark_cli_skill to browse the embedded, "
        "version-matched skill system. Arguments are an array after the lark-cli binary, with the "
        "command as args[0] and its subcommand as args[1]; flags may not precede them. "
        "Never add --yes until the user explicitly confirms a confirmation_required response. "
        "When user authorization is missing or a user scope is insufficient, call begin_lark_auth, give "
        "the user its verification URL and QR code, and call complete_lark_auth only after they approve."
    ),
    website_url=_base_url(),
    auth=AUTH_PROVIDER,
    middleware=[AuthMiddleware(auth=_authorized_github_user)],
)


def _flag_values(args: list[str], flag: str) -> list[str]:
    """Every value supplied for a flag, not just the first.

    Cobra keeps the last occurrence, so checking only the first lets
    `--timeout 1s --timeout 99h` walk straight past a ceiling.
    """
    values = []
    for index, arg in enumerate(args):
        if arg.startswith(f"{flag}="):
            values.append(arg.split("=", 1)[1])
        elif arg == flag and index + 1 < len(args):
            values.append(args[index + 1])
    return values


def _duration_seconds(value: str) -> float:
    match = _DURATION_RE.fullmatch(value)
    if not match:
        raise ValueError("event consume --timeout must use a duration such as 30s or 2m")
    amount, unit = int(match.group(1)), match.group(2)
    factors = {"ms": 0.001, "s": 1, "m": 60, "h": 3600}
    return amount * factors[unit]


def _validate_args(args: list[str], stdin: str | None) -> None:
    if not args:
        raise ValueError("args must contain a lark-cli command or a safe bare flag")
    if len(args) > MAX_ARGS:
        raise ValueError(f"args may contain at most {MAX_ARGS} values")
    if stdin is not None and len(stdin.encode()) > MAX_STDIN_BYTES:
        raise ValueError(f"stdin exceeds {MAX_STDIN_BYTES} bytes")
    for arg in args:
        if not isinstance(arg, str):
            raise ValueError("every argument must be a string")
        if len(arg.encode()) > MAX_ARG_BYTES:
            raise ValueError(f"each argument may contain at most {MAX_ARG_BYTES} bytes")
        # lark-cli expands @file from the *parsed* flag value, so `--data @x` and
        # `--data=@x` are the same thing to it. Checking only bare @x misses half.
        value = arg.split("=", 1)[1] if arg.startswith("-") and "=" in arg else arg
        if value.startswith("@") and value != "@-":
            raise ValueError("server-local @files are unavailable; use inline JSON or stdin with @-")
        for flag in BLOCKED_FILE_FLAGS | {"--profile"}:
            if arg == flag or arg.startswith(f"{flag}="):
                raise ValueError(f"{flag} is unavailable through this remote MCP")

    if args[0].startswith("-"):
        if not all(arg in SAFE_BARE_FLAGS for arg in args):
            raise ValueError(f"without a command, args may contain only {sorted(SAFE_BARE_FLAGS)}")
        return

    # The command is args[0] and the subcommand is args[1]. Scanning for the
    # first non-flag token instead lets a flag's value stand in for them:
    # `event --timeout 99h consume T` reads as subcommand "99h" under that rule
    # and skips the ceiling below, while Cobra happily runs `consume`.
    command = args[0]
    if command in BLOCKED_COMMANDS:
        raise ValueError(f"'{command}' is unavailable: {BLOCKED_COMMANDS[command]}")
    subcommand = args[1] if len(args) > 1 and not args[1].startswith("-") else None

    if command == "apps" and subcommand in BLOCKED_APPS_COMMANDS:
        raise ValueError(f"'{command} {subcommand}' is unavailable because it changes server-local state")
    if command == "event":
        if subcommand is None:
            raise ValueError("event requires its subcommand as args[1]; flags may not precede it")
        if subcommand in {"status", "stop"}:
            raise ValueError(f"'event {subcommand}' manages a server-local daemon and is unavailable")
        if subcommand == "consume":
            timeouts = _flag_values(args, "--timeout")
            if not timeouts:
                raise ValueError("event consume requires --timeout no greater than 150s")
            for timeout in timeouts:
                seconds = _duration_seconds(timeout)
                if seconds <= 0 or seconds > MAX_EVENT_TIMEOUT_SECONDS:
                    raise ValueError("event consume --timeout must be greater than zero and no greater than 150s")


def _validate_skill_path(path: str | None, required: bool = False) -> str | None:
    if path is None or not path.strip():
        if required:
            raise ValueError("path is required when action='read'")
        return None
    value = path.strip().replace("\\", "/")
    if "//" in value:
        raise ValueError("path must not contain empty segments")
    # This path goes straight into argv. Without these two checks a "path" of
    # --profile=x or -o injects a flag -- including ones _validate_args exists
    # to block -- because lark_cli_skill never routes through _validate_args.
    if value.startswith("-"):
        raise ValueError("path must not start with '-'; it is a skill path, not a flag")
    if value.startswith("@"):
        raise ValueError("path must not start with '@'; server-local @files are unavailable")
    parsed = PurePosixPath(value)
    if parsed.is_absolute() or any(part in {"", ".", ".."} for part in parsed.parts):
        raise ValueError("path must be a relative skill path without '.', '..', or empty segments")
    return str(parsed)


def _cli_path() -> str:
    configured = os.environ.get(CLI_ENV, "lark-cli")
    path = shutil.which(configured) if not Path(configured).is_file() else configured
    if not path:
        raise RuntimeError(f"lark-cli is not installed or not on PATH ({CLI_ENV}={configured})")
    return path


def _child_env(workdir: str) -> dict[str, str]:
    state_dir = os.environ.get(STATE_DIR_ENV, "/var/lib/lark-cli")
    return {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": state_dir,
        "XDG_CONFIG_HOME": f"{state_dir}/config",
        "XDG_DATA_HOME": f"{state_dir}/data",
        "TMPDIR": workdir,
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "LARKSUITE_CLI_NO_UPDATE_NOTIFIER": "1",
        "LARKSUITE_CLI_NO_SKILLS_NOTIFIER": "1",
    }


def _execute(
    args: list[str], stdin: str | None = None, timeout: float | None = None, read_output: str | None = None,
) -> dict:
    if not _CALL_SLOTS.acquire(timeout=ACQUIRE_TIMEOUT_SECONDS):
        raise RuntimeError(
            f"server is at capacity ({MAX_CONCURRENT_CALLS} concurrent lark-cli calls); "
            "nothing ran, retry in a few seconds"
        )
    try:
        with tempfile.TemporaryDirectory(dir="/tmp") as workdir:
            try:
                result = subprocess.run(
                    [_cli_path(), *args], input=stdin, text=True, capture_output=True,
                    timeout=timeout or TIMEOUT_SECONDS, cwd=workdir, env=_child_env(workdir), check=False,
                )
            except subprocess.TimeoutExpired as error:
                return _normalize_output({
                    "exit_code": None,
                    "stdout": error.stdout,
                    "stderr": error.stderr,
                    "timed_out": True,
                    "hint": f"lark-cli timed out after {timeout or TIMEOUT_SECONDS:g}s; narrow the request and retry once",
                })
            except OSError as error:
                raise RuntimeError(f"could not run lark-cli: {error}") from error
            # The workdir is deleted on exit, so a file the CLI wrote must be read here.
            output_base64 = None
            if read_output and result.returncode == 0:
                try:
                    output_base64 = base64.b64encode((Path(workdir) / read_output).read_bytes()).decode("ascii")
                except OSError:
                    pass
    finally:
        _CALL_SLOTS.release()
    response = {"exit_code": result.returncode, "stdout": result.stdout, "stderr": result.stderr, "timed_out": False}
    if read_output:
        response["output_base64"] = output_base64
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
            response["hint"] = "CLI output exceeded 10 MiB; narrow the command or request fewer results"
    return response


_VERSION_LOCK = threading.Lock()
_PROBE_LOCK = threading.Lock()
_UNPROBED = "<unprobed>"
# _UNPROBED vs None matters: None means "probed, could not tell", and caching it
# is what stops the probe from re-running a subprocess on every tool call.
_INSTALLED_VERSION: str | None = _UNPROBED
_LATEST_STATE = {"version": None, "checked_at": 0.0, "checking": False}
_UPDATE_INTERVAL_SECONDS = 6 * 60 * 60
_LATEST_RELEASE_URL = "https://api.github.com/repos/larksuite/cli/releases/latest"


def _parse_version(text: str) -> tuple[int, ...] | None:
    cleaned = text.strip().lstrip("v")
    if not re.fullmatch(r"\d+(?:\.\d+)+", cleaned):
        return None
    return tuple(int(part) for part in cleaned.split("."))


def _installed_version() -> str | None:
    global _INSTALLED_VERSION
    if _INSTALLED_VERSION is not _UNPROBED:
        return _INSTALLED_VERSION
    configured = os.environ.get("LARK_CLI_MCP_INSTALLED_VERSION", "")
    if _parse_version(configured):
        _INSTALLED_VERSION = configured
        return _INSTALLED_VERSION
    # the lock collapses a cold start's concurrent callers onto one
    # probe instead of one each. Held across a subprocess, which is fine because
    # it now runs at most once per process.
    with _PROBE_LOCK:
        if _INSTALLED_VERSION is not _UNPROBED:
            return _INSTALLED_VERSION
        try:
            result = _execute(["--version"], timeout=10)
        except RuntimeError:  # at capacity, or the CLI could not be spawned
            return None       # leave it unprobed; a later call retries
        match = re.search(r"\d+(?:\.\d+)+", result["stdout"] or result["stderr"] or "")
        _INSTALLED_VERSION = match.group(0) if result["exit_code"] == 0 and match else None
        return _INSTALLED_VERSION


def _refresh_latest_version() -> None:
    try:
        request = urllib.request.Request(
            _LATEST_RELEASE_URL,
            headers={"Accept": "application/vnd.github+json", "User-Agent": "lark-cli-pro"},
        )
        with urllib.request.urlopen(request, timeout=5) as response:  # noqa: S310 - fixed HTTPS URL
            payload = json.loads(response.read())
        latest = str(payload.get("tag_name", "")).lstrip("v")
        if not payload.get("prerelease") and _parse_version(latest):
            with _VERSION_LOCK:
                _LATEST_STATE["version"] = latest
    except Exception as error:  # noqa: BLE001 - update checks never affect tool calls
        LOGGER.debug("lark-cli update check failed: %s", error)
    finally:
        with _VERSION_LOCK:
            _LATEST_STATE["checked_at"] = time.time()
            _LATEST_STATE["checking"] = False


def _maybe_start_update_check() -> None:
    if os.environ.get(UPDATE_CHECK_ENV, "1") == "0":
        return
    with _VERSION_LOCK:
        stale = time.time() - float(_LATEST_STATE["checked_at"]) > _UPDATE_INTERVAL_SECONDS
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


def _update_available() -> dict[str, str] | None:
    if os.environ.get(UPDATE_CHECK_ENV, "1") == "0":
        return None
    _maybe_start_update_check()
    with _VERSION_LOCK:
        latest = _LATEST_STATE["version"]
    # Probe the local CLI only when there is something to compare it against.
    # The probe is a subprocess on the critical path of every tool call.
    if not latest or not _parse_version(str(latest)):
        return None
    current = _installed_version()
    if not current or not _parse_version(current):
        return None
    if _parse_version(str(latest)) <= _parse_version(current):
        return None
    return {
        "current_version": current,
        "latest_version": str(latest),
        "upgrade_command": f"sudo scripts/update-cli.sh {latest}",
    }


def _attach_update(response: dict) -> dict:
    update = _update_available()
    if update:
        response["update_available"] = update
    return response


@mcp.tool(
    title="Run Lark CLI",
    meta=TOOL_META,
    annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True},
)
def lark_cli(args: list[str], stdin: str | None = None) -> dict:
    """Run a supported lark-cli command and return raw stdout, stderr, and exit metadata.

    Pass arguments after the `lark-cli` binary as an array. **The command must be args[0] and its
    subcommand args[1]** -- flags may not precede either. `auth` goes through begin_lark_auth and
    complete_lark_auth. Server configuration, profiles, updates, local files (`@file` in any form,
    including `--flag=@path`), clipboard access, and unbounded event consumers are unavailable; `event consume` requires `--timeout` of 150s or less, and every
    `--timeout` you pass must satisfy that.
    Exit code 10 with `confirmation_required` must be shown to the user; append `--yes` only after
    explicit confirmation. `update_available`, when present, is informational for the administrator.
    A "server is at capacity" error means nothing ran -- retry in a few seconds.
    """
    _validate_args(args, stdin)
    return _attach_update(_execute(args, stdin))


@mcp.tool(
    title="Browse Lark CLI skills",
    meta=TOOL_META,
    annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
)
def lark_cli_skill(action: str = "list", path: str | None = None) -> dict:
    """List or read version-matched skills embedded in lark-cli.

    Use action `list` without a path for the catalog, `list` with a skill/directory path for one
    layer, and `read` with a file path for SKILL.md or a reference file.
    """
    if action not in {"list", "read"}:
        raise ValueError("action must be 'list' or 'read'")
    clean_path = _validate_skill_path(path, required=action == "read")
    args = ["skills", action]
    if clean_path:
        args.append(clean_path)
    args.append("--json")
    response = _execute(args)
    if response["exit_code"] == 0:
        try:
            response["result"] = json.loads(response["stdout"])
        except json.JSONDecodeError:
            response["result"] = response["stdout"]
    return _attach_update(response)


def _find_auth_value(payload: object, names: tuple[str, ...]) -> str | None:
    if isinstance(payload, dict):
        for name in names:
            value = payload.get(name)
            if isinstance(value, str) and value:
                return value
        payload = list(payload.values())
    if isinstance(payload, list):
        for value in payload:
            found = _find_auth_value(value, names)
            if found:
                return found
    return None


@mcp.tool(
    title="Start Lark user authorization",
    meta=TOOL_META,
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
)
def begin_lark_auth(domains: list[str] | None = None) -> dict:
    """Start a Lark device authorization for the deployment's shared user identity.

    `domains` defaults to `["all"]`; pass names such as `["calendar", "im"]` to request fewer.
    Show the user `verification_url` (and `qr_code_png_base64`, a PNG, when present), wait until
    they say authorization succeeded, then call complete_lark_auth with `device_code`. Completing
    it replaces the shared Lark login used by every caller of this server.
    """
    domains = domains or ["all"]
    for domain in domains:
        if not isinstance(domain, str) or not _AUTH_DOMAIN_RE.fullmatch(domain):
            raise ValueError("each domain must be a lowercase lark-cli domain name such as 'all' or 'calendar'")
    response = _execute(["auth", "login", "--domain", ",".join(domains), "--no-wait", "--json"], timeout=30)
    if response["exit_code"] != 0:
        return response
    try:
        payload = json.loads(response["stdout"])
    except json.JSONDecodeError:
        payload = None
    verification_url = _find_auth_value(payload, ("verification_url", "verification_uri_complete"))
    device_code = _find_auth_value(payload, ("device_code",))
    if not verification_url or not verification_url.startswith("https://") or not device_code:
        response["hint"] = "lark-cli did not return an HTTPS verification URL and a device code"
        return response
    # the QR is a convenience; a failed render still returns the URL.
    qrcode = _execute(["auth", "qrcode", verification_url, "--output", "qr.png"], timeout=30, read_output="qr.png")
    return {
        "verification_url": verification_url,
        "device_code": device_code,
        "qr_code_png_base64": qrcode.get("output_base64"),  # absent when the render timed out
        "next_step": "Open the verification URL or scan the QR code, approve, then call complete_lark_auth with device_code.",
    }


@mcp.tool(
    title="Complete Lark user authorization",
    meta=TOOL_META,
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
)
def complete_lark_auth(device_code: str) -> dict:
    """Finish a device authorization from begin_lark_auth after the user has approved it."""
    device_code = device_code.strip()
    if not device_code:
        raise ValueError("device_code must not be empty")
    # The = form keeps a code that starts with '-' from being parsed as a flag.
    return _execute(["auth", "login", f"--device-code={device_code}"])


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    # Fail at boot rather than on every call: otherwise a missing CLI or an
    # unwritable state dir leaves the container healthy (the healthcheck only
    # opens a socket) while every tool call fails.
    _cli_path()
    state_dir = Path(os.environ.get(STATE_DIR_ENV, "/var/lib/lark-cli"))
    if not os.access(state_dir, os.R_OK | os.W_OK | os.X_OK):
        raise RuntimeError(f"{STATE_DIR_ENV}={state_dir} must exist and be readable/writable by this user")
    mcp.run(transport="http", host=args.host, port=args.port)


if __name__ == "__main__":
    main()
