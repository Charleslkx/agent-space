from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

FERNET_KEY = "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY="
ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "server.py"


def load_server():
    environment = {
        "LARK_CLI_MCP_BASE_URL": "https://lark.example.com",
        "LARK_CLI_MCP_GITHUB_CLIENT_ID": "client",
        "LARK_CLI_MCP_GITHUB_CLIENT_SECRET": "secret",
        "LARK_CLI_MCP_GITHUB_USERS": "Your-GitHub-Login, AnotherUser",
        "LARK_CLI_MCP_JWT_SIGNING_KEY": "a" * 64,
        "LARK_CLI_MCP_STORAGE_KEY": FERNET_KEY,
        "LARK_CLI_MCP_REDIS_PASSWORD": "redis-password",
        "LARK_CLI_MCP_UPDATE_CHECK": "0",
    }
    spec = importlib.util.spec_from_file_location("lark_cli_mcp_server", MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    with patch.dict(os.environ, environment, clear=True):
        spec.loader.exec_module(module)
    return module


SERVER = load_server()


def write_fake_cli(directory: str, body: str) -> Path:
    fake = Path(directory) / "lark-cli"
    fake.write_text(f"#!/bin/sh\n{body}\n")
    fake.chmod(0o755)
    return fake


class ServerTest(unittest.TestCase):
    def setUp(self):
        SERVER._INSTALLED_VERSION = SERVER._UNPROBED

    def test_output_limits(self):
        with (
            patch.object(SERVER, "MAX_OUTPUT_BYTES", 5),
            patch.object(SERVER, "_cli_path", return_value="mock"),
            patch.object(SERVER, "_child_env", return_value={}),
            patch.object(subprocess, "run") as run,
        ):
            for stdout, stderr, expected, truncated in [
                (None, None, ("", ""), False),
                ("中".encode(), b"x\xe4", ("中", "x�"), False),
                ("中ab", b"12345", ("中ab", "12345"), False),
                ("中文", b"123456", ("中", "12345"), True),
                ("123456", "ok", ("12345", "ok"), True),
            ]:
                with self.subTest(stdout=stdout):
                    run.side_effect = subprocess.TimeoutExpired("mock", 1, output=stdout, stderr=stderr)
                    result = SERVER._execute(["calendar", "+agenda"])
                    json.dumps(result)
                    self.assertTrue(result["timed_out"])
                    self.assertIsNone(result["exit_code"])
                    self.assertEqual((result["stdout"], result["stderr"]), expected)
                    self.assertEqual(result.get("truncated", False), truncated)
                    self.assertIn("narrow the request", result["hint"])

            run.side_effect = None
            run.return_value = subprocess.CompletedProcess("mock", 0, "中文", "12345")
            result = SERVER._execute(["calendar", "+agenda"])
            self.assertFalse(result["timed_out"])
            self.assertEqual(result["exit_code"], 0)
            self.assertEqual((result["stdout"], result["stderr"]), ("中", "12345"))
            self.assertEqual(result["original_bytes"], 6)
            self.assertTrue(result["truncated"])

            with patch.object(SERVER, "MAX_OUTPUT_BYTES", 4):
                for stdout, stderr, lengths in (
                    ("123456", "123456789", {"stdout": 6, "stderr": 9}),
                    ("中文", "ok", {"stdout": 6}),
                    ("ok", b"x\xe4x", {"stderr": 5}),
                    ("ok", "ok", {}),
                ):
                    for timed_out in (False, True):
                        with self.subTest(stdout=stdout, stderr=stderr, timed_out=timed_out):
                            run.side_effect = (
                                subprocess.TimeoutExpired("mock", 1, output=stdout, stderr=stderr)
                                if timed_out else None
                            )
                            run.return_value = subprocess.CompletedProcess("mock", 0, stdout, stderr)
                            result = SERVER._execute(["calendar", "+agenda"])
                            json.dumps(result)
                            self.assertEqual(result["timed_out"], timed_out)
                            self.assertEqual(result["exit_code"], None if timed_out else 0)
                            self.assertEqual(result.get("truncated", False), bool(lengths))
                            if lengths:
                                self.assertEqual(result["original_bytes_by_stream"], lengths)
                                self.assertEqual(result["original_bytes"], list(lengths.values())[-1])
                            else:
                                self.assertNotIn("original_bytes_by_stream", result)
                                self.assertNotIn("original_bytes", result)
                            for stream in ("stdout", "stderr"):
                                self.assertLessEqual(len(result[stream].encode()), 4)
                            if stdout == "中文":
                                self.assertEqual(result["stdout"], "中")
                            if isinstance(stderr, bytes):
                                self.assertEqual(result["stderr"], "x�")
                            if timed_out:
                                self.assertIn("narrow the request", result["hint"])

    def test_tools_are_registered(self):
        import asyncio
        tools = asyncio.run(SERVER.mcp.list_tools(run_middleware=False))
        self.assertEqual(
            {tool.name for tool in tools},
            {"lark_cli", "lark_cli_skill", "begin_lark_auth", "complete_lark_auth"},
        )

    def test_auth_tools_relay_url_qr_and_device_code(self):
        script = "\n".join((
            'echo "$@" >> "$HOME/calls"',
            'case "$2" in',
            '  login) case "$3" in',
            '    --device-code=*) printf "authorized" ;;',
            '    *) printf \'{"data":{"verification_url":"https://example.com/v","device_code":"dc-1"}}\' ;;',
            '  esac ;;',
            '  qrcode) printf PNG > "$5" ;;',
            'esac',
        ))
        with tempfile.TemporaryDirectory() as directory:
            fake = write_fake_cli(directory, script)
            with patch.dict(os.environ, {
                SERVER.CLI_ENV: str(fake), SERVER.UPDATE_CHECK_ENV: "0", SERVER.STATE_DIR_ENV: directory,
            }, clear=False):
                started = SERVER.begin_lark_auth()
                completed = SERVER.complete_lark_auth(" dc-1 ")
                SERVER.begin_lark_auth(["calendar", "im"])
            calls = (Path(directory) / "calls").read_text().splitlines()
        self.assertEqual(started["verification_url"], "https://example.com/v")
        self.assertEqual(started["device_code"], "dc-1")
        self.assertEqual(started["qr_code_png_base64"], "UE5H")
        self.assertEqual(completed["stdout"], "authorized")
        self.assertEqual(calls[0], "auth login --domain all --no-wait --json")
        self.assertEqual(calls[2], "auth login --device-code=dc-1")
        self.assertEqual(calls[3], "auth login --domain calendar,im --no-wait --json")

    def test_auth_tools_reject_bad_input_and_surface_cli_failures(self):
        for domains in (["--scope=x"], ["all,im"], [""]):
            with self.subTest(domains=domains), self.assertRaises(ValueError):
                SERVER.begin_lark_auth(domains)
        with self.assertRaises(ValueError):
            SERVER.complete_lark_auth("  ")
        with tempfile.TemporaryDirectory() as directory:
            fake = write_fake_cli(directory, "printf 'app not configured' >&2\nexit 2")
            with patch.dict(os.environ, {
                SERVER.CLI_ENV: str(fake), SERVER.UPDATE_CHECK_ENV: "0", SERVER.STATE_DIR_ENV: directory,
            }, clear=False):
                result = SERVER.begin_lark_auth()
        self.assertEqual(result["exit_code"], 2)
        self.assertEqual(result["stderr"], "app not configured")

    def test_grok_callback_is_allowlisted(self):
        self.assertIn(SERVER.GROK_REDIRECT_URI, SERVER.ALLOWED_CLIENT_REDIRECT_URIS)

    def test_github_allowlist_is_case_insensitive(self):
        token = type("Token", (), {"claims": {"login": "Your-GitHub-Login"}})()
        context = type("Context", (), {"token": token})()
        with patch.dict(os.environ, {SERVER.GITHUB_USERS_ENV: "Your-GitHub-Login, AnotherUser"}):
            self.assertTrue(SERVER._authorized_github_user(context))
            token.claims["login"] = "outside"
            self.assertFalse(SERVER._authorized_github_user(context))

    def test_base_url_requires_lark_https_origin(self):
        for value in (
            "http://lark.example.com", "https://mcp.example.com", "https://lark.example.com/path",
            "https://lark.example.com:443", "https://user@lark.example.com", "https://lark.example.com?x=1",
        ):
            with self.subTest(value=value), patch.dict(os.environ, {SERVER.BASE_URL_ENV: value}):
                with self.assertRaises(RuntimeError):
                    SERVER._base_url()

    def test_business_commands_pass(self):
        for args in (
            ["calendar", "+agenda", "--as", "user"],
            ["api", "GET", "/open-apis/contact/v3/users"],
            ["schema", "calendar.calendar.event.list"],
            ["apps", "+list", "--as", "user"],
            ["event", "list"],
            ["event", "consume", "im.message.receive_v1", "--timeout", "30s"],
            ["--version"],
        ):
            with self.subTest(args=args):
                SERVER._validate_args(args, None)

    def test_server_management_commands_are_blocked(self):
        for args in (["auth", "status"], ["config", "show"], ["profile", "list"], ["update"], ["doctor"]):
            with self.subTest(args=args), self.assertRaises(ValueError):
                SERVER._validate_args(args, None)

    def test_local_file_and_profile_flags_are_blocked(self):
        for args in (
            ["drive", "+upload", "--file", "x.pdf"],
            ["docs", "+fetch", "--output=doc.md"],
            ["whiteboard", "+query", "--output-dir", "x"],
            ["calendar", "+agenda", "--profile", "other"],
            ["api", "POST", "/x", "--data", "@payload.json"],
        ):
            with self.subTest(args=args), self.assertRaises(ValueError):
                SERVER._validate_args(args, None)
        SERVER._validate_args(["api", "POST", "/x", "--data", "@-"], "{}")

    def test_local_apps_commands_are_blocked(self):
        for subcommand in SERVER.BLOCKED_APPS_COMMANDS:
            with self.subTest(subcommand=subcommand), self.assertRaises(ValueError):
                SERVER._validate_args(["apps", subcommand], None)

    def test_event_consumer_must_be_bounded(self):
        with self.assertRaisesRegex(ValueError, "requires --timeout"):
            SERVER._validate_args(["event", "consume", "im.message.receive_v1"], None)
        with self.assertRaisesRegex(ValueError, "no greater than 150s"):
            SERVER._validate_args(["event", "consume", "im.message.receive_v1", "--timeout", "3m"], None)
        with self.assertRaises(ValueError):
            SERVER._validate_args(["event", "stop"], None)

    def test_tool_preserves_cli_output_and_stdin(self):
        with tempfile.TemporaryDirectory() as directory:
            fake = write_fake_cli(directory, 'printf "out:%s\\n" "$1"\nprintf "in:" >&2\ncat >&2\nexit 10')
            with patch.dict(os.environ, {
                SERVER.CLI_ENV: str(fake), SERVER.UPDATE_CHECK_ENV: "0", SERVER.STATE_DIR_ENV: directory,
            }, clear=False):
                result = SERVER.lark_cli(["calendar"], "payload")
        self.assertEqual(result["exit_code"], 10)
        self.assertEqual(result["stdout"], "out:calendar\n")
        self.assertEqual(result["stderr"], "in:payload")
        self.assertNotIn("update_available", result)

    def test_timeout_is_returned_as_data(self):
        with tempfile.TemporaryDirectory() as directory:
            fake = write_fake_cli(directory, "printf before\nsleep 2")
            with patch.object(SERVER, "TIMEOUT_SECONDS", 0.01), patch.dict(os.environ, {
                SERVER.CLI_ENV: str(fake), SERVER.UPDATE_CHECK_ENV: "0", SERVER.STATE_DIR_ENV: directory,
            }, clear=False):
                result = SERVER.lark_cli(["calendar", "+agenda"])
        self.assertTrue(result["timed_out"])
        self.assertIsNone(result["exit_code"])

    def test_oversized_output_is_truncated(self):
        with tempfile.TemporaryDirectory() as directory:
            fake = write_fake_cli(directory, "printf 1234567890")
            with patch.object(SERVER, "MAX_OUTPUT_BYTES", 5), patch.dict(os.environ, {
                SERVER.CLI_ENV: str(fake), SERVER.UPDATE_CHECK_ENV: "0", SERVER.STATE_DIR_ENV: directory,
            }, clear=False):
                result = SERVER.lark_cli(["calendar", "+agenda"])
        self.assertTrue(result["truncated"])
        self.assertEqual(result["stdout"], "12345")

    def test_child_environment_does_not_expose_server_secrets(self):
        with patch.dict(os.environ, {"LARK_CLI_MCP_GITHUB_CLIENT_SECRET": "do-not-pass"}, clear=False):
            child = SERVER._child_env("/tmp/work")
        self.assertNotIn("LARK_CLI_MCP_GITHUB_CLIENT_SECRET", child)
        self.assertEqual(child["LARKSUITE_CLI_NO_UPDATE_NOTIFIER"], "1")

    def test_skill_list_and_read_use_embedded_cli(self):
        with tempfile.TemporaryDirectory() as directory:
            fake = write_fake_cli(directory, 'printf \'{"ok":true,"path":"%s"}\' "$3"')
            with patch.dict(os.environ, {
                SERVER.CLI_ENV: str(fake), SERVER.UPDATE_CHECK_ENV: "0", SERVER.STATE_DIR_ENV: directory,
            }, clear=False):
                listed = SERVER.lark_cli_skill("list")
                read = SERVER.lark_cli_skill("read", "lark-doc/references/fetch.md")
        self.assertTrue(listed["result"]["ok"])
        self.assertEqual(read["result"]["path"], "lark-doc/references/fetch.md")

    def test_skill_path_traversal_is_rejected(self):
        for path in ("../secret", "/etc/passwd", "lark-doc/../secret", "lark-doc//file"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                SERVER._validate_skill_path(path, required=True)
        with self.assertRaises(ValueError):
            SERVER.lark_cli_skill("read")
        with self.assertRaises(ValueError):
            SERVER.lark_cli_skill("dump", "lark-doc")

    def test_skill_path_cannot_smuggle_a_flag_into_argv(self):
        # lark_cli_skill builds argv directly and never routes through
        # _validate_args, so a path that looks like a flag would reintroduce
        # exactly the options _validate_args exists to block.
        for path in ("--profile=other", "-o", "--output=/tmp/x", "-", "@/etc/passwd"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                SERVER._validate_skill_path(path, required=True)
        # a dash inside a segment is a legitimate skill path and stays allowed
        self.assertEqual(SERVER._validate_skill_path("lark-doc/references/a-b.md"),
                         "lark-doc/references/a-b.md")

    def test_at_file_is_blocked_in_the_equals_form_too(self):
        # lark-cli expands @file from the parsed flag value, so both spellings
        # reach the same code path inside the CLI.
        for args in (
            ["api", "POST", "/x", "--data=@payload.json"],
            ["docs", "+update", "--content=@/etc/passwd"],
        ):
            with self.subTest(args=args), self.assertRaises(ValueError):
                SERVER._validate_args(args, None)
        SERVER._validate_args(["api", "POST", "/x", "--data=@-"], "{}")

    def test_event_timeout_ceiling_cannot_be_dodged(self):
        for args in (
            # a flag value standing in for the subcommand used to skip the check
            ["event", "--timeout", "99h", "consume", "im.message.receive_v1"],
            # Cobra keeps the last --timeout; reading only the first missed this
            ["event", "consume", "im.message.receive_v1", "--timeout", "1s", "--timeout", "99h"],
            ["event", "consume", "im.message.receive_v1", "--timeout=99h"],
        ):
            with self.subTest(args=args), self.assertRaises(ValueError):
                SERVER._validate_args(args, None)
        SERVER._validate_args(["event", "consume", "im.message.receive_v1", "--timeout", "150s"], None)

    def test_command_and_subcommand_must_lead_the_args(self):
        for args in (["--as", "user", "calendar", "+agenda"], ["-q", ".x", "docs", "+fetch"]):
            with self.subTest(args=args), self.assertRaises(ValueError):
                SERVER._validate_args(args, None)

    def test_concurrent_calls_are_capped_and_slots_are_returned(self):
        import threading as _threading
        with tempfile.TemporaryDirectory() as directory:
            fake = write_fake_cli(directory, "echo ok")
            environment = {
                SERVER.CLI_ENV: str(fake), SERVER.UPDATE_CHECK_ENV: "0", SERVER.STATE_DIR_ENV: directory,
            }
            with patch.object(SERVER, "_CALL_SLOTS", _threading.BoundedSemaphore(1)), \
                 patch.object(SERVER, "ACQUIRE_TIMEOUT_SECONDS", 0.05), \
                 patch.dict(os.environ, environment, clear=False):
                SERVER._CALL_SLOTS.acquire()
                with self.assertRaisesRegex(RuntimeError, "at capacity"):
                    SERVER.lark_cli(["calendar", "+agenda"])
                SERVER._CALL_SLOTS.release()
                # the slot is released even though the call raised
                self.assertEqual(SERVER.lark_cli(["calendar"])["stdout"], "ok\n")
                self.assertEqual(SERVER.lark_cli(["calendar"])["stdout"], "ok\n")

    def test_version_is_probed_once_even_when_the_cli_reports_nothing(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "invocations"
            log.write_text("")
            fake = write_fake_cli(directory, f'echo "$*" >> {log}\n[ "$1" = "--version" ] && exit 0\necho ok')
            with patch.dict(os.environ, {
                SERVER.CLI_ENV: str(fake), SERVER.UPDATE_CHECK_ENV: "1", SERVER.STATE_DIR_ENV: directory,
            }, clear=False), patch.dict(
                SERVER._LATEST_STATE, {"version": "9.9.9", "checked_at": time.time(), "checking": False}
            ):
                for _ in range(4):
                    SERVER.lark_cli(["calendar"])
            probes = [line for line in log.read_text().splitlines() if line.strip() == "--version"]
        self.assertEqual(len(probes), 1)

    def test_disabled_update_check_also_skips_the_version_probe(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "invocations"
            log.write_text("")
            fake = write_fake_cli(directory, f'echo "$*" >> {log}\necho ok')
            with patch.dict(os.environ, {
                SERVER.CLI_ENV: str(fake), SERVER.UPDATE_CHECK_ENV: "0", SERVER.STATE_DIR_ENV: directory,
            }, clear=False):
                SERVER.lark_cli(["calendar"])
            invocations = [line for line in log.read_text().splitlines() if line]
        self.assertEqual(invocations, ["calendar"])

    def test_unspawnable_argv_becomes_a_clear_error(self):
        with tempfile.TemporaryDirectory() as directory:
            fake = write_fake_cli(directory, "echo ok")
            with patch.dict(os.environ, {
                SERVER.CLI_ENV: str(fake), SERVER.UPDATE_CHECK_ENV: "0", SERVER.STATE_DIR_ENV: directory,
            }, clear=False), patch.object(
                SERVER.subprocess, "run", side_effect=OSError("argument list too long")
            ):
                with self.assertRaisesRegex(RuntimeError, "could not run lark-cli"):
                    SERVER.lark_cli(["calendar"])

    def test_update_info_only_when_newer(self):
        SERVER._INSTALLED_VERSION = "1.0.81"
        with patch.dict(SERVER._LATEST_STATE, {"version": "1.0.82", "checked_at": time.time(), "checking": False}):
            self.assertEqual(SERVER._update_available(), {
                "current_version": "1.0.81",
                "latest_version": "1.0.82",
                "upgrade_command": "sudo scripts/update-cli.sh 1.0.82",
            })
        with patch.dict(SERVER._LATEST_STATE, {"version": "1.0.81", "checked_at": time.time(), "checking": False}):
            self.assertIsNone(SERVER._update_available())

    def test_update_check_starts_once_and_never_blocks(self):
        class FakeThread:
            starts = 0
            def __init__(self, target, daemon):
                self.target = target
            def start(self):
                FakeThread.starts += 1

        with patch.dict(os.environ, {SERVER.UPDATE_CHECK_ENV: "1"}), \
             patch.object(SERVER.threading, "Thread", FakeThread), \
             patch.dict(SERVER._LATEST_STATE, {"version": None, "checked_at": 0.0, "checking": False}):
            SERVER._maybe_start_update_check()
            SERVER._maybe_start_update_check()
            self.assertEqual(FakeThread.starts, 1)

    def test_update_check_failure_is_swallowed(self):
        with patch.object(SERVER.urllib.request, "urlopen", side_effect=OSError("offline")), \
             patch.dict(SERVER._LATEST_STATE, {"version": None, "checked_at": 0.0, "checking": True}):
            SERVER._refresh_latest_version()
            self.assertIsNone(SERVER._LATEST_STATE["version"])
            self.assertFalse(SERVER._LATEST_STATE["checking"])

    def test_disabled_update_check_starts_no_thread(self):
        with patch.dict(os.environ, {SERVER.UPDATE_CHECK_ENV: "0"}), \
             patch.object(SERVER.threading, "Thread") as thread:
            SERVER._maybe_start_update_check()
            thread.assert_not_called()


if __name__ == "__main__":
    unittest.main()
