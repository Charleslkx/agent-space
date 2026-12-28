import os
import sys
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
with patch.dict(os.environ, LARK_MCP_AUTH_MODE="none", LARK_MCP_BASE_URL="https://example.com"):
    import mcp_server as server


class BatchPushTests(unittest.TestCase):
    def setUp(self):
        self.docs = [{"doc": doc, "content": "text"} for doc in "abc"]
        self.calls = []

    def push(self, workers, fail=None):
        def run(args, operation):
            doc = args[args.index("--doc") + 1]
            self.calls.append(doc)
            if doc == fail:
                raise RuntimeError("write failed")
            return {"ok": True}

        with patch.multiple(server, _check_lark_cli=lambda: None,
                            _hidden_run=lambda: nullcontext(Path(".")),
                            _payload=lambda path, content: content, _run_cli=run):
            return server.batch_push(self.docs, concurrency=workers)

    def test_failure(self):
        for workers, index in [(1, 0), (1, 1), (2, 1)]:
            with self.subTest(workers=workers, index=index):
                self.calls.clear()
                with self.assertRaises(server.LarkCLIError) as caught:
                    self.push(workers, "abc"[index])
                details = caught.exception.details
                self.assertEqual(details["failed_index"], index)
                self.assertEqual(details["completed"], index)
                self.assertEqual(details["concurrency"], workers)
                self.assertIs(details["other_requests_may_have_completed"], workers > 1)
                if workers == 1:
                    self.assertEqual(self.calls, list("abc"[:index + 1]))

    def test_success(self):
        for workers in (1, 2):
            with self.subTest(workers=workers):
                self.calls.clear()
                self.assertEqual([item["doc"] for item in self.push(workers)], list("abc"))
                self.assertCountEqual(self.calls, list("abc"))
