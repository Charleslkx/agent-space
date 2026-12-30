"""OAuth client compatibility contract shared by every MCP service.

The static checks run anywhere. The registration checks import each service and
need its dependencies, so run them from the mcp/ directory with that service's
environment (running from the repository root clashes with the mcp package):

    MCP_SERVICE=exa-pro exa-pro/deploy/python/.venv/bin/python -B -m unittest tests.test_oauth_clients

Without MCP_SERVICE every service is tried and those that cannot be imported are
skipped.
"""
import ast
import asyncio
import importlib.util
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SERVERS = {
    'brave-search-pro': ('server.py', 'BRAVE_MCP'),
    'firecrawl-pro': ('server.py', 'FIRECRAWL_MCP'),
    'exa-pro': ('server.py', 'EXA_MCP'),
    'lark-cli-pro': ('server.py', 'LARK_CLI_MCP'),
    'colab-cli-mcp': ('server.py', 'COLAB_MCP'),
    'superpowers-pro': ('server.py', 'SUPERPOWERS_MCP'),
    'lark-doc-pro': ('scripts/mcp_server.py', 'LARK_MCP'),
}

GEMINI_WEB = [
    f'https://{host}.googleusercontent.com/{path}/user_bound_custom-mcp-*'
    for host in ('oauth-redirect', 'oauth-redirect-sandbox', 'oauth-redirect-test')
    for path in ('r', 'a')
]
# Callbacks each client documents or was observed sending. A client fails to
# register when any URI in its request is missing, so the whole set must stay.
REQUIRED_CALLBACKS = {
    'Claude web, Desktop, mobile, Cowork': ['https://claude.ai/api/mcp/auth_callback',
                                            'https://claude.com/api/mcp/auth_callback'],
    'Claude Desktop plugin DCR': ['claude://claude.ai/mcp-auth-callback/sdk'],
    'Claude Desktop managed OAuth': ['http://127.0.0.1:53280/callback'],
    'Claude Code': ['http://localhost:3118/callback', 'http://127.0.0.1:3118/callback'],
    'ChatGPT': ['https://chatgpt.com/connector_platform_oauth_redirect',
                'https://chatgpt.com/connector/oauth/AbC123'],
    'Codex CLI': ['http://127.0.0.1:45249/callback/SnTi2XH0tVcp',
                  'http://127.0.0.1:45249/callback'],
    'Gemini web': [uri.replace('*', 'example') for uri in GEMINI_WEB],
    'Gemini CLI': ['http://localhost:7777/oauth/callback'],
    'Gemini Enterprise': ['https://vertexaisearch.cloud.google.com/oauth-redirect'],
    'Google Antigravity': ['https://antigravity.google/oauth-callback'],
    'Grok': ['https://grok.com/connectors-oauth-exchange-code/',
             'https://console.x.ai/connectors-oauth-exchange-code/'],
    'Cursor': ['http://localhost:8787/callback', 'https://cursor.com/agents/mcp/oauth/callback',
               'https://www.cursor.com/agents/mcp/oauth/callback',
               'cursor://anysphere.cursor-mcp/oauth/callback'],
    'VS Code': ['http://127.0.0.1:33418/', 'https://vscode.dev/redirect'],
    'MCP Inspector': ['http://localhost:6274/oauth/callback'],
    'IPv6 loopback': ['http://[::1]:5555/callback'],
}
REJECTED_CALLBACKS = [
    'https://oauth-redirect.googleusercontent.com/r/unrelated',
    'https://evil.example.com/callback',
    'https://chatgpt.com/other',
    'http://evil.example.com:8080/callback',
]


def _allowlist(service):
    """Resolve ALLOWED_CLIENT_REDIRECT_URIS from source without importing it."""
    path, _ = SERVERS[service]
    tree = ast.parse((ROOT / service / path).read_text(encoding='utf-8'))
    constants = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            name, value = node.targets[0].id, node.value
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                constants[name] = value.value
            elif name == 'ALLOWED_CLIENT_REDIRECT_URIS':
                return [item.value if isinstance(item, ast.Constant) else constants[item.id]
                        for item in value.elts]
    raise AssertionError(f'{service} has no ALLOWED_CLIENT_REDIRECT_URIS')


class AllowlistTests(unittest.TestCase):
    def test_services_share_one_allowlist_apart_from_their_workbuddy_callback(self):
        shared = {}
        for service in SERVERS:
            with self.subTest(service=service):
                allowlist = _allowlist(service)
                workbuddy = [uri for uri in allowlist if uri.startswith('workbuddy://')]
                self.assertEqual(len(workbuddy), 1)
                shared[service] = [uri for uri in allowlist if uri not in workbuddy]
        first = next(iter(shared.values()))
        for service, allowlist in shared.items():
            with self.subTest(service=service):
                self.assertEqual(allowlist, first)

    def test_gemini_web_hosts_and_paths_are_all_allowed(self):
        for service in SERVERS:
            with self.subTest(service=service):
                allowlist = _allowlist(service)
                for pattern in GEMINI_WEB:
                    self.assertIn(pattern, allowlist)


def _base_url(service):
    # lark-cli-pro requires its public origin to start with lark.
    return 'https://lark.example.com' if service == 'lark-cli-pro' else f'https://{service}.example.com'


def _load(service):
    path, prefix = SERVERS[service]
    environment = {
        **os.environ,
        f'{prefix}_BASE_URL': _base_url(service),
        f'{prefix}_GITHUB_CLIENT_ID': 'client', f'{prefix}_GITHUB_CLIENT_SECRET': 'secret',
        f'{prefix}_GITHUB_USERS': 'Your-GitHub-Login', f'{prefix}_JWT_SIGNING_KEY': 'a' * 64,
        f'{prefix}_STORAGE_KEY': 'hCiJ0nRZ1zHMS0ZbLhCiT6VJmwCJ7bYbTuEIhTVpBAY=',
        f'{prefix}_REDIS_PASSWORD': 'redis-password', 'EXA_MCP_BOOT_PROBE': '0',
        'SUPERPOWERS_MCP_BOOT_SYNC': '0',
    }
    spec = importlib.util.spec_from_file_location(f'oauth_contract_{service.replace("-", "_")}',
                                                  ROOT / service / path)
    module = importlib.util.module_from_spec(spec)
    # Register the module and its directory as a normal import would, so sibling
    # imports and pydantic's annotation lookups resolve.
    sys.modules[spec.name] = module
    with patch.dict(os.environ, environment, clear=True), \
            patch.object(sys, 'path', [str((ROOT / service / path).parent), *sys.path]):
        spec.loader.exec_module(module)
    return module


def _services_under_test():
    selected = os.environ.get('MCP_SERVICE')
    return [selected] if selected else list(SERVERS)


class RegistrationTests(unittest.TestCase):
    def test_public_origin_contract(self):
        for service in _services_under_test():
            with self.subTest(service=service):
                try:
                    module = _load(service)
                except ImportError as error:
                    if os.environ.get('MCP_SERVICE'):
                        raise
                    self.skipTest(f'{service} dependencies are not installed: {error}')
                origin = _base_url(service)
                with patch.dict(os.environ, {module.BASE_URL_ENV: origin + '/'}):
                    self.assertEqual(module._base_url(), origin)
                for suffix in ('//', '/path', '/;params', '?', '#', ':', ':0', ':65536', ' bad'):
                    with self.subTest(suffix=suffix), \
                            patch.dict(os.environ, {module.BASE_URL_ENV: origin + suffix}), \
                            self.assertRaises(RuntimeError):
                        module._base_url()

    def test_registration_metadata_and_token_auth(self):
        for service in _services_under_test():
            with self.subTest(service=service):
                try:
                    module = _load(service)
                    try:
                        import httpx
                    except ImportError:
                        import httpx2 as httpx
                    from key_value.aio.stores.memory import MemoryStore
                    from starlette.applications import Starlette
                except ImportError as error:
                    if os.environ.get('MCP_SERVICE'):
                        raise
                    self.skipTest(f'{service} dependencies are not installed: {error}')
                asyncio.run(self._exercise(service, module, httpx, MemoryStore, Starlette))

    async def _exercise(self, service, module, httpx, MemoryStore, Starlette):
        base_url = _base_url(service)
        provider = module._OriginCompatibleGitHubProvider(
            client_id='client', client_secret='secret', jwt_signing_key='a' * 64,
            base_url=base_url, resource_base_url=base_url, required_scopes=['read:user'],
            client_storage=MemoryStore(),
            allowed_client_redirect_uris=module.ALLOWED_CLIENT_REDIRECT_URIS,
        )
        app = Starlette(routes=provider.get_routes('/mcp'))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base_url) as client:
            metadata = (await client.get('/.well-known/oauth-authorization-server')).json()
            self.assertEqual(metadata['issuer'], base_url)
            self.assertTrue(metadata['authorization_response_iss_parameter_supported'])
            self.assertEqual(metadata['authorization_endpoint'], f'{base_url}/authorize')
            self.assertEqual(metadata['token_endpoint'], f'{base_url}/token')
            self.assertEqual(metadata['registration_endpoint'], f'{base_url}/register')
            methods = metadata['token_endpoint_auth_methods_supported']
            self.assertEqual(methods[:2], ['client_secret_post', 'client_secret_basic'])
            self.assertIn('none', methods)
            self.assertTrue(metadata['client_id_metadata_document_supported'])

            protected = (await client.get('/.well-known/oauth-protected-resource/mcp')).json()
            self.assertEqual(protected['resource'], f'{base_url}/mcp')
            self.assertEqual(protected['authorization_servers'], [base_url])

            async def register(redirect_uris, method='client_secret_post'):
                return await client.post('/register', json={
                    'client_name': 'contract', 'redirect_uris': redirect_uris,
                    'grant_types': ['authorization_code', 'refresh_token'],
                    'response_types': ['code'], 'token_endpoint_auth_method': method,
                })

            for name, uris in REQUIRED_CALLBACKS.items():
                response = await register(uris)
                self.assertEqual(response.status_code, 201, f'{name}: {response.text}')
            for uri in REJECTED_CALLBACKS:
                self.assertEqual((await register([uri])).status_code, 400, uri)

            for method in ('client_secret_post', 'client_secret_basic'):
                registered = (await register(REQUIRED_CALLBACKS['Gemini web'], method)).json()
                self.assertEqual(registered['token_endpoint_auth_method'], method)
                self.assertTrue(registered['client_secret'])
                stored = await provider.get_client(registered['client_id'])
                self.assertEqual(stored.client_secret, registered['client_secret'])
            public = (await register(['http://localhost:7777/oauth/callback'], 'none')).json()
            self.assertEqual(public['token_endpoint_auth_method'], 'none')
            self.assertNotIn('client_secret', public)

            confidential = (await register(REQUIRED_CALLBACKS['Gemini web'])).json()
            token = await client.post('/token', data={
                'grant_type': 'authorization_code', 'code': 'unknown',
                'redirect_uri': REQUIRED_CALLBACKS['Gemini web'][0], 'code_verifier': 'x' * 43,
                'client_id': confidential['client_id'], 'client_secret': 'wrong',
            })
            self.assertEqual(token.status_code, 401)
            self.assertEqual(token.json()['error'], 'invalid_client')

    def test_local_session_survives_upstream_revocation_and_refresh(self):
        for service in _services_under_test():
            with self.subTest(service=service):
                try:
                    module = _load(service)
                    from fastmcp.server.auth.auth import AccessToken, TokenVerificationError
                    from fastmcp.server.auth.oauth_proxy.models import (
                        ClientCode,
                        JTIMapping,
                        UpstreamTokenSet,
                    )
                    from fastmcp.server.auth.oauth_proxy.upstream import OAuthError
                    from key_value.aio.stores.memory import MemoryStore
                    from mcp.server.auth.provider import AuthorizationCode, TokenError
                except ImportError as error:
                    if os.environ.get('MCP_SERVICE'):
                        raise
                    self.skipTest(f'{service} dependencies are not installed: {error}')
                asyncio.run(self._exercise_local_session(
                    service, module, AccessToken, TokenVerificationError,
                    ClientCode, JTIMapping, UpstreamTokenSet, OAuthError,
                    MemoryStore, AuthorizationCode, TokenError,
                ))

    async def _exercise_local_session(
        self, service, module, AccessToken, TokenVerificationError,
        ClientCode, JTIMapping, UpstreamTokenSet, OAuthError,
        MemoryStore, AuthorizationCode, TokenError,
    ):
        import time
        from mcp.shared.auth import OAuthClientInformationFull

        base_url = _base_url(service)
        provider = module._OriginCompatibleGitHubProvider(
            client_id='client', client_secret='secret', jwt_signing_key='a' * 64,
            base_url=base_url, resource_base_url=base_url, required_scopes=['read:user'],
            client_storage=MemoryStore(),
            allowed_client_redirect_uris=module.ALLOWED_CLIENT_REDIRECT_URIS,
        )
        provider.get_routes('/mcp')

        client = OAuthClientInformationFull(
            client_id='test-client',
            redirect_uris=['http://localhost:7777/oauth/callback'],
            grant_types=['authorization_code', 'refresh_token'],
            response_types=['code'],
            token_endpoint_auth_method='none',
        )
        await provider.register_client(client)
        stored_client = await provider.get_client('test-client')

        # 1. Login verifies GitHub once, then local session survives upstream revocation/outage.
        verify_calls = 0

        async def verify_once(tok):
            nonlocal verify_calls
            verify_calls += 1
            if verify_calls == 1:
                return AccessToken(
                    token=tok,
                    client_id='12345',
                    subject='12345',
                    scopes=['read:user'],
                    claims={'sub': '12345', 'login': 'Your-GitHub-Login'},
                )
            return None

        now = time.time()
        code_value = 'code-local-session'
        await provider._code_store.put(
            key=code_value,
            value=ClientCode(
                code=code_value,
                client_id='test-client',
                redirect_uri='http://localhost:7777/oauth/callback',
                code_challenge=None,
                code_challenge_method='S256',
                scopes=['read:user'],
                idp_tokens={
                    'access_token': 'test-upstream-initial',
                    'token_type': 'Bearer',
                    'scope': 'read:user',
                },
                expires_at=now + 300,
                created_at=now,
            ),
            ttl=300,
        )
        auth_code = AuthorizationCode(
            code=code_value,
            scopes=['read:user'],
            expires_at=now + 300,
            client_id='test-client',
            code_challenge='',
            redirect_uri='http://localhost:7777/oauth/callback',
            redirect_uri_provided_explicitly=True,
        )
        with patch.object(provider._token_validator, 'verify_token', side_effect=verify_once):
            issued = await provider.exchange_authorization_code(stored_client, auth_code)
            self.assertEqual(verify_calls, 1)

            # Even when GitHub revokes the upstream token (returns None), local load succeeds.
            loaded = await provider.load_access_token(issued.access_token)
            self.assertIsNotNone(loaded)
            self.assertEqual(loaded.claims.get('login'), 'Your-GitHub-Login')
            self.assertEqual(loaded.subject, '12345')
            self.assertEqual(loaded.scopes, ['read:user'])
            self.assertEqual(verify_calls, 1)

        # Even if GitHub is completely unreachable, local load still succeeds.
        with patch.object(
            provider._token_validator,
            'verify_token',
            side_effect=TokenVerificationError('GitHub unreachable'),
        ):
            loaded_offline = await provider.load_access_token(issued.access_token)
            self.assertIsNotNone(loaded_offline)
            self.assertEqual(loaded_offline.claims.get('login'), 'Your-GitHub-Login')

        # Deleting JTI mapping immediately revokes access locally.
        jti = provider.jwt_issuer.verify_token(issued.access_token)['jti']
        await provider._jti_mapping_store.delete(key=jti)
        self.assertIsNone(await provider.load_access_token(issued.access_token))

        # 2. Expiring GitHub OAuth app (8h + refresh) gets long-lived FastMCP access token
        #    and refreshes locally without hitting GitHub.
        exp_code = 'code-expiring-app'
        await provider._code_store.put(
            key=exp_code,
            value=ClientCode(
                code=exp_code,
                client_id='test-client',
                redirect_uri='http://localhost:7777/oauth/callback',
                code_challenge=None,
                code_challenge_method='S256',
                scopes=['read:user'],
                idp_tokens={
                    'access_token': 'test-upstream-expiring',
                    'expires_in': 28800,
                    'refresh_token': 'test-upstream-refresh',
                    'refresh_token_expires_in': 15724800,
                    'token_type': 'Bearer',
                    'scope': 'read:user',
                },
                expires_at=now + 300,
                created_at=now,
            ),
            ttl=300,
        )
        exp_auth_code = AuthorizationCode(
            code=exp_code,
            scopes=['read:user'],
            expires_at=now + 300,
            client_id='test-client',
            code_challenge='',
            redirect_uri='http://localhost:7777/oauth/callback',
            redirect_uri_provided_explicitly=True,
        )

        async def verify_expiring(tok):
            return AccessToken(
                token=tok,
                client_id='12345',
                subject='12345',
                scopes=['read:user'],
                claims={'sub': '12345', 'login': 'Your-GitHub-Login'},
            )

        with patch.object(provider._token_validator, 'verify_token', side_effect=verify_expiring):
            exp_issued = await provider.exchange_authorization_code(stored_client, exp_auth_code)
        self.assertGreaterEqual(exp_issued.expires_in, 30 * 24 * 3600)
        self.assertIsNotNone(exp_issued.refresh_token)

        loaded_rt = await provider.load_refresh_token(stored_client, exp_issued.refresh_token)
        self.assertIsNotNone(loaded_rt)
        with patch.object(
            provider,
            '_upstream_oauth_client',
            side_effect=AssertionError('local refresh must not contact GitHub'),
        ), patch.object(
            provider._token_validator,
            'verify_token',
            side_effect=AssertionError('local refresh must not contact GitHub'),
        ):
            refreshed = await provider.exchange_refresh_token(stored_client, loaded_rt, ['read:user'])
            self.assertGreaterEqual(refreshed.expires_in, 30 * 24 * 3600)
            self.assertIsNotNone(refreshed.refresh_token)
            self.assertNotEqual(refreshed.refresh_token, exp_issued.refresh_token)
            refreshed_access = await provider.load_access_token(refreshed.access_token)
            self.assertIsNotNone(refreshed_access)
            self.assertEqual(refreshed_access.claims.get('login'), 'Your-GitHub-Login')

        # 3. Pre-upgrade legacy token (no upstream_claims in JWT/storage) migrates on first load.
        legacy_jti = 'legacy-jti-1234567890'
        legacy_ut_id = 'legacy-ut-1234567890'
        legacy_jwt = provider.jwt_issuer.issue_access_token(
            client_id='test-client',
            scopes=['read:user'],
            jti=legacy_jti,
            expires_in=3600,
        )
        await provider._upstream_token_store.put(
            key=legacy_ut_id,
            value=UpstreamTokenSet(
                upstream_token_id=legacy_ut_id,
                access_token='test-upstream-legacy',
                refresh_token=None,
                refresh_token_expires_at=None,
                expires_at=now + 3600,
                token_type='Bearer',
                scope='read:user',
                client_id='test-client',
                created_at=now,
                raw_token_data={'access_token': 'test-upstream-legacy', 'scope': 'read:user'},
            ),
            ttl=3600,
        )
        await provider._jti_mapping_store.put(
            key=legacy_jti,
            value=JTIMapping(jti=legacy_jti, upstream_token_id=legacy_ut_id, created_at=now),
            ttl=3600,
        )
        legacy_calls = 0

        async def verify_legacy_once(tok):
            nonlocal legacy_calls
            legacy_calls += 1
            if legacy_calls == 1:
                return AccessToken(
                    token=tok,
                    client_id='12345',
                    subject='12345',
                    scopes=['read:user'],
                    claims={'sub': '12345', 'login': 'Your-GitHub-Login'},
                )
            return None

        with patch.object(provider._token_validator, 'verify_token', side_effect=verify_legacy_once):
            first = await provider.load_access_token(legacy_jwt)
            self.assertIsNotNone(first)
            self.assertEqual(first.claims.get('login'), 'Your-GitHub-Login')
            self.assertEqual(legacy_calls, 1)

            # Second call succeeds locally even though GitHub now returns None.
            second = await provider.load_access_token(legacy_jwt)
            self.assertIsNotNone(second)
            self.assertEqual(second.claims.get('login'), 'Your-GitHub-Login')
            self.assertEqual(legacy_calls, 1)

        # 4. Login fails closed if GitHub verification rejects the token.
        bad_code = 'code-bad-github'
        await provider._code_store.put(
            key=bad_code,
            value=ClientCode(
                code=bad_code,
                client_id='test-client',
                redirect_uri='http://localhost:7777/oauth/callback',
                code_challenge=None,
                code_challenge_method='S256',
                scopes=['read:user'],
                idp_tokens={'access_token': 'test-upstream-bad', 'token_type': 'Bearer', 'scope': 'read:user'},
                expires_at=now + 300,
                created_at=now,
            ),
            ttl=300,
        )
        bad_auth_code = AuthorizationCode(
            code=bad_code,
            scopes=['read:user'],
            expires_at=now + 300,
            client_id='test-client',
            code_challenge='',
            redirect_uri='http://localhost:7777/oauth/callback',
            redirect_uri_provided_explicitly=True,
        )
        with patch.object(provider._token_validator, 'verify_token', return_value=None):
            with self.assertRaises(TokenError) as exc_info:
                await provider.exchange_authorization_code(stored_client, bad_auth_code)
            self.assertEqual(exc_info.exception.error, 'invalid_grant')

        # 5. Legacy upstream bad_refresh_token maps to TokenError('invalid_grant'), not 500.
        legacy_rt_jti = 'legacy-rt-jti-123456'
        legacy_rt_ut = 'legacy-rt-ut-123456'
        legacy_rt_jwt = provider.jwt_issuer.issue_refresh_token(
            client_id='test-client',
            scopes=['read:user'],
            jti=legacy_rt_jti,
            expires_in=3600,
        )
        await provider._upstream_token_store.put(
            key=legacy_rt_ut,
            value=UpstreamTokenSet(
                upstream_token_id=legacy_rt_ut,
                access_token='test-upstream-old',
                refresh_token='test-upstream-bad-refresh',
                refresh_token_expires_at=now + 3600,
                expires_at=now - 10,
                token_type='Bearer',
                scope='read:user',
                client_id='test-client',
                created_at=now - 3600,
                raw_token_data={'access_token': 'test-upstream-old', 'refresh_token': 'test-upstream-bad-refresh'},
            ),
            ttl=3600,
        )
        await provider._jti_mapping_store.put(
            key=legacy_rt_jti,
            value=JTIMapping(jti=legacy_rt_jti, upstream_token_id=legacy_rt_ut, created_at=now),
            ttl=3600,
        )
        from fastmcp.server.auth.oauth_proxy.models import RefreshTokenMetadata, _hash_token
        await provider._refresh_token_store.put(
            key=_hash_token(legacy_rt_jwt),
            value=RefreshTokenMetadata(
                client_id='test-client',
                scopes=['read:user'],
                expires_at=int(now) + 3600,
                created_at=now,
            ),
            ttl=3600,
        )
        legacy_loaded_rt = await provider.load_refresh_token(stored_client, legacy_rt_jwt)

        class _FailingUpstreamClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def refresh_token(self, **kwargs):
                raise OAuthError('bad_refresh_token', 'The refresh token passed is incorrect or expired.')

        with patch.object(provider, '_upstream_oauth_client', return_value=_FailingUpstreamClient()):
            with self.assertRaises(TokenError) as exc_info:
                await provider.exchange_refresh_token(stored_client, legacy_loaded_rt, ['read:user'])
            self.assertEqual(exc_info.exception.error, 'invalid_grant')

    def test_slashless_issuer_rfc9207_and_legacy_jwt_compatibility(self):
        for service in _services_under_test():
            with self.subTest(service=service):
                try:
                    module = _load(service)
                    try:
                        import httpx
                    except ImportError:
                        import httpx2 as httpx
                    from fastmcp.server.auth.jwt_issuer import JWTIssuer
                    from fastmcp.server.auth.oauth_proxy.models import (
                        JTIMapping,
                        OAuthTransaction,
                        RefreshTokenMetadata,
                        UpstreamTokenSet,
                        _hash_token,
                    )
                    from fastmcp.server.auth.providers.github import GitHubProvider
                    from key_value.aio.stores.memory import MemoryStore
                    from mcp.client.auth.utils import (
                        validate_authorization_response_iss,
                        validate_metadata_issuer,
                    )
                    from mcp.server.auth.provider import AuthorizationParams
                    from mcp.shared.auth import OAuthMetadata
                    from starlette.applications import Starlette
                except ImportError as error:
                    if os.environ.get('MCP_SERVICE'):
                        raise
                    self.skipTest(f'{service} dependencies are not installed: {error}')
                asyncio.run(self._exercise_issuer_compatibility(
                    service, module, httpx, JWTIssuer,
                    JTIMapping, OAuthTransaction, RefreshTokenMetadata, UpstreamTokenSet, _hash_token,
                    GitHubProvider, MemoryStore,
                    validate_authorization_response_iss, validate_metadata_issuer,
                    AuthorizationParams, OAuthMetadata, Starlette,
                ))

    async def _exercise_issuer_compatibility(
        self, service, module, httpx, JWTIssuer,
        JTIMapping, OAuthTransaction, RefreshTokenMetadata, UpstreamTokenSet, _hash_token,
        GitHubProvider, MemoryStore,
        validate_authorization_response_iss, validate_metadata_issuer,
        AuthorizationParams, OAuthMetadata, Starlette,
    ):
        import time
        from urllib.parse import parse_qs, urlparse

        base_url = _base_url(service)
        # Trailing slashes passed directly to the provider must normalize to slashless origin URLs.
        provider = module._OriginCompatibleGitHubProvider(
            client_id='client', client_secret='secret', jwt_signing_key='a' * 64,
            base_url=f'{base_url}/', resource_base_url=f'{base_url}/',
            required_scopes=['read:user'], client_storage=MemoryStore(),
            allowed_client_redirect_uris=module.ALLOWED_CLIENT_REDIRECT_URIS,
        )
        app = Starlette(routes=provider.get_routes('/mcp'))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=base_url,
            follow_redirects=False,
        ) as client:
            protected = (await client.get('/.well-known/oauth-protected-resource/mcp')).json()
            self.assertEqual(protected['resource'], f'{base_url}/mcp')
            self.assertEqual(protected['authorization_servers'], [base_url])

            metadata_json = (await client.get('/.well-known/oauth-authorization-server')).json()
            self.assertEqual(metadata_json['issuer'], base_url)
            self.assertTrue(metadata_json['authorization_response_iss_parameter_supported'])
            oauth_metadata = OAuthMetadata.model_validate(metadata_json)
            validate_metadata_issuer(oauth_metadata, base_url)

            redirect_uri = 'http://localhost:7777/oauth/callback'
            registered = (await client.post('/register', json={
                'client_name': 'issuer-contract',
                'redirect_uris': [redirect_uri],
                'grant_types': ['authorization_code', 'refresh_token'],
                'response_types': ['code'],
                'token_endpoint_auth_method': 'none',
            })).json()
            client_id = registered['client_id']

            # RFC 9207: /authorize error redirect carries slashless `iss` matching metadata.
            auth_err = await client.get('/authorize', params={
                'client_id': client_id,
                'redirect_uri': redirect_uri,
                'response_type': 'token',
                'state': 'state-auth-err',
            })
            self.assertEqual(auth_err.status_code, 302)
            auth_err_query = parse_qs(urlparse(auth_err.headers['location']).query)
            self.assertEqual(auth_err_query.get('iss'), [base_url])
            validate_authorization_response_iss(auth_err_query['iss'][0], oauth_metadata)

            # RFC 9207: /auth/callback error redirect carries slashless `iss` matching metadata.
            now = time.time()
            err_txn_id = 'txn-callback-err'
            await provider._transaction_store.put(
                key=err_txn_id,
                value=OAuthTransaction(
                    txn_id=err_txn_id,
                    client_id=client_id,
                    client_redirect_uri=redirect_uri,
                    client_state='state-cb-err',
                    code_challenge='challenge',
                    code_challenge_method='S256',
                    scopes=['read:user'],
                    created_at=now,
                ),
                ttl=300,
            )
            cb_err = await client.get('/auth/callback', params={
                'error': 'access_denied',
                'state': err_txn_id,
            })
            self.assertEqual(cb_err.status_code, 302)
            cb_err_query = parse_qs(urlparse(cb_err.headers['location']).query)
            self.assertEqual(cb_err_query.get('iss'), [base_url])
            validate_authorization_response_iss(cb_err_query['iss'][0], oauth_metadata)

            # RFC 9207: /auth/callback success redirect carries slashless `iss` matching metadata.
            ok_txn_id = 'txn-callback-ok'
            consent_token = 'consent-tok-ok'
            await provider._transaction_store.put(
                key=ok_txn_id,
                value=OAuthTransaction(
                    txn_id=ok_txn_id,
                    client_id=client_id,
                    client_redirect_uri=redirect_uri,
                    client_state='state-cb-ok',
                    code_challenge='challenge',
                    code_challenge_method='S256',
                    scopes=['read:user'],
                    created_at=now,
                    consent_token=consent_token,
                ),
                ttl=300,
            )

            class _FakeUpstreamClient:
                async def __aenter__(self):
                    return self

                async def __aexit__(self, *args):
                    return False

                async def fetch_token(self, **kwargs):
                    return {
                        'access_token': 'upstream-ok-token',
                        'token_type': 'Bearer',
                        'scope': 'read:user',
                    }

            cookie_name = provider._consent_binding_cookie_name(ok_txn_id)
            cookie_value = provider._sign_cookie(consent_token)
            with patch.object(provider, '_upstream_oauth_client', return_value=_FakeUpstreamClient()):
                cb_ok = await client.get(
                    '/auth/callback',
                    params={'code': 'idp-code-ok', 'state': ok_txn_id},
                    headers={'cookie': f'{cookie_name}={cookie_value}'},
                )
            self.assertEqual(cb_ok.status_code, 302)
            cb_ok_query = parse_qs(urlparse(cb_ok.headers['location']).query)
            self.assertIn('code', cb_ok_query)
            self.assertEqual(cb_ok_query.get('iss'), [base_url])
            validate_authorization_response_iss(cb_ok_query['iss'][0], oauth_metadata)

        # Legacy trailing-slash FastMCP JWTs remain valid for load, refresh, and revoke.
        stored_client = await provider.get_client(client_id)
        legacy_issuer = JWTIssuer(
            issuer=f'{base_url}/',
            audience=f'{base_url}/mcp',
            signing_key=provider._jwt_signing_key,
        )
        identity = {'sub': '12345', 'login': 'Your-GitHub-Login', 'scopes': ['read:user']}
        now = time.time()
        legacy_ut_id = 'legacy-slash-ut'
        legacy_access_jti = 'legacy-slash-access-jti'
        legacy_refresh_jti = 'legacy-slash-refresh-jti'
        legacy_access = legacy_issuer.issue_access_token(
            client_id=client_id,
            scopes=['read:user'],
            jti=legacy_access_jti,
            expires_in=3600,
            upstream_claims=identity,
        )
        legacy_refresh = legacy_issuer.issue_refresh_token(
            client_id=client_id,
            scopes=['read:user'],
            jti=legacy_refresh_jti,
            expires_in=7200,
            upstream_claims=identity,
        )
        await provider._upstream_token_store.put(
            key=legacy_ut_id,
            value=UpstreamTokenSet(
                upstream_token_id=legacy_ut_id,
                access_token='upstream-legacy-slash',
                refresh_token=None,
                refresh_token_expires_at=None,
                expires_at=now + 3600,
                token_type='Bearer',
                scope='read:user',
                client_id=client_id,
                created_at=now,
                raw_token_data={'access_token': 'upstream-legacy-slash', 'scope': 'read:user'},
                upstream_claims=identity,
            ),
            ttl=7200,
        )
        await provider._jti_mapping_store.put(
            key=legacy_access_jti,
            value=JTIMapping(jti=legacy_access_jti, upstream_token_id=legacy_ut_id, created_at=now),
            ttl=3600,
        )
        await provider._jti_mapping_store.put(
            key=legacy_refresh_jti,
            value=JTIMapping(jti=legacy_refresh_jti, upstream_token_id=legacy_ut_id, created_at=now),
            ttl=7200,
        )
        await provider._refresh_token_store.put(
            key=_hash_token(legacy_refresh),
            value=RefreshTokenMetadata(
                client_id=client_id,
                scopes=['read:user'],
                expires_at=int(now) + 7200,
                created_at=now,
            ),
            ttl=7200,
        )

        loaded_legacy = await provider.load_access_token(legacy_access)
        self.assertIsNotNone(loaded_legacy)
        self.assertEqual(loaded_legacy.claims.get('login'), 'Your-GitHub-Login')
        self.assertEqual(loaded_legacy.scopes, ['read:user'])

        loaded_legacy_rt = await provider.load_refresh_token(stored_client, legacy_refresh)
        self.assertIsNotNone(loaded_legacy_rt)
        refreshed = await provider.exchange_refresh_token(stored_client, loaded_legacy_rt, ['read:user'])
        self.assertEqual(provider.jwt_issuer.verify_token(refreshed.access_token)['iss'], base_url)
        self.assertEqual(
            provider.jwt_issuer.verify_token(refreshed.refresh_token, expected_token_use='refresh')['iss'],
            base_url,
        )

        # Revoking a legacy trailing-slash refresh token must end the entire grant locally.
        revoke_ut_id = 'legacy-slash-revoke-ut'
        revoke_access_jti = 'legacy-slash-revoke-access-jti'
        revoke_refresh_jti = 'legacy-slash-revoke-refresh-jti'
        revoke_access = legacy_issuer.issue_access_token(
            client_id=client_id,
            scopes=['read:user'],
            jti=revoke_access_jti,
            expires_in=3600,
            upstream_claims=identity,
        )
        revoke_refresh = legacy_issuer.issue_refresh_token(
            client_id=client_id,
            scopes=['read:user'],
            jti=revoke_refresh_jti,
            expires_in=7200,
            upstream_claims=identity,
        )
        await provider._upstream_token_store.put(
            key=revoke_ut_id,
            value=UpstreamTokenSet(
                upstream_token_id=revoke_ut_id,
                access_token='upstream-legacy-revoke',
                refresh_token=None,
                refresh_token_expires_at=None,
                expires_at=now + 3600,
                token_type='Bearer',
                scope='read:user',
                client_id=client_id,
                created_at=now,
                raw_token_data={'access_token': 'upstream-legacy-revoke', 'scope': 'read:user'},
                upstream_claims=identity,
            ),
            ttl=7200,
        )
        await provider._jti_mapping_store.put(
            key=revoke_access_jti,
            value=JTIMapping(jti=revoke_access_jti, upstream_token_id=revoke_ut_id, created_at=now),
            ttl=3600,
        )
        await provider._jti_mapping_store.put(
            key=revoke_refresh_jti,
            value=JTIMapping(jti=revoke_refresh_jti, upstream_token_id=revoke_ut_id, created_at=now),
            ttl=7200,
        )
        await provider._refresh_token_store.put(
            key=_hash_token(revoke_refresh),
            value=RefreshTokenMetadata(
                client_id=client_id,
                scopes=['read:user'],
                expires_at=int(now) + 7200,
                created_at=now,
            ),
            ttl=7200,
        )
        revoke_rt_obj = await provider.load_refresh_token(stored_client, revoke_refresh)
        self.assertIsNotNone(revoke_rt_obj)
        await provider.revoke_token(revoke_rt_obj)
        self.assertIsNone(await provider.load_access_token(revoke_access))
        self.assertIsNone(await provider.load_refresh_token(stored_client, revoke_refresh))

        # Negative security boundaries on legacy JWT verification fallback.
        for bad_iss in ('https://evil.example.com', f'{base_url}//', f'{base_url}/extra'):
            bad_issuer = JWTIssuer(
                issuer=bad_iss,
                audience=f'{base_url}/mcp',
                signing_key=provider._jwt_signing_key,
            )
            bad_token = bad_issuer.issue_access_token(
                client_id=client_id, scopes=['read:user'], jti='bad-iss-jti', expires_in=3600,
                upstream_claims=identity,
            )
            with self.assertRaises(Exception):
                provider.jwt_issuer.verify_token(bad_token)
            self.assertIsNone(await provider.load_access_token(bad_token))

        expired_legacy = legacy_issuer.issue_access_token(
            client_id=client_id, scopes=['read:user'], jti='expired-legacy-jti', expires_in=-10,
            upstream_claims=identity,
        )
        with self.assertRaises(Exception):
            provider.jwt_issuer.verify_token(expired_legacy)

        wrong_aud_legacy = JWTIssuer(
            issuer=f'{base_url}/',
            audience=f'{base_url}/other',
            signing_key=provider._jwt_signing_key,
        ).issue_access_token(
            client_id=client_id, scopes=['read:user'], jti='wrong-aud-jti', expires_in=3600,
            upstream_claims=identity,
        )
        with self.assertRaises(Exception):
            provider.jwt_issuer.verify_token(wrong_aud_legacy)

        tampered_legacy = legacy_access[:-1] + ('A' if legacy_access[-1] != 'A' else 'B')
        with self.assertRaises(Exception):
            provider.jwt_issuer.verify_token(tampered_legacy)

        with self.assertRaises(Exception):
            provider.jwt_issuer.verify_token(legacy_refresh, expected_token_use='access')
        with self.assertRaises(Exception):
            provider.jwt_issuer.verify_token(legacy_access, expected_token_use='refresh')

        # lark-doc-pro root-resource rewrite must still normalize `base_url` -> `base_url/mcp`.
        if service == 'lark-doc-pro':
            captured = {}

            async def fake_super_authorize(self_obj, client_arg, params_arg):
                captured['resource'] = params_arg.resource
                return f'{base_url}/consent?txn_id=fake'

            params = AuthorizationParams(
                state='s-lark',
                scopes=['read:user'],
                code_challenge='c-lark',
                redirect_uri=redirect_uri,
                redirect_uri_provided_explicitly=True,
                resource=base_url,
            )
            with patch.object(GitHubProvider, 'authorize', fake_super_authorize):
                await provider.authorize(stored_client, params)
            self.assertEqual(captured.get('resource'), f'{base_url}/mcp')


if __name__ == '__main__':
    unittest.main()
