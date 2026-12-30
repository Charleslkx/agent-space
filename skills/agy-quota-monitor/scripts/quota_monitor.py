#!/usr/bin/env python3
"""Sample Antigravity (agy) quota and resume explicitly paused turns for one project."""
import argparse
from datetime import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import time
from urllib.parse import unquote, urlparse
from uuid import UUID

AGY = None
ROOT = None
STATE = None
AGY_HOME = None
BRAIN = None
SUMMARIES_DB = None
INTERVAL = 300
THRESHOLD = 20
PROMPT = (
    "本机额度监控已确认 AGY 额度恢复。请核对原会话最后的额度暂停记录和当前任务状态，"
    "仅继续用户已授权且尚未完成的工作。若已取消、另有新指令或需要用户确认，停止自动执行。"
    "先检查现有进程、后台任务及产物，避免重复提交。再次耗费长时间前继续按额度监控 Skill 检查状态。"
)

TMUX_SETUP_CMD = (
    "curl -fsSL https://raw.githubusercontent.com/Charleslkx/tmux-setup/"
    "refs/heads/main/tmux-setup.sh | bash -s -- --yes"
)
TMUX_AVAILABLE = True
GROUP_LABELS = {
    "gemini": "Gemini Models",
    "3p": "Claude and GPT models",
}


def stamp(t):
    return datetime.fromtimestamp(t).astimezone().isoformat(timespec="seconds") if t else None


def parse_iso_epoch(value):
    if not value:
        return None
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    return int(datetime.fromisoformat(text).timestamp())


def save(name, obj):
    tmp = STATE / (name + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n")
    tmp.replace(STATE / name)


def resolve_group_name(raw_name):
    name = (raw_name or "").lower()
    if "claude" in name or "gpt" in name or "3p" in name:
        return "3p"
    if "gemini" in name:
        return "gemini"
    return None


def model_to_group(model, override="auto"):
    if override in ("gemini", "3p"):
        return override
    name = (model or "").lower()
    if any(token in name for token in ("claude", "opus", "sonnet", "gpt", "o1", "o3", "o4", "anthropic", "openai")):
        return "3p"
    return "gemini"


def parse_usage_output(raw_text):
    text = raw_text.strip()
    if not text:
        raise ValueError("empty agy usage output")
    try:
        payload = json.loads(text)
    except ValueError:
        payload = None
        for line in reversed(text.splitlines()):
            line = line.strip()
            if line.startswith("{"):
                payload = json.loads(line)
                break
        if payload is None:
            raise ValueError("invalid JSON from agy usage")
    if payload.get("status") != "SUCCESS":
        raise ValueError(f"agy usage failed: {payload.get('status')}")
    data = (payload.get("command") or {}).get("data") or {}
    groups = data.get("groups")
    if not isinstance(groups, list) or not groups:
        raise ValueError("missing quota groups in agy usage output")
    return groups


def query():
    result = subprocess.run(
        [AGY, "usage", "--json"],
        cwd=ROOT,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=45,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(f"agy usage exited {result.returncode}")
    return parse_usage_output(result.stdout)


def sample_groups(raw_groups, previous, now):
    prev_groups = previous.get("groups") or {}
    parsed = {}
    for entry in raw_groups:
        key = resolve_group_name(entry.get("name"))
        if not key:
            continue
        buckets = {}
        hold = (prev_groups.get(key) or {}).get("hold_until", 0)
        limiting = None
        for bucket in entry.get("buckets") or []:
            window = bucket.get("window")
            if window not in ("5h", "weekly"):
                continue
            fraction = bucket.get("remaining_fraction")
            if fraction is None:
                raise ValueError(f"missing remaining_fraction for {key}/{window}")
            fraction = float(fraction)
            remaining = fraction * 100
            reset = parse_iso_epoch(bucket.get("reset_time"))
            if not 0 <= remaining <= 100:
                raise ValueError(f"invalid remaining_fraction for {key}/{window}")
            if reset is not None and reset <= now:
                raise ValueError(f"expired reset_time for {key}/{window}")
            if reset is None and remaining < 100:
                raise ValueError(f"missing reset_time for {key}/{window}")
            if fraction < THRESHOLD / 100:
                hold = max(hold, reset)
            item = {
                "id": bucket.get("id"),
                "window": window,
                "remaining_percent": remaining,
                "reset_epoch": reset,
                "reset_local": stamp(reset),
            }
            buckets[window] = item
            if limiting is None or remaining < limiting["remaining_percent"] or (
                remaining == limiting["remaining_percent"]
                and (reset or 0) > (limiting["reset_epoch"] or 0)
            ):
                limiting = item
        if not buckets:
            raise ValueError(f"no valid buckets for {key}")
        if hold and now >= hold:
            hold = 0
        parsed[key] = {
            "name": entry.get("name") or GROUP_LABELS.get(key, key),
            "remaining_percent": limiting["remaining_percent"],
            "limiting_window": limiting["window"],
            "reset_epoch": limiting["reset_epoch"],
            "reset_local": limiting["reset_local"],
            "hold_until": hold,
            "action": "PAUSE" if hold else "RUN",
            "buckets": buckets,
        }
    if not parsed:
        raise ValueError("no recognized quota groups found")
    return {
        "checked": now,
        "time": stamp(now),
        "interval": INTERVAL,
        "threshold": THRESHOLD,
        "groups": parsed,
    }


def _uri_matches_root(uri):
    parsed = urlparse(uri)
    if parsed.scheme != "file":
        return False
    return Path(unquote(parsed.path)).resolve() == ROOT


def read_summary(conversation_id):
    if not SUMMARIES_DB.exists():
        return None
    con = sqlite3.connect(f"file:{SUMMARIES_DB}?mode=ro", uri=True, timeout=5.0)
    try:
        row = con.execute(
            "SELECT conversation_id, workspace_uris, status, project_id, "
            "non_top_level, parent_conversation_id, not_fully_idle, killed, "
            "last_user_input_step_index, step_count "
            "FROM conversation_summaries WHERE conversation_id = ?",
            (conversation_id,),
        ).fetchone()
    finally:
        con.close()
    if not row:
        return None
    try:
        uris = json.loads(row[1] or "[]")
    except ValueError:
        uris = []
    return {
        "conversation_id": row[0],
        "workspace_uris": uris,
        "matches_root": any(_uri_matches_root(u) for u in uris if isinstance(u, str)),
        "status": row[2] or "",
        "project_id": row[3] or "",
        "non_top_level": bool(row[4]),
        "parent_conversation_id": row[5] or "",
        "not_fully_idle": bool(row[6]),
        "killed": bool(row[7]),
        "last_user_input_step_index": int(row[8]) if row[8] is not None else -1,
        "step_count": int(row[9]) if row[9] is not None else 0,
    }


def list_project_conversations(since=0):
    if not SUMMARIES_DB.exists():
        return []
    con = sqlite3.connect(f"file:{SUMMARIES_DB}?mode=ro", uri=True, timeout=5.0)
    try:
        rows = con.execute(
            "SELECT conversation_id, workspace_uris, status, project_id, "
            "non_top_level, parent_conversation_id, not_fully_idle, killed, "
            "last_user_input_step_index, step_count "
            "FROM conversation_summaries"
        ).fetchall()
    finally:
        con.close()
    matched = []
    for row in rows:
        if row[4] or (row[5] or "") or row[7]:
            continue
        try:
            uris = json.loads(row[1] or "[]")
        except ValueError:
            continue
        if not any(_uri_matches_root(u) for u in uris if isinstance(u, str)):
            continue
        cid = row[0]
        path = transcript_path(cid)
        if not path.exists():
            continue
        if since and path.stat().st_mtime < since:
            continue
        matched.append({
            "conversation_id": cid,
            "status": row[2] or "",
            "project_id": row[3] or "",
            "not_fully_idle": bool(row[6]),
            "last_user_input_step_index": int(row[8]) if row[8] is not None else -1,
            "step_count": int(row[9]) if row[9] is not None else 0,
            "transcript": path,
        })
    return matched


def transcript_path(conversation_id):
    return BRAIN / conversation_id / ".system_generated" / "logs" / "transcript.jsonl"


def read_transcript(path):
    last_model = None
    last_user_step = 0
    last_event = None
    with path.open(errors="replace") as file:
        for line in file:
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except ValueError:
                # A partial append may be a new user instruction. Wait for the next sample.
                return None
            if not isinstance(event, dict):
                return None
            kind = event.get("type")
            if kind == "USER_INPUT":
                step = event.get("step_index")
                if isinstance(step, int):
                    last_user_step = step
            elif kind == "PLANNER_RESPONSE" and event.get("model"):
                last_model = event["model"]
            last_event = event
    if last_event is None:
        return None
    return {
        "last_model": last_model,
        "last_user_step": last_user_step,
        "last_event": last_event,
    }


def marker(user_step, reset):
    return f"[agy-quota-pause {user_step} {reset}]"


def checkpoint_key(conversation_id, user_step):
    return f"{conversation_id}:{user_step}"


def _build_status_view(state, group_key, model=None):
    view = {
        "checked": state["checked"],
        "time": state["time"],
        "interval": state.get("interval", INTERVAL),
        "threshold": state.get("threshold", THRESHOLD),
        "group": group_key,
        "model": model,
    }
    group = (state.get("groups") or {}).get(group_key)
    if group:
        view.update({
            "group_name": group["name"],
            "remaining_percent": group["remaining_percent"],
            "limiting_window": group["limiting_window"],
            "reset_epoch": group["reset_epoch"],
            "reset_local": group["reset_local"],
            "hold_until": group["hold_until"],
            "action": group["action"],
            "buckets": group["buckets"],
        })
    else:
        view.update({
            "action": "UNKNOWN",
            "hold_until": 0,
        })
    view["groups"] = state.get("groups") or {}
    return view


def status(conversation_id, group_override="auto"):
    state = json.loads((STATE / "status.json").read_text())
    model = None
    info = None
    if conversation_id:
        cid = str(UUID(conversation_id))
        path = transcript_path(cid)
        if path.exists():
            info = read_transcript(path)
            if info:
                model = info["last_model"]
    group_key = model_to_group(model, group_override)
    view = _build_status_view(state, group_key, model=model)
    if time.time() - state["checked"] > state.get("interval", INTERVAL) + 90:
        view["action"] = "STALE"
    view["state_dir"] = str(STATE)
    ledger = STATE / "ledger.json"
    if ledger.exists():
        attempts = json.loads(ledger.read_text()).get("attempts") or {}
        if attempts:
            key = next(reversed(attempts))
            view["last_resume"] = with_receipt(key, attempts[key])
    print(json.dumps(view, ensure_ascii=False))
    if view.get("action") == "PAUSE" and conversation_id and info:
        summary = read_summary(str(UUID(conversation_id)))
        if (summary and summary["matches_root"] and not summary["non_top_level"]
                and not summary["parent_conversation_id"] and not summary["killed"]):
            last = info["last_event"]
            is_active = (
                summary["status"] == "CASCADE_RUN_STATUS_RUNNING"
                or summary["not_fully_idle"]
                or last.get("type") != "PLANNER_RESPONSE"
                or bool(last.get("tool_calls"))
            )
            if is_active:
                print(marker(info["last_user_step"], view["hold_until"]))


def ready(info, now, since, done, conversation_id):
    if not info:
        return False
    last = info["last_event"]
    if last.get("type") != "PLANNER_RESPONSE" or last.get("status") != "DONE" or last.get("tool_calls"):
        return False
    created = parse_iso_epoch(last.get("created_at"))
    if created is None or created < since:
        return False
    key = checkpoint_key(conversation_id, info["last_user_step"])
    if key in done:
        return False
    content = (last.get("content") or "").strip()
    if not content:
        return False
    line = content.splitlines()[-1].strip()
    if not line.startswith("[agy-quota-pause "):
        return False
    parts = line.removesuffix("]").split()
    if len(parts) != 3 or not parts[1].isdigit() or not parts[2].isdigit():
        return False
    step, reset = int(parts[1]), int(parts[2])
    return (
        step == info["last_user_step"]
        and line == marker(step, reset)
        and since <= reset <= now
    )


def with_receipt(key, record):
    """Only the worker writes receipts. The watcher owns ledger.json."""
    if not record.get("receipt"):
        return record
    receipt = STATE / record["receipt"]
    if receipt.exists():
        data = json.loads(receipt.read_text())
        if data.get("key") == key and data.get("conversation_id") == record["conversation_id"]:
            return record | data
    return record


def _build_resume_command(conversation_id, options):
    command = [
        AGY,
        "--conversation",
        conversation_id,
        "-p",
        PROMPT,
        "--output-format",
        "stream-json",
    ]
    if options.get("model"):
        command.extend(["--model", options["model"]])
    if options.get("effort"):
        command.extend(["--effort", options["effort"]])
    if options.get("mode"):
        command.extend(["--mode", options["mode"]])
    if options.get("sandbox"):
        command.append("--sandbox")
    if options.get("project_id"):
        command.extend(["--project", options["project_id"]])
    return command


def _clean_env():
    env = os.environ.copy()
    for name in (
        "ANTIGRAVITY_CONVERSATION_ID",
        "ANTIGRAVITY_TRAJECTORY_ID",
        "ANTIGRAVITY_ROOT_CONVERSATION_ID",
        "ANTIGRAVITY_LS_ADDRESS",
        "ANTIGRAVITY_CSRF_TOKEN",
    ):
        env.pop(name, None)
    return env


def run_resume(conversation_id, user_step):
    """Recheck the original checkpoint inside tmux and observe the CLI event stream."""
    key = checkpoint_key(conversation_id, user_step)
    ledger = json.loads((STATE / "ledger.json").read_text())
    record = ledger["attempts"].get(key)
    if not record or record["conversation_id"] != conversation_id or record["state"] not in ("launching", "dispatched"):
        return
    receipt = {
        "key": key,
        "conversation_id": conversation_id,
        "user_step": user_step,
        "state": "checking",
        "started": stamp(time.time()),
    }
    try:
        with (STATE / record["log"]).open("x") as log:
            state = json.loads((STATE / "status.json").read_text())
            summary = read_summary(conversation_id)
            path = transcript_path(conversation_id)
            info = read_transcript(path) if path.exists() else None
            group_key = model_to_group(
                info["last_model"] if info else None,
                record.get("group_override", "auto"),
            )
            group_state = (state.get("groups") or {}).get(group_key) or {}
            stale = time.time() - state["checked"] > state.get("interval", INTERVAL) + 90
            idle = bool(
                summary
                and summary["matches_root"]
                and not summary["non_top_level"]
                and not summary["parent_conversation_id"]
                and summary["last_user_input_step_index"] <= user_step
                and not summary["killed"]
                and summary["status"] == "CASCADE_RUN_STATUS_IDLE"
                and not summary["not_fully_idle"]
            )
            if (
                stale
                or group_state.get("action") != "RUN"
                or not idle
                or not info
                or info["last_user_step"] != user_step
                or not ready(info, state["checked"], ledger["since"], {}, conversation_id)
            ):
                receipt["state"] = "superseded"
                return

            command = _build_resume_command(conversation_id, record.get("options") or {})
            observed = completed = False
            with subprocess.Popen(
                command,
                cwd=ROOT,
                env=_clean_env(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=log,
                text=True,
                errors="replace",
            ) as proc:
                for line in proc.stdout:
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    event_cid = event.get("conversation_id")
                    event_status = event.get("status")
                    event_type = event.get("type") or event_status
                    if event_cid == conversation_id and not observed:
                        observed = True
                        receipt.update(state="turn_observed", observed=stamp(time.time()))
                        save(record["receipt"], receipt)
                    if observed and event_cid in (None, conversation_id) and event_status == "SUCCESS":
                        completed = True
                    if event_type in ("init", "result", "SUCCESS", "CANCELED", "FAILED", "ERROR"):
                        print(stamp(time.time()), event_type, file=log, flush=True)
                code = proc.wait()
            receipt["code"] = code
            if not observed:
                receipt["state"] = "unconfirmed"
            elif completed and code == 0:
                receipt["state"] = "completed"
            else:
                receipt["state"] = "failed"
    except FileExistsError:
        return
    except (OSError, ValueError, KeyError, StopIteration, sqlite3.Error) as error:
        receipt.update(state="failed", error=type(error).__name__)
    finally:
        if receipt["state"] != "checking":
            receipt["ended"] = stamp(time.time())
            save(record["receipt"], receipt)


def ensure_tmux(no_tmux=False):
    """Return True if tmux is available, optionally prompting to install it on TTY."""
    if no_tmux:
        return False
    if shutil.which("tmux"):
        return True
    if not sys.stdin.isatty():
        print("未检测到 tmux，且当前非交互环境；自动降级为后台独立进程模式。", file=sys.stderr, flush=True)
        return False
    print(f"未检测到 tmux。是否执行以下脚本安装并配置 tmux？\n  {TMUX_SETUP_CMD}", file=sys.stderr, flush=True)
    try:
        answer = input("确认安装并配置 tmux? [y/N]: ").strip().lower()
    except EOFError:
        answer = ""
    if answer in ("y", "yes"):
        code = subprocess.run(["bash", "-c", TMUX_SETUP_CMD], check=False).returncode
        if code == 0 and shutil.which("tmux"):
            return True
        print("tmux 安装配置未完成，降级为后台独立进程模式。", file=sys.stderr, flush=True)
        return False
    print("已跳过 tmux 配置，降级为后台独立进程模式。", file=sys.stderr, flush=True)
    return False


def _spawn_worker(worker_cmd, worker_env, job, slug, use_tmux):
    if use_tmux and shutil.which("tmux"):
        tmux_cmd = [
            "tmux",
            "new-session",
            "-d",
            "-s",
            job,
            "-c",
            str(ROOT),
            "env",
            "-u",
            "ANTIGRAVITY_CONVERSATION_ID",
            "-u",
            "ANTIGRAVITY_TRAJECTORY_ID",
            "-u",
            "ANTIGRAVITY_ROOT_CONVERSATION_ID",
            "-u",
            "ANTIGRAVITY_LS_ADDRESS",
            "-u",
            "ANTIGRAVITY_CSRF_TOKEN",
            f"ANTIGRAVITY_APP_DATA_DIR={AGY_HOME}",
            f"XDG_STATE_HOME={STATE.parent.parent}",
            f"PATH={os.environ['PATH']}",
            *worker_cmd,
        ]
        if subprocess.run(tmux_cmd, stdin=subprocess.DEVNULL).returncode == 0:
            return {"runner": "tmux", "session": job}
        return None
    runner_log = STATE / f"{slug}.runner.log"
    with runner_log.open("ab") as handle:
        proc = subprocess.Popen(
            worker_cmd,
            cwd=ROOT,
            env=worker_env,
            stdin=subprocess.DEVNULL,
            stdout=handle,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
        )
    return {
        "runner": "detached",
        "session": f"pid:{proc.pid}",
        "pid": proc.pid,
        "runner_log": runner_log.name,
    }


def resume(candidate, state, ledger, now, group_override="auto", options=None):
    cid = candidate["conversation_id"]
    if candidate["status"] != "CASCADE_RUN_STATUS_IDLE" or candidate["not_fully_idle"]:
        return
    path = candidate["transcript"]
    info = read_transcript(path)
    if not ready(info, now, ledger["since"], ledger["attempts"], cid):
        return
    group_key = model_to_group(info["last_model"], group_override)
    group_state = (state.get("groups") or {}).get(group_key) or {}
    if group_state.get("action") != "RUN":
        return
    if candidate["last_user_input_step_index"] > info["last_user_step"] or read_transcript(path) != info:
        return
    user_step = info["last_user_step"]
    key = checkpoint_key(cid, user_step)
    job = "agyq-" + STATE.name[:8] + "-" + cid[-8:] + f"-{user_step}"
    slug = f"{cid}-{user_step}"
    record = {
        "conversation_id": cid,
        "user_step": user_step,
        "model": info["last_model"],
        "group": group_key,
        "group_override": group_override,
        "options": dict(options or {}),
        "time": stamp(now),
        "session": job,
        "state": "launching",
        "log": slug + ".log",
        "receipt": slug + ".exit.json",
    }
    ledger["attempts"][key] = record
    save("ledger.json", ledger)
    worker_cmd = [
        sys.executable,
        str(Path(__file__).resolve()),
        "continue",
        "--project",
        str(ROOT),
        "--conversation-id",
        cid,
        "--step-index",
        str(user_step),
    ]
    worker_env = _clean_env()
    worker_env["ANTIGRAVITY_APP_DATA_DIR"] = str(AGY_HOME)
    worker_env["XDG_STATE_HOME"] = str(STATE.parent.parent)
    launched = _spawn_worker(worker_cmd, worker_env, job, slug, use_tmux=TMUX_AVAILABLE)
    if not launched:
        del ledger["attempts"][key]
    else:
        record.update(launched)
        record["state"] = "dispatched"
    save("ledger.json", ledger)


def _next_wait(state, start):
    wait = INTERVAL
    for group in (state.get("groups") or {}).values():
        hold = group.get("hold_until", 0)
        if hold > start:
            wait = min(wait, hold - start + 5)
    return wait


def monitor(group_override="auto", options=None):
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock = (STATE / "lock").open("a")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    ledger = {"since": int(time.time()), "attempts": {}}
    if (STATE / "ledger.json").exists():
        ledger = json.loads((STATE / "ledger.json").read_text())
    save("ledger.json", ledger)
    state = {}
    if (STATE / "status.json").exists():
        state = json.loads((STATE / "status.json").read_text())
    while True:
        start = int(time.time())
        try:
            state = sample_groups(query(), state, int(time.time()))
            save("status.json", state)
            print(json.dumps(state, ensure_ascii=False), flush=True)
            for key, record in ledger["attempts"].items():
                if record["state"] in ("launching", "dispatched", "turn_observed"):
                    ledger["attempts"][key] = with_receipt(key, record)
            save("ledger.json", ledger)
            if any(g.get("action") == "RUN" for g in state["groups"].values()):
                for candidate in list_project_conversations(since=ledger["since"]):
                    try:
                        resume(candidate, state, ledger, state["checked"], group_override=group_override, options=options)
                    except (ValueError, KeyError, StopIteration, OSError, sqlite3.Error) as error:
                        print(stamp(start), type(error).__name__, flush=True)
        except Exception as error:
            print(stamp(start), type(error).__name__, error, flush=True)
        wait = _next_wait(state, start)
        time.sleep(max(1, start + wait - time.time()))


def main():
    global ROOT, STATE, AGY_HOME, BRAIN, SUMMARIES_DB, AGY, INTERVAL, THRESHOLD, TMUX_AVAILABLE
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("watch", "status", "continue"))
    parser.add_argument("--project", type=Path, required=True)
    parser.add_argument("--interval", type=int, default=300, metavar="SECONDS")
    parser.add_argument("--threshold", type=int, default=20, metavar="PERCENT")
    parser.add_argument("--group", choices=("auto", "gemini", "3p"), default="auto")
    parser.add_argument("--conversation-id", default=os.environ.get("ANTIGRAVITY_CONVERSATION_ID"))
    parser.add_argument("--step-index", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--model", help="Optional model override for resumed turns")
    parser.add_argument("--effort", help="Optional reasoning effort override for resumed turns")
    parser.add_argument("--mode", choices=("accept-edits", "auto", "plan"), help="Optional execution mode for resumed turns")
    parser.add_argument("--sandbox", action="store_true", help="Run resumed turns with --sandbox")
    parser.add_argument("--project-id", help="Optional AGY --project value for resumed turns")
    parser.add_argument("--no-tmux", action="store_true", help="Run resume jobs as detached background processes without tmux")
    args = parser.parse_args()

    if not args.project.is_dir() or args.interval < 1 or not 1 <= args.threshold <= 100:
        parser.error("expected a project directory, a positive interval, and a threshold of 1-100")

    ROOT = args.project.resolve()
    AGY_HOME = Path(os.environ.get("ANTIGRAVITY_APP_DATA_DIR") or Path.home() / ".gemini/antigravity-cli").expanduser().resolve()
    BRAIN = AGY_HOME / "brain"
    SUMMARIES_DB = AGY_HOME / "conversation_summaries.db"
    state_base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    key = hashlib.sha256(os.fsencode(ROOT) + b"\0" + os.fsencode(AGY_HOME)).hexdigest()[:24]
    STATE = state_base.resolve() / "agy-quota-monitor" / key
    INTERVAL, THRESHOLD = args.interval, args.threshold
    os.umask(0o077)
    options = {
        "model": args.model,
        "effort": args.effort,
        "mode": args.mode,
        "sandbox": args.sandbox,
        "project_id": args.project_id,
    }
    try:
        if args.command == "status":
            status(args.conversation_id, group_override=args.group)
        else:
            AGY = shutil.which("agy")
            if not AGY:
                parser.error("watch and continue require agy on PATH")
            if args.command == "continue":
                if not args.conversation_id or args.step_index is None or args.step_index < 0:
                    parser.error("internal resume requires conversation-id and step-index")
                run_resume(str(UUID(args.conversation_id)), args.step_index)
            else:
                TMUX_AVAILABLE = ensure_tmux(no_tmux=args.no_tmux)
                monitor(group_override=args.group, options=options)
    except BlockingIOError:
        parser.exit(1, "A monitor already owns this project's state.\n")
    except FileNotFoundError:
        parser.exit(1, "Project quota status is unavailable. Check the monitor.\n")


if __name__ == "__main__":
    main()
