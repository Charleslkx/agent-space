"""Tests for the Superpowers FastMCP server (OAuth 2.1, static tokens, tools, resources).

The server is loaded via importlib with a patched environment so nothing here
needs a real Redis, a real GitHub OAuth app, or live GitHub network access.
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tarfile
import unittest
from unittest.mock import patch

from fastmcp import Client
from fastmcp.exceptions import McpError
from fastmcp.server.auth.oauth_proxy.models import ProxyDCRClient
import httpx
from mcp.shared.auth import InvalidRedirectUriError
from pydantic import AnyUrl
from starlette.applications import Starlette

SERVICE_DIR = Path(__file__).resolve().parent.parent
SERVER_PATH = SERVICE_DIR / "server.py"

if str(SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR))

import skills_store

BASE_ENV = {
    "SUPERPOWERS_MCP_BASE_URL": "https://superpowers.example.com",
    "SUPERPOWERS_MCP_GITHUB_CLIENT_ID": "client",
    "SUPERPOWERS_MCP_GITHUB_CLIENT_SECRET": "secret",
    "SUPERPOWERS_MCP_GITHUB_USERS": "Approved-User,second-user",
    "SUPERPOWERS_MCP_JWT_SIGNING_KEY": "a" * 64,
    # Syntactically valid Fernet key; never used against a real Redis store here.
    "SUPERPOWERS_MCP_STORAGE_KEY": "hCiJ0nRZ1zHMS0ZbLhCiT6VJmwCJ7bYbTuEIhTVpBAY=",
    "SUPERPOWERS_MCP_REDIS_PASSWORD": "redis-password",
    "SUPERPOWERS_MCP_BOOT_SYNC": "0",
    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
}

VALID_TOKEN = "t" * 64
OTHER_TOKEN = "u" * 64

BRAINSTORMING_SKILL_MD = """---
name: brainstorming
description: Explore requirements and design before implementation.
---
# Brainstorming

Use this skill before creative or architectural work.
"""

USING_SUPERPOWERS_SKILL_MD = """---
name: using-superpowers
description: Find and invoke relevant skills before acting.
---
# Using Superpowers

Check available skills before every response.
"""


def _make_tarball(entries: dict[str, str], root: str = "obra-superpowers-abc1234") -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        root_info = tarfile.TarInfo(name=f"{root}/")
        root_info.type = tarfile.DIRTYPE
        tar.addfile(root_info)
        for rel_path, content in entries.items():
            payload = content.encode("utf-8")
            info = tarfile.TarInfo(name=f"{root}/{rel_path}")
            info.size = len(payload)
            tar.addfile(info, io.BytesIO(payload))
    return buf.getvalue()


class FakeClock:
    def __init__(self, now: float = 1_700_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def load_server(**overrides: str | None):
    """Load a fresh copy of server.py under a patched environment."""
    environment = {**BASE_ENV, **overrides}
    environment = {k: v for k, v in environment.items() if v is not None}
    spec = importlib.util.spec_from_file_location("superpowers_mcp_server", SERVER_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    with patch.dict(os.environ, environment, clear=True), patch.object(
        sys, "path", [str(SERVICE_DIR), *sys.path]
    ):
        spec.loader.exec_module(module)
    return module


MODULE = load_server()


@contextmanager
def _bypass_auth_middleware(mcp_server):
    original = list(mcp_server.middleware)
    mcp_server.middleware = []
    try:
        yield mcp_server
    finally:
        mcp_server.middleware = original


def _build_synthetic_catalog(
    *,
    commit_v1: str = "1111111",
    commit_v2: str = "2222222",
    min_refresh_interval_seconds: int = 60,
):
    tarball_v1 = _make_tarball(
        {
            "skills/brainstorming/SKILL.md": BRAINSTORMING_SKILL_MD,
            "skills/brainstorming/builder-check-prompt.md": "Check builder output.",
            "skills/brainstorming/scripts/start-server.sh": "#!/usr/bin/env bash\necho started\n",
            "skills/using-superpowers/SKILL.md": USING_SUPERPOWERS_SKILL_MD,
        },
        root=f"obra-superpowers-{commit_v1}",
    )
    tarball_v2 = _make_tarball(
        {
            "skills/brainstorming/SKILL.md": BRAINSTORMING_SKILL_MD + "\nUpdated.\n",
            "skills/brainstorming/builder-check-prompt.md": "Check builder output v2.",
            "skills/brainstorming/scripts/start-server.sh": "#!/usr/bin/env bash\necho started-v2\n",
            "skills/using-superpowers/SKILL.md": USING_SUPERPOWERS_SKILL_MD,
        },
        root=f"obra-superpowers-{commit_v2}",
    )

    state = {"calls": 0, "serve_v2": False}

    def handler(request: httpx.Request) -> httpx.Response:
        state["calls"] += 1
        if state["serve_v2"]:
            return httpx.Response(200, content=tarball_v2, headers={"ETag": '"v2"'})
        return httpx.Response(200, content=tarball_v1, headers={"ETag": '"v1"'})

    clock = FakeClock(1_700_000_000.0)
    config = skills_store.validate_upstream_config(
        "obra/superpowers",
        "main",
        86400,
        min_refresh_interval_seconds,
    )
    catalog = skills_store.SkillCatalog(
        config,
        transport=httpx.MockTransport(handler),
        clock=clock,
    )
    return catalog, clock, state


class BaseUrlTests(unittest.TestCase):
    def test_rejects_invalid_oauth_origins(self):
        for value in (
            "https://example.com?mode=test",
            "https://example.com#fragment",
            "https://user@example.com",
            "https://example.com:99999",
            "https://:443",
            "https://example.com/;params",
            "https://example.com//",
            "https://example.com:",
            "https://example.com:0",
            "https://exam\tple.com",
        ):
            with self.subTest(value=value), patch.dict(os.environ, {MODULE.BASE_URL_ENV: value}):
                with self.assertRaisesRegex(RuntimeError, "HTTPS origin"):
                    MODULE._base_url()

    def test_accepts_https_origin(self):
        with patch.dict(os.environ, BASE_ENV, clear=True):
            self.assertEqual(MODULE._base_url(), "https://superpowers.example.com")

    def test_strips_trailing_slash(self):
        env = {**BASE_ENV, "SUPERPOWERS_MCP_BASE_URL": "https://superpowers.example.com/"}
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(MODULE._base_url(), "https://superpowers.example.com")

    def test_rejects_non_https_or_pathful_origins(self):
        for value in (
            "http://superpowers.example.com",
            "https://superpowers.example.com/mcp",
            "superpowers.example.com",
        ):
            with self.subTest(value=value):
                env = {**BASE_ENV, "SUPERPOWERS_MCP_BASE_URL": value}
                with patch.dict(os.environ, env, clear=True):
                    with self.assertRaises(RuntimeError):
                        MODULE._base_url()


class RedirectUriTests(unittest.TestCase):
    def test_every_supported_client_has_a_callback(self):
        allowed = MODULE.ALLOWED_CLIENT_REDIRECT_URIS
        expected = [
            "https://claude.ai/api/mcp/auth_callback",
            "https://claude.com/api/mcp/auth_callback",
            "claude://claude.ai/mcp-auth-callback/sdk",
            "https://chatgpt.com/connector_platform_oauth_redirect",
            "https://chatgpt.com/connector/oauth/*",
            "https://oauth-redirect.googleusercontent.com/r/user_bound_custom-mcp-*",
            "https://oauth-redirect.googleusercontent.com/a/user_bound_custom-mcp-*",
            "https://oauth-redirect-sandbox.googleusercontent.com/r/user_bound_custom-mcp-*",
            "https://oauth-redirect-sandbox.googleusercontent.com/a/user_bound_custom-mcp-*",
            "https://oauth-redirect-test.googleusercontent.com/r/user_bound_custom-mcp-*",
            "https://oauth-redirect-test.googleusercontent.com/a/user_bound_custom-mcp-*",
            "https://vertexaisearch.cloud.google.com/oauth-redirect",
            "https://antigravity.google/oauth-callback",
            "https://grok.com/connectors-oauth-exchange-code/",
            "https://console.x.ai/connectors-oauth-exchange-code/",
            "https://cursor.com/agents/mcp/oauth/callback",
            "https://www.cursor.com/agents/mcp/oauth/callback",
            "cursor://anysphere.cursor-mcp/oauth/callback",
            "https://vscode.dev/redirect",
            "workbuddy://workbuddy/mcp/custom-mcp%3Asuperpowers-pro/oauth/callback",
            "http://localhost:*",
            "http://127.0.0.1:*",
            "http://[::1]:*",
        ]
        for uri in expected:
            with self.subTest(uri=uri):
                self.assertIn(uri, allowed)

    def test_workbuddy_callback_is_namespaced_to_superpowers_pro(self):
        self.assertEqual(
            MODULE.WORKBUDDY_REDIRECT_URI,
            "workbuddy://workbuddy/mcp/custom-mcp%3Asuperpowers-pro/oauth/callback",
        )
        self.assertEqual(MODULE.mcp.name, "superpowers-pro")

    def test_gemini_web_redirect_is_limited_to_its_custom_mcp_callback_path(self):
        origin = "https://oauth-redirect.googleusercontent.com"
        callback = AnyUrl(f"{origin}/r/user_bound_custom-mcp-example")
        client = ProxyDCRClient(
            client_id="gemini",
            redirect_uris=[callback],
            allowed_redirect_uri_patterns=MODULE.ALLOWED_CLIENT_REDIRECT_URIS,
        )
        self.assertEqual(client.validate_redirect_uri(callback), callback)
        for unrelated in (
            f"{origin}/r/unrelated",
            f"{origin}/x/user_bound_custom-mcp-example",
            "https://oauth-redirect.example.com/r/user_bound_custom-mcp-example",
            "https://example.com/r/user_bound_custom-mcp-example",
        ):
            with self.subTest(uri=unrelated), self.assertRaises(InvalidRedirectUriError):
                client.validate_redirect_uri(AnyUrl(unrelated))


class StaticTokenTests(unittest.TestCase):
    def test_unset_means_oauth_only(self):
        module = load_server()
        self.assertIsInstance(module.AUTH_PROVIDER, module._OriginCompatibleGitHubProvider)
        with patch.dict(os.environ, BASE_ENV, clear=True):
            self.assertEqual(module._static_tokens(), {})

    def test_valid_static_token_enables_multiauth_and_verifies(self):
        module = load_server(SUPERPOWERS_MCP_STATIC_TOKENS=f"Approved-User:{VALID_TOKEN}")
        self.assertIsInstance(module.AUTH_PROVIDER, module.MultiAuth)
        self.assertIsInstance(module.AUTH_PROVIDER.server, module._OriginCompatibleGitHubProvider)
        self.assertEqual(
            [type(v).__name__ for v in module.AUTH_PROVIDER.verifiers],
            ["StaticTokenVerifier"],
        )

        token = asyncio.run(module.AUTH_PROVIDER.verify_token(VALID_TOKEN))
        self.assertIsNotNone(token)
        self.assertEqual(token.claims["login"], "approved-user")
        self.assertEqual(token.claims["auth_channel"], "static_token")
        self.assertEqual(token.scopes, ["read:user"])

        self.assertIsNone(asyncio.run(module.AUTH_PROVIDER.verify_token(OTHER_TOKEN)))
        self.assertIsNone(asyncio.run(module.AUTH_PROVIDER.verify_token(VALID_TOKEN[:-1])))

    def test_parses_multiple_static_tokens(self):
        env = {
            **BASE_ENV,
            "SUPERPOWERS_MCP_STATIC_TOKENS": f"Approved-User:{VALID_TOKEN}, second-user:{OTHER_TOKEN}",
        }
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(
                MODULE._static_tokens(),
                {VALID_TOKEN: "approved-user", OTHER_TOKEN: "second-user"},
            )

    def test_rejects_short_token(self):
        env = {**BASE_ENV, "SUPERPOWERS_MCP_STATIC_TOKENS": "approved-user:short-token"}
        with patch.dict(os.environ, env, clear=True):
            with self.assertRaises(RuntimeError) as ctx:
                MODULE._static_tokens()
        self.assertIn("32", str(ctx.exception))

    def test_rejects_login_not_in_allowlist(self):
        env = {**BASE_ENV, "SUPERPOWERS_MCP_STATIC_TOKENS": f"stranger:{VALID_TOKEN}"}
        with patch.dict(os.environ, env, clear=True):
            with self.assertRaises(RuntimeError) as ctx:
                MODULE._static_tokens()
        self.assertIn("SUPERPOWERS_MCP_GITHUB_USERS", str(ctx.exception))

    def test_rejects_duplicate_token_across_logins(self):
        env = {
            **BASE_ENV,
            "SUPERPOWERS_MCP_STATIC_TOKENS": f"approved-user:{VALID_TOKEN},second-user:{VALID_TOKEN}",
        }
        with patch.dict(os.environ, env, clear=True):
            with self.assertRaises(RuntimeError):
                MODULE._static_tokens()

    def test_rejects_malformed_static_token_entry(self):
        for value in (VALID_TOKEN, "approved-user:", f":{VALID_TOKEN}"):
            with self.subTest(value=value):
                env = {**BASE_ENV, "SUPERPOWERS_MCP_STATIC_TOKENS": value}
                with patch.dict(os.environ, env, clear=True):
                    with self.assertRaises(RuntimeError):
                        MODULE._static_tokens()

    def test_static_channel_preserves_slashless_oauth_metadata(self):
        module = load_server(SUPERPOWERS_MCP_STATIC_TOKENS=f"approved-user:{VALID_TOKEN}")
        app = Starlette(routes=module.AUTH_PROVIDER.get_routes("/mcp"))

        async def fetch():
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="https://superpowers.example.com",
            ) as client:
                metadata = (await client.get("/.well-known/oauth-authorization-server")).json()
                protected = (await client.get("/.well-known/oauth-protected-resource/mcp")).json()
                return metadata, protected

        metadata, protected = asyncio.run(fetch())
        self.assertEqual(metadata["issuer"], "https://superpowers.example.com")
        self.assertEqual(protected["authorization_servers"], ["https://superpowers.example.com"])


class AuthMiddlewareTests(unittest.TestCase):
    class _Token:
        def __init__(self, claims):
            self.claims = claims

    class _Ctx:
        def __init__(self, token):
            self.token = token

    def test_allowlisted_login_passes_case_insensitively(self):
        with patch.dict(os.environ, BASE_ENV, clear=True):
            self.assertTrue(
                MODULE._authorized_github_user(self._Ctx(self._Token({"login": "approved-user"})))
            )
            self.assertTrue(
                MODULE._authorized_github_user(self._Ctx(self._Token({"login": "APPROVED-USER"})))
            )

    def test_non_allowlisted_login_and_missing_token_are_denied(self):
        with patch.dict(os.environ, BASE_ENV, clear=True):
            self.assertFalse(
                MODULE._authorized_github_user(self._Ctx(self._Token({"login": "stranger"})))
            )
            self.assertFalse(MODULE._authorized_github_user(self._Ctx(None)))

    def test_static_token_passes_same_allowlist_check(self):
        module = load_server(SUPERPOWERS_MCP_STATIC_TOKENS=f"approved-user:{VALID_TOKEN}")
        env = {**BASE_ENV, "SUPERPOWERS_MCP_STATIC_TOKENS": f"approved-user:{VALID_TOKEN}"}
        with patch.dict(os.environ, env, clear=True):
            token = asyncio.run(module.AUTH_PROVIDER.verify_token(VALID_TOKEN))
            self.assertTrue(module._authorized_github_user(self._Ctx(token)))

    def test_mcp_installs_auth_middleware_and_blocks_unauthenticated_client(self):
        installed = {type(m).__name__ for m in MODULE.mcp.middleware}
        self.assertIn("AuthMiddleware", installed)

        async def scenario():
            with patch.dict(os.environ, BASE_ENV, clear=True):
                async with Client(MODULE.mcp) as client:
                    self.assertEqual(await client.list_tools(), [])
                    self.assertEqual(await client.list_resources(), [])
                    with self.assertRaises(McpError):
                        await client.read_resource("superpowers://skills")

        asyncio.run(scenario())


class McpToolsAndResourcesTests(unittest.TestCase):
    def test_list_skills_returns_metadata_and_sorted_entries(self):
        catalog, _clock, _state = _build_synthetic_catalog()
        with patch.object(MODULE, "CATALOG", catalog):
            result = MODULE.list_skills()

        self.assertEqual(result["repo"], "obra/superpowers")
        self.assertEqual(result["ref"], "main")
        self.assertEqual(result["commit"], "1111111")
        self.assertTrue(result["fetched_at"].endswith("Z"))
        self.assertEqual(result["fetched_at"], "2023-11-14T22:13:20Z")
        self.assertFalse(result["stale"])
        self.assertEqual(result["count"], 2)
        self.assertEqual([s["name"] for s in result["skills"]], ["brainstorming", "using-superpowers"])
        self.assertEqual(
            result["skills"][0]["supporting_files"],
            ["builder-check-prompt.md", "scripts/start-server.sh"],
        )
        self.assertEqual(result["skills"][1]["supporting_files"], [])

    def test_get_skill_returns_content_and_unknown_lists_available_skills(self):
        catalog, _clock, _state = _build_synthetic_catalog()
        with patch.object(MODULE, "CATALOG", catalog):
            result = MODULE.get_skill("brainstorming")
            self.assertEqual(result["name"], "brainstorming")
            self.assertEqual(result["content"], BRAINSTORMING_SKILL_MD)
            self.assertEqual(
                result["supporting_files"],
                ["builder-check-prompt.md", "scripts/start-server.sh"],
            )
            self.assertEqual(result["commit"], "1111111")
            self.assertFalse(result["stale"])

            with self.assertRaises(ValueError) as ctx:
                MODULE.get_skill("does-not-exist")
            message = str(ctx.exception)
            self.assertIn("brainstorming", message)
            self.assertIn("using-superpowers", message)

    def test_get_skill_file_returns_text_and_rejects_traversal_or_missing(self):
        catalog, _clock, _state = _build_synthetic_catalog()
        with patch.object(MODULE, "CATALOG", catalog):
            result = MODULE.get_skill_file("brainstorming", "scripts/start-server.sh")
            self.assertEqual(result["skill"], "brainstorming")
            self.assertEqual(result["path"], "scripts/start-server.sh")
            self.assertEqual(result["content"], "#!/usr/bin/env bash\necho started\n")
            self.assertEqual(result["commit"], "1111111")
            self.assertFalse(result["stale"])

            with self.assertRaises(ValueError):
                MODULE.get_skill_file("brainstorming", "../secret")

            with self.assertRaises(ValueError) as ctx:
                MODULE.get_skill_file("brainstorming", "missing.md")
            self.assertIn("scripts/start-server.sh", str(ctx.exception))

    def test_refresh_skills_respects_cooldown_and_updates_commit_after_cooldown(self):
        catalog, clock, state = _build_synthetic_catalog(min_refresh_interval_seconds=60)
        with patch.object(MODULE, "CATALOG", catalog):
            initial = MODULE.list_skills()
            self.assertEqual(initial["commit"], "1111111")
            self.assertEqual(state["calls"], 1)

            state["serve_v2"] = True
            clock.advance(20)
            skipped = MODULE.refresh_skills()
            self.assertFalse(skipped["refreshed"])
            self.assertTrue(skipped["skipped"])
            self.assertEqual(skipped["commit"], "1111111")
            self.assertEqual(skipped["retry_after_seconds"], 40)
            self.assertEqual(state["calls"], 1)

            clock.advance(45)
            refreshed = MODULE.refresh_skills()
            self.assertTrue(refreshed["refreshed"])
            self.assertTrue(refreshed["changed"])
            self.assertFalse(refreshed["skipped"])
            self.assertFalse(refreshed["stale"])
            self.assertEqual(refreshed["commit"], "2222222")
            self.assertEqual(refreshed["count"], 2)
            self.assertIsNone(refreshed["retry_after_seconds"])
            self.assertIsNone(refreshed["error"])
            self.assertEqual(state["calls"], 2)

    def test_mcp_client_reads_all_resources_and_calls_tools_end_to_end(self):
        catalog, _clock, _state = _build_synthetic_catalog()

        async def scenario():
            with patch.object(MODULE, "CATALOG", catalog), _bypass_auth_middleware(MODULE.mcp):
                async with Client(MODULE.mcp) as client:
                    tools = {t.name: t for t in await client.list_tools()}
                    self.assertEqual(
                        sorted(tools),
                        ["get_skill", "get_skill_file", "list_skills", "refresh_skills"],
                    )
                    for tool in tools.values():
                        self.assertEqual(
                            tool.meta["securitySchemes"],
                            MODULE.TOOL_META["securitySchemes"],
                        )
                    self.assertTrue(tools["list_skills"].annotations.read_only_hint)
                    self.assertTrue(tools["get_skill"].annotations.read_only_hint)
                    self.assertTrue(tools["get_skill_file"].annotations.read_only_hint)
                    self.assertFalse(tools["refresh_skills"].annotations.read_only_hint)

                    call_res = await client.call_tool("list_skills", {})
                    self.assertEqual(call_res.data["count"], 2)
                    self.assertEqual(call_res.data["commit"], "1111111")

                    skill_call = await client.call_tool("get_skill", {"name": "brainstorming"})
                    self.assertEqual(skill_call.data["content"], BRAINSTORMING_SKILL_MD)

                    file_call = await client.call_tool(
                        "get_skill_file",
                        {"name": "brainstorming", "path": "scripts/start-server.sh"},
                    )
                    self.assertEqual(file_call.data["content"], "#!/usr/bin/env bash\necho started\n")

                    index_contents = await client.read_resource("superpowers://skills")
                    self.assertEqual(len(index_contents), 1)
                    index_data = json.loads(index_contents[0].text)
                    self.assertEqual(index_data["count"], 2)
                    self.assertEqual(
                        [s["name"] for s in index_data["skills"]],
                        ["brainstorming", "using-superpowers"],
                    )

                    skill_contents = await client.read_resource("superpowers://skills/brainstorming")
                    self.assertEqual(len(skill_contents), 1)
                    self.assertEqual(skill_contents[0].text, BRAINSTORMING_SKILL_MD)

                    nested_contents = await client.read_resource(
                        "superpowers://skills/brainstorming/scripts/start-server.sh"
                    )
                    self.assertEqual(len(nested_contents), 1)
                    self.assertEqual(
                        nested_contents[0].text,
                        "#!/usr/bin/env bash\necho started\n",
                    )

        asyncio.run(scenario())

    def test_mcp_client_rejects_resource_path_traversal(self):
        catalog, _clock, _state = _build_synthetic_catalog()

        async def scenario():
            with patch.object(MODULE, "CATALOG", catalog), _bypass_auth_middleware(MODULE.mcp):
                async with Client(MODULE.mcp) as client:
                    for uri in (
                        "superpowers://skills/brainstorming/../../etc/passwd",
                        "superpowers://skills/brainstorming/scripts/../secret",
                    ):
                        with self.subTest(uri=uri):
                            with self.assertRaises(McpError):
                                await client.read_resource(uri)

        asyncio.run(scenario())


class ImportAndBootTests(unittest.TestCase):
    def test_importing_server_makes_zero_http_calls(self):
        with patch.object(
            httpx,
            "Client",
            side_effect=AssertionError("importing server.py must not open HTTP connections"),
        ):
            module = load_server()
        self.assertIsInstance(module.CATALOG, skills_store.SkillCatalog)

    def test_main_skips_warm_up_when_boot_sync_is_zero(self):
        for boot_sync in ("0", " 0 "):
            with self.subTest(boot_sync=boot_sync):
                with patch.dict(
                    os.environ, {**BASE_ENV, "SUPERPOWERS_MCP_BOOT_SYNC": boot_sync}, clear=True
                ):
                    with patch.object(MODULE.logging, "basicConfig"), patch.object(
                        MODULE.CATALOG, "warm_up"
                    ) as mock_warm_up, patch.object(MODULE.mcp, "run") as mock_run, patch.object(
                        sys, "argv", ["server.py"]
                    ):
                        MODULE.main()
                mock_warm_up.assert_not_called()
                mock_run.assert_called_once_with(transport="http", host="127.0.0.1", port=8765)

    def test_main_runs_warm_up_when_boot_sync_is_enabled_and_survives_offline_upstream(self):
        def offline_handler(_request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("upstream offline")

        offline_catalog = skills_store.SkillCatalog(
            skills_store.validate_upstream_config("obra/superpowers", "main", 86400, 60),
            transport=httpx.MockTransport(offline_handler),
        )
        with patch.dict(os.environ, {**BASE_ENV, "SUPERPOWERS_MCP_BOOT_SYNC": "1"}, clear=True):
            with patch.object(MODULE.logging, "basicConfig"), patch.object(
                MODULE, "CATALOG", offline_catalog
            ), patch.object(MODULE.mcp, "run") as mock_run, patch.object(
                sys, "argv", ["server.py", "--host", "0.0.0.0", "--port", "9000"]
            ), self.assertLogs(skills_store.logger, level="WARNING"):
                MODULE.main()
        mock_run.assert_called_once_with(transport="http", host="0.0.0.0", port=9000)

    def test_main_fails_fast_on_invalid_upstream_env(self):
        bad_env = {**BASE_ENV, "SUPERPOWERS_MCP_UPSTREAM_REPO": "not-a-valid-repo"}
        with patch.dict(os.environ, bad_env, clear=True):
            with patch.object(MODULE.logging, "basicConfig"), patch.object(
                MODULE.mcp, "run"
            ) as mock_run, patch.object(sys, "argv", ["server.py"]):
                with self.assertRaises(RuntimeError):
                    MODULE.main()
        mock_run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
