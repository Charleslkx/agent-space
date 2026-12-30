"""Offline regression tests for the cross-project AGY quota monitor and resume worker."""
from contextlib import redirect_stdout
from datetime import datetime, timezone
import importlib.util
import io
import json
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch
from uuid import uuid4


SCRIPT = Path(__file__).resolve().parents[1] / "agy-quota-monitor/scripts/quota_monitor.py"
spec = importlib.util.spec_from_file_location("agy_quota_monitor", SCRIPT)
monitor = importlib.util.module_from_spec(spec)
spec.loader.exec_module(monitor)


def iso_utc(epoch):
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat().replace("+00:00", "Z")


class AgyQuotaMonitorTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name).resolve()
        self.root = root
        self.brain = root / "brain"
        self.db = root / "conversation_summaries.db"
        self.state_dir = root / "state"
        self.state_dir.mkdir()
        settings = patch.multiple(
            monitor,
            ROOT=root,
            AGY_HOME=root,
            BRAIN=self.brain,
            SUMMARIES_DB=self.db,
            STATE=self.state_dir,
            AGY="agy",
            INTERVAL=300,
            THRESHOLD=20,
        )
        settings.start()
        self.addCleanup(settings.stop)

        self.now = int(time.time())
        self.cid = str(uuid4())
        self.user_step = 4
        self.ledger = {"since": self.now - 100, "attempts": {}}
        self._init_db()
        self._insert_summary(self.cid, status="CASCADE_RUN_STATUS_IDLE", not_fully_idle=0)
        self.transcript = monitor.transcript_path(self.cid)
        self.transcript.parent.mkdir(parents=True)
        self._append_event(0, "USER_INPUT", "USER_EXPLICIT", "DONE", content="start")
        self._append_event(self.user_step, "USER_INPUT", "USER_EXPLICIT", "DONE", content="continue")
        self._append_event(
            self.user_step + 1,
            "PLANNER_RESPONSE",
            "MODEL",
            "DONE",
            model="gemini-helium-medium",
            created_at=iso_utc(self.now - 50),
            content=f"checkpoint saved\n{monitor.marker(self.user_step, self.now)}",
        )
        self.state = self._make_state(gemini_action="RUN", thirdp_action="RUN")
        monitor.save("status.json", self.state)

    def _init_db(self):
        con = sqlite3.connect(self.db)
        con.execute(
            "CREATE TABLE conversation_summaries ("
            "conversation_id text PRIMARY KEY, workspace_uris text, status text, "
            "project_id text, non_top_level numeric, parent_conversation_id text, "
            "not_fully_idle numeric, killed numeric, last_user_input_step_index integer, "
            "step_count integer)"
        )
        con.commit()
        con.close()

    def _insert_summary(self, cid, status="CASCADE_RUN_STATUS_IDLE", not_fully_idle=0, non_top_level=0, killed=0):
        con = sqlite3.connect(self.db)
        con.execute(
            "INSERT OR REPLACE INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                cid,
                json.dumps([self.root.as_uri()]),
                status,
                "default-cli-project",
                non_top_level,
                "",
                not_fully_idle,
                killed,
                self.user_step,
                self.user_step + 2,
            ),
        )
        con.commit()
        con.close()

    def _append_event(self, step_index, kind, source, status, **extra):
        payload = {
            "step_index": step_index,
            "source": source,
            "type": kind,
            "status": status,
            "created_at": extra.pop("created_at", iso_utc(self.now - 50)),
        }
        payload.update(extra)
        with self.transcript.open("a") as handle:
            handle.write(json.dumps(payload) + "\n")

    def _make_state(self, gemini_action="RUN", thirdp_action="RUN", checked=None):
        checked = self.now if checked is None else checked
        return {
            "checked": checked,
            "time": monitor.stamp(checked),
            "interval": 300,
            "threshold": 20,
            "groups": {
                "gemini": {
                    "name": "Gemini Models",
                    "remaining_percent": 90.0 if gemini_action == "RUN" else 10.0,
                    "limiting_window": "5h",
                    "reset_epoch": self.now + 300,
                    "reset_local": monitor.stamp(self.now + 300),
                    "hold_until": 0 if gemini_action == "RUN" else self.now + 300,
                    "action": gemini_action,
                    "buckets": {},
                },
                "3p": {
                    "name": "Claude and GPT models",
                    "remaining_percent": 100.0 if thirdp_action == "RUN" else 5.0,
                    "limiting_window": "5h",
                    "reset_epoch": None if thirdp_action == "RUN" else self.now + 300,
                    "reset_local": None if thirdp_action == "RUN" else monitor.stamp(self.now + 300),
                    "hold_until": 0 if thirdp_action == "RUN" else self.now + 300,
                    "action": thirdp_action,
                    "buckets": {},
                },
            },
        }

    def _dispatch(self, state=None):
        state = self.state if state is None else state
        candidates = monitor.list_project_conversations(since=self.ledger["since"])
        self.assertEqual(len(candidates), 1)
        with patch.object(monitor.shutil, "which", return_value="/usr/bin/tmux"), \
             patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run:
            monitor.resume(candidates[0], state, self.ledger, self.now - 1)
            run.assert_not_called()
            monitor.resume(candidates[0], state, self.ledger, self.now)
            monitor.resume(candidates[0], state, self.ledger, self.now)
            run.assert_called_once()
            self.assertIn(self.cid, run.call_args.args[0])
        self.key = monitor.checkpoint_key(self.cid, self.user_step)
        self.record = self.ledger["attempts"][self.key]
        self.assertEqual(self.record["state"], "dispatched")
        self.assertEqual(self.record["group"], "gemini")

    def _run_worker(self, event_cid, event_status, code, result_cid=None):
        events = [
            {"type": "init", "conversation_id": event_cid},
            {"type": "result", "conversation_id": result_cid or event_cid, "status": event_status},
        ]
        with patch.object(subprocess, "Popen") as popen:
            proc = popen.return_value.__enter__.return_value
            proc.stdout = map(json.dumps, events)
            proc.wait.return_value = code
            monitor.run_resume(self.cid, self.user_step)
            monitor.run_resume(self.cid, self.user_step)
            self.assertEqual(popen.call_count, 1)
            self.assertIs(popen.call_args.kwargs["stdin"], subprocess.DEVNULL)
            self.assertNotIn("ANTIGRAVITY_CONVERSATION_ID", popen.call_args.kwargs["env"])
        return monitor.with_receipt(self.key, self.record)

    def test_model_to_group_mapping(self):
        self.assertEqual(monitor.model_to_group("gemini-helium-medium"), "gemini")
        self.assertEqual(monitor.model_to_group("gemini-neon-high"), "gemini")
        self.assertEqual(monitor.model_to_group("claude-sonnet-5.5"), "3p")
        self.assertEqual(monitor.model_to_group("claude-opus-5.5"), "3p")
        self.assertEqual(monitor.model_to_group("gpt-5"), "3p")
        self.assertEqual(monitor.model_to_group("gemini-helium-medium", override="3p"), "3p")
        self.assertEqual(monitor.model_to_group("claude-sonnet-5.5", override="gemini"), "gemini")

    def test_threshold_uses_exact_quota_before_display_rounding(self):
        bucket = {"window": "5h", "remaining_fraction": 0.1999,
                  "reset_time": iso_utc(self.now + 300)}
        groups = [{"name": "Gemini Models", "buckets": [bucket]}]
        state = monitor.sample_groups(groups, {}, self.now)
        self.assertEqual(state["groups"]["gemini"]["action"], "PAUSE")
        bucket["remaining_fraction"] = 0.2
        self.assertEqual(monitor.sample_groups(groups, {}, self.now)["groups"]["gemini"]["action"], "RUN")

    def test_incomplete_transcript_cannot_resume_previous_checkpoint(self):
        with self.transcript.open("a") as stream:
            stream.write('{"type":"USER_INPUT",')
        candidate = monitor.list_project_conversations()[0]
        with patch.object(monitor, "_spawn_worker") as spawn:
            monitor.resume(candidate, self.state, self.ledger, self.now)
            self.assertEqual(spawn.call_count, 0)

    def test_new_user_step_in_summary_supersedes_before_transcript_sync(self):
        self._dispatch()
        with sqlite3.connect(self.db) as con:
            con.execute("UPDATE conversation_summaries SET last_user_input_step_index = ?",
                        (self.user_step + 1,))
        con.close()
        with patch.object(subprocess, "Popen") as popen:
            monitor.run_resume(self.cid, self.user_step)
            self.assertEqual(popen.call_count, 0)
        self.assertEqual(monitor.with_receipt(self.key, self.record)["state"], "superseded")

    def test_sample_groups_tracks_hold_per_group_and_both_windows(self):
        raw = [
            {
                "name": "Gemini Models",
                "buckets": [
                    {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.75, "reset_time": iso_utc(self.now + 86400)},
                    {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.15, "reset_time": iso_utc(self.now + 300)},
                ],
            },
            {
                "name": "Claude and GPT models",
                "buckets": [
                    {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 1.0},
                    {"id": "3p-5h", "window": "5h", "remaining_fraction": 1.0},
                ],
            },
        ]
        state = monitor.sample_groups(raw, {}, self.now)
        self.assertEqual(state["groups"]["gemini"]["action"], "PAUSE")
        self.assertEqual(state["groups"]["gemini"]["limiting_window"], "5h")
        self.assertEqual(state["groups"]["3p"]["action"], "RUN")

        # Even if reading recovers temporarily before hold expires, keep PAUSE until hold_until.
        raw[0]["buckets"][1]["remaining_fraction"] = 0.99
        raw[0]["buckets"][1]["reset_time"] = iso_utc(self.now + 18000)
        self.assertEqual(monitor.sample_groups(raw, state, self.now + 10)["groups"]["gemini"]["action"], "PAUSE")
        self.assertEqual(monitor.sample_groups(raw, state, self.now + 301)["groups"]["gemini"]["action"], "RUN")

    def test_status_matches_last_model_and_emits_marker_when_active(self):
        self._append_event(
            self.user_step + 2,
            "USER_INPUT",
            "USER_EXPLICIT",
            "DONE",
            content="next step",
        )
        self._append_event(
            self.user_step + 3,
            "PLANNER_RESPONSE",
            "MODEL",
            "DONE",
            model="claude-sonnet-5.5",
            tool_calls=[{"name": "read_file"}],
        )
        self._insert_summary(self.cid, status="CASCADE_RUN_STATUS_RUNNING", not_fully_idle=1)
        monitor.save("status.json", self._make_state(gemini_action="RUN", thirdp_action="PAUSE"))
        with redirect_stdout(io.StringIO()) as output:
            monitor.status(self.cid)
        lines = output.getvalue().strip().splitlines()
        self.assertEqual(len(lines), 2)
        data = json.loads(lines[0])
        self.assertEqual(data["group"], "3p")
        self.assertEqual(data["model"], "claude-sonnet-5.5")
        self.assertEqual(data["action"], "PAUSE")
        self.assertEqual(lines[1], monitor.marker(self.user_step + 2, data["hold_until"]))

    def test_group_mismatch_blocks_dispatch(self):
        paused_gemini = self._make_state(gemini_action="PAUSE", thirdp_action="RUN")
        candidate = monitor.list_project_conversations(since=self.ledger["since"])[0]
        with patch.object(subprocess, "run") as run:
            monitor.resume(candidate, paused_gemini, self.ledger, self.now)
            run.assert_not_called()

    def test_success_requires_matching_conversation_and_clean_exit(self):
        self._dispatch()
        receipt = self._run_worker(self.cid, "SUCCESS", 0)
        self.assertEqual(receipt["state"], "completed")
        self.assertEqual(receipt["code"], 0)

    def test_wrong_conversation_is_unconfirmed(self):
        self._dispatch()
        self.assertEqual(self._run_worker(str(uuid4()), "SUCCESS", 0)["state"], "unconfirmed")

    def test_other_conversation_result_cannot_confirm_completion(self):
        self._dispatch()
        receipt = self._run_worker(self.cid, "SUCCESS", 0, result_cid=str(uuid4()))
        self.assertEqual(receipt["state"], "failed")

    def test_nonzero_exit_is_failed(self):
        self._dispatch()
        self.assertEqual(self._run_worker(self.cid, "SUCCESS", 1)["state"], "failed")

    def test_user_message_after_dispatch_supersedes(self):
        self._dispatch()
        self._append_event(self.user_step + 2, "USER_INPUT", "USER_EXPLICIT", "DONE", content="stop")
        with patch.object(subprocess, "Popen") as popen:
            monitor.run_resume(self.cid, self.user_step)
            self.assertEqual(popen.call_count, 0)
        self.assertEqual(monitor.with_receipt(self.key, self.record)["state"], "superseded")

    def test_stale_reading_supersedes(self):
        self._dispatch()
        monitor.save("status.json", self._make_state(checked=self.now - 800))
        with patch.object(subprocess, "Popen") as popen:
            monitor.run_resume(self.cid, self.user_step)
            self.assertEqual(popen.call_count, 0)
        self.assertEqual(monitor.with_receipt(self.key, self.record)["state"], "superseded")

    def test_subagent_is_excluded_from_candidates(self):
        sub_id = str(uuid4())
        self._insert_summary(sub_id, non_top_level=1)
        sub_path = monitor.transcript_path(sub_id)
        sub_path.parent.mkdir(parents=True)
        sub_path.write_text("{}\n")
        candidates = monitor.list_project_conversations()
        self.assertEqual([c["conversation_id"] for c in candidates], [self.cid])

    def test_detached_fallback_when_tmux_missing(self):
        candidate = monitor.list_project_conversations(since=self.ledger["since"])[0]
        with patch.multiple(monitor, TMUX_AVAILABLE=False), \
             patch.object(monitor.shutil, "which", return_value=None), \
             patch.object(subprocess, "Popen") as popen:
            popen.return_value.pid = 4242
            monitor.resume(candidate, self.state, self.ledger, self.now)
            self.assertEqual(popen.call_count, 1)
            self.assertTrue(popen.call_args.kwargs["start_new_session"])
            self.assertIs(popen.call_args.kwargs["stdin"], subprocess.DEVNULL)
        record = self.ledger["attempts"][monitor.checkpoint_key(self.cid, self.user_step)]
        self.assertEqual(record["runner"], "detached")
        self.assertEqual(record["pid"], 4242)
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


if __name__ == "__main__":
    unittest.main()
