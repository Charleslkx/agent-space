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

    def push(self, workers, fail=None, documents=None):
        def run(args, operation):
            doc = args[args.index("--doc") + 1]
            self.calls.append(doc)
            if doc == fail:
                raise RuntimeError("write failed")
            return {"ok": True}

        with patch.multiple(server, _check_lark_cli=lambda: None,
                            _hidden_run=lambda: nullcontext(Path(".")),
                            _payload=lambda path, content: content, _run_cli=run):
            return server.batch_push(self.docs if documents is None else documents, concurrency=workers)

    def test_duplicate_document_identity(self):
        doc_id = "DemoDoc"
        lark_url = f"https://tenant.larksuite.com/docx/{doc_id}"
        feishu_url = f"https://tenant.feishu.cn/docx/{doc_id}"
        duplicate_pairs = (
            (doc_id, lark_url),
            (doc_id, feishu_url + "/?from=share#heading"),
            (lark_url, lark_url + "?from=share#heading"),
            (doc_id, lark_url + "?next=/wiki/"),
            (doc_id, f"https://www.doubao.com/docx/{doc_id}"),
            (doc_id, f"https://example.com/workspace/docx/{doc_id}/extra"),
            (doc_id, doc_id),
        )
        for first, second in duplicate_pairs:
            for pair in ((first, second), (second, first)):
                for workers in (1, 2):
                    for mode in ("append", "overwrite"):
                        with self.subTest(pair=pair, workers=workers, mode=mode):
                            self.calls.clear()
                            documents = [{"doc": item, "content": "text", "mode": mode} for item in pair]
                            with self.assertRaises(server.LarkCLIError) as caught:
                                self.push(workers, documents=documents)
                            self.assertEqual(caught.exception.details["failed_index"], 1)
                            self.assertEqual(caught.exception.details["completed"], 0)
                            self.assertEqual(self.calls, [])

    def test_distinct_document_identities_keep_original_input(self):
        identifiers = [
            "DemoDoc",
            "https://tenant.larksuite.com/docx/demodoc?from=share",
            "https://tenant.feishu.cn/docx/OtherDoc",
            "https://tenant.feishu.cn/wiki/DemoDoc",
            "https://example.com/page/DemoDoc",
            "https://example.com/redirect?next=/docx/DemoDoc",
            "https://example.com/wiki/ExampleWiki/docx/DemoDoc",
            "https://tenant.feishu.cn/docx/DemoDoc;extra",
            "https://tenant.feishu.cn/docx/DemoDoc;",
            "https://tenant.feishu.cn/docx/Demo\tDoc",
            "https://[invalid",
        ]
        documents = [{"doc": item, "content": "text"} for item in identifiers]
        self.assertEqual([item["doc"] for item in self.push(2, documents=documents)], identifiers)
        self.assertCountEqual(self.calls, identifiers)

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
