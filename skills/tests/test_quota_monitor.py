"""Offline regression tests for the project-scoped Codex resume worker."""
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch
from uuid import uuid4


SCRIPT = Path(__file__).resolve().parents[1] / "codex-quota-monitor/scripts/quota_monitor.py"
spec = importlib.util.spec_from_file_location("quota_monitor", SCRIPT)
monitor = importlib.util.module_from_spec(spec)
spec.loader.exec_module(monitor)


class ResumeTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name).resolve()
        settings = patch.multiple(monitor, ROOT=root, SESSIONS=root, STATE=root, CODEX_HOME=root, CODEX="codex")
        settings.start()
        self.addCleanup(settings.stop)
        self.thread, self.turn = str(uuid4()), str(uuid4())
        self.path = root / "2026/01/01" / f"rollout-{self.thread}.jsonl"
        self.path.parent.mkdir(parents=True)
        self.now = int(time.time())
        self.ledger = {"since": self.now - 100, "attempts": {}}
        self.append("session_meta", id=self.thread, cwd=str(root))
        self.append("task_complete", turn_id=self.turn, completed_at=self.now - 50,
                    last_agent_message=monitor.marker({"turn_id": self.turn}, self.now))
        monitor.save("status.json", dict(action="RUN", checked=self.now, interval=300))

    def append(self, kind, **data):
        with self.path.open("a") as f:
            f.write(json.dumps(dict(type="event_msg", payload=dict(type=kind, **data))) + "\n")

    def dispatch(self):
        with patch.object(monitor.shutil, "which", return_value="/usr/bin/tmux"), \
             patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run:
            monitor.resume(self.path, self.ledger, self.now - 1)
            run.assert_not_called()
            monitor.resume(self.path, self.ledger, self.now)
            monitor.resume(self.path, self.ledger, self.now)
            run.assert_called_once()
            self.assertIn(self.thread, run.call_args.args[0])
        self.record = self.ledger["attempts"][self.turn]
        self.assertEqual(self.record["state"], "dispatched")

    def run_worker(self, thread, code):
        events = [dict(type="thread.started", thread_id=thread), dict(type="turn.started"),
                  dict(type="turn.completed")]
        with patch.object(subprocess, "Popen") as popen:
            proc = popen.return_value.__enter__.return_value
            proc.stdout = map(json.dumps, events)
            proc.wait.return_value = code
            monitor.run_resume(self.thread, self.turn)
            monitor.run_resume(self.thread, self.turn)
            self.assertEqual(popen.call_count, 1)
            self.assertIs(popen.call_args.kwargs["stdin"], subprocess.DEVNULL)
            self.assertNotIn("CODEX_THREAD_ID", popen.call_args.kwargs["env"])
        return monitor.with_receipt(self.turn, self.record)

    def test_success_requires_matching_thread_and_clean_exit(self):
        self.dispatch()
        receipt = self.run_worker(self.thread, 0)
        self.assertEqual(receipt["state"], "completed")
        self.assertEqual(receipt["code"], 0)

    def test_wrong_thread_is_not_success(self):
        self.dispatch()
        self.assertEqual(self.run_worker(str(uuid4()), 0)["state"], "unconfirmed")

    def test_nonzero_exit_is_not_success(self):
        self.dispatch()
        self.assertEqual(self.run_worker(self.thread, 1)["state"], "failed")

    def test_message_after_dispatch_cancels_launch(self):
        self.dispatch()
        self.append("user_message", message="cancel")
        with patch.object(subprocess, "Popen") as popen:
            monitor.run_resume(self.thread, self.turn)
            self.assertEqual(popen.call_count, 0)
        self.assertEqual(monitor.with_receipt(self.turn, self.record)["state"], "superseded")

    def test_stale_reading_blocks_launch(self):
        self.dispatch()
        monitor.save("status.json", dict(action="RUN", checked=self.now - 800, interval=300))
        with patch.object(subprocess, "Popen") as popen:
            monitor.run_resume(self.thread, self.turn)
            self.assertEqual(popen.call_count, 0)

    def test_background_status_without_thread(self):
        window = dict(usedPercent=81, resetsAt=self.now + 300)
        state = monitor.sample(window, {}, self.now)
        monitor.save("status.json", state)
        with redirect_stdout(io.StringIO()) as output:
            monitor.status(None)
        self.assertEqual(json.loads(output.getvalue())["action"], "PAUSE")
        window.update(usedPercent=0, resetsAt=None)
        self.assertEqual(monitor.sample(window, state, self.now + 10)["action"], "PAUSE")
        self.assertEqual(monitor.sample(window, state, self.now + 301)["action"], "RUN")

    def test_detached_fallback_when_tmux_missing(self):
        with patch.multiple(monitor, TMUX_AVAILABLE=False), \
             patch.object(monitor.shutil, "which", return_value=None), \
             patch.object(subprocess, "Popen") as popen:
            popen.return_value.pid = 5151
            monitor.resume(self.path, self.ledger, self.now)
            self.assertEqual(popen.call_count, 1)
            self.assertTrue(popen.call_args.kwargs["start_new_session"])
            self.assertIs(popen.call_args.kwargs["stdin"], subprocess.DEVNULL)
        record = self.ledger["attempts"][self.turn]
        self.assertEqual(record["runner"], "detached")
        self.assertEqual(record["pid"], 5151)
        self.assertEqual(record["state"], "dispatched")

    def test_ensure_tmux_prompts_and_respects_answer(self):
        with patch.object(monitor.shutil, "which", side_effect=[None, "/usr/bin/tmux"]), \
             patch.object(monitor.sys.stdin, "isatty", return_value=True), \
             patch("builtins.input", return_value="y"), \
             patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run:
            self.assertTrue(monitor.ensure_tmux())
            run.assert_called_once_with(["bash", "-c", monitor.TMUX_SETUP_CMD], check=False)

        with patch.object(monitor.shutil, "which", return_value=None), \
             patch.object(monitor.sys.stdin, "isatty", return_value=True), \
             patch("builtins.input", return_value="n"), \
             patch.object(subprocess, "run") as run:
            self.assertFalse(monitor.ensure_tmux())
            run.assert_not_called()

        self.assertFalse(monitor.ensure_tmux(no_tmux=True))
