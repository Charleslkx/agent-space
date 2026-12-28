from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parent.parent
REQUIRED_KEYS = {
    "SUPERPOWERS_MCP_BASE_URL",
    "SUPERPOWERS_MCP_GITHUB_CLIENT_ID",
    "SUPERPOWERS_MCP_GITHUB_CLIENT_SECRET",
    "SUPERPOWERS_MCP_GITHUB_USERS",
    "SUPERPOWERS_MCP_JWT_SIGNING_KEY",
    "SUPERPOWERS_MCP_STORAGE_KEY",
    "SUPERPOWERS_MCP_REDIS_PASSWORD",
}
OPTIONAL_KEYS = {
    "SUPERPOWERS_MCP_STATIC_TOKENS",
    "SUPERPOWERS_MCP_UPSTREAM_REPO",
    "SUPERPOWERS_MCP_UPSTREAM_REF",
    "SUPERPOWERS_MCP_GITHUB_TOKEN",
    "SUPERPOWERS_MCP_REFRESH_INTERVAL_SECONDS",
    "SUPERPOWERS_MCP_MIN_REFRESH_INTERVAL_SECONDS",
    "SUPERPOWERS_MCP_BOOT_SYNC",
}


class ConfigExampleTests(unittest.TestCase):
    def test_env_example_declares_required_and_optional_keys_with_placeholders(self):
        text = (ROOT / ".env.example").read_text(encoding="utf-8")
        active = {
            line.split("=", 1)[0]
            for line in text.splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        }
        self.assertEqual(active, REQUIRED_KEYS)
        for key in OPTIONAL_KEYS:
            self.assertIn(f"# {key}=", text)
        self.assertIn("SUPERPOWERS_MCP_BASE_URL=https://superpowers.example.com", text)
        self.assertIn("# SUPERPOWERS_MCP_REFRESH_INTERVAL_SECONDS=86400", text)

    def test_redis_env_example_declares_matching_password_key(self):
        text = (ROOT / ".redis.env.example").read_text(encoding="utf-8").strip()
        self.assertTrue(text.startswith("SUPERPOWERS_MCP_REDIS_PASSWORD=REPLACE_"))
