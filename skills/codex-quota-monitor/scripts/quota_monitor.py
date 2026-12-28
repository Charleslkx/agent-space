#!/usr/bin/env python3
"""Sample Codex quota and resume explicitly paused turns for one project."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime
from uuid import UUID

CODEX = None
ROOT = None
STATE = None
SESSIONS = None
CODEX_HOME = None
INTERVAL = 300
THRESHOLD = 20
TMUX_SETUP_CMD = (
    "curl -fsSL https://raw.githubusercontent.com/Charleslkx/tmux-setup/"
    "refs/heads/main/tmux-setup.sh | bash -s -- --yes"
)
TMUX_AVAILABLE = True
PROMPT = ("本机额度监控已确认 5 小时额度恢复。请核对原会话最后的额度暂停记录和当前任务状态，"
          "仅继续用户已授权且尚未完成的工作。若已取消、另有新指令或需要用户确认，停止自动执行。"
          "先检查现有进程、远程任务及产物，避免重复提交。再次耗费长时间前继续按额度监控 Skill 检查状态。")


def stamp(t):
    return datetime.fromtimestamp(t).astimezone().isoformat(timespec="seconds") if t else None


def save(name, obj):
    tmp = STATE / (name + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n")
    tmp.replace(STATE / name)


def query():
    def timeout(*_):
        raise TimeoutError
    signal.signal(signal.SIGALRM, timeout)
    with subprocess.Popen([CODEX, "app-server"], cwd=ROOT, stdin=-1, stdout=-1,
                          stderr=subprocess.DEVNULL, text=True) as proc:
        def rpc(method, params, number=None):
            msg = {"method": method, "params": params}
            if number:
                msg["id"] = number
            proc.stdin.write(json.dumps(msg) + "\n")
            proc.stdin.flush()
            if number:
                for line in proc.stdout:
                    response = json.loads(line)
                    if response.get("id") == number:
                        return response["result"]
                raise EOFError
        signal.alarm(45)
        try:
            rpc("initialize", {"clientInfo": {"name": "codex_quota_monitor", "version": "1"}}, 1)
            rpc("initialized", {})
            reply = rpc("account/rateLimits/read", {}, 2)
            limits = (reply.get("rateLimitsByLimitId") or {}).get("codex") or reply["rateLimits"]
            if limits.get("limitId") not in (None, "codex"):
                raise ValueError("unexpected limit")
            return next(w for w in (limits.get("primary"), limits.get("secondary"))
                        if w and w.get("windowDurationMins") == 300)
        finally:
            signal.alarm(0)
            if proc.poll() is None:
                proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()


def sample(window, previous, now):
    remaining = 100 - window["usedPercent"]
    reset = window.get("resetsAt")
    if not 0 <= remaining <= 100 or (reset and reset <= now) or (not reset and remaining < 100):
        raise ValueError("invalid or expired reading")
    hold = previous.get("hold_until", 0)
    if remaining < THRESHOLD:
        hold = max(hold, reset)
    elif now >= hold:
        hold = 0
    return dict(checked=now, time=stamp(now), interval=INTERVAL, remaining_percent=remaining,
                reset_epoch=reset, reset_local=stamp(reset), hold_until=hold,
                action="PAUSE" if hold else "RUN")


def latest(path):
    last = {}
    with path.open() as file:
        info = json.loads(next(file))["payload"]
        if not info.get("cwd") or Path(info["cwd"]).resolve() != ROOT:
            return None
        thread = str(UUID(info["id"]))
        for line in file:
            if '"event_msg"' not in line:
                continue
            event = json.loads(line)
            payload = event["payload"]
            if event["type"] != "event_msg":
                continue
            if payload.get("type") == "user_message" and last.get("type") == "task_started":
                continue
            if payload.get("type") in ("task_started", "task_complete", "turn_aborted", "user_message"):
                last = payload
    return thread, last


def marker(event, reset):
    return f'[codex-quota-pause {event["turn_id"]} {reset}]'


def status(thread_id):
    state = json.loads((STATE / "status.json").read_text())
    if time.time() - state["checked"] > state.get("interval", INTERVAL) + 90:
        state["action"] = "STALE"
    state["state_dir"] = str(STATE)
    ledger = STATE / "ledger.json"
    if ledger.exists():
        attempts = json.loads(ledger.read_text())["attempts"]
        if attempts:
            turn = next(reversed(attempts))
            state["last_resume"] = with_receipt(turn, attempts[turn])
    print(json.dumps(state, ensure_ascii=False))
    if state["action"] == "PAUSE" and thread_id:
        thread = str(UUID(thread_id))
        path = next(SESSIONS.glob(f"*/*/*/*-{thread}.jsonl"), None)
        result = latest(path) if path else None
        if result and result[1].get("type") == "task_started":
            print(marker(result[1], state["hold_until"]))


def ready(event, now, since, done):
    if event.get("type") != "task_complete" or event.get("completed_at", 0) < since:
        return False
    message = (event.get("last_agent_message") or "").strip()
    if not message or not event.get("turn_id") or event["turn_id"] in done:
        return False
    line = message.splitlines()[-1]
    if not line.startswith("[codex-quota-pause "):
        return False
    parts = line.removesuffix("]").split()
    if len(parts) != 3 or not parts[-1].isdigit():
        return False
    reset = int(parts[-1])
    return line == marker(event, reset) and since <= reset <= now


def with_receipt(turn, record):
    """Only the worker writes receipts. The watcher owns ledger.json."""
    if not record.get("receipt"):
        return record
    receipt = STATE / record["receipt"]
    if receipt.exists():
        data = json.loads(receipt.read_text())
        if data["turn"] == turn and data["thread"] == record["thread"]:
            return record | data
    return record


def run_resume(thread, turn):
    """Recheck the original checkpoint inside tmux and observe the CLI event stream."""
    ledger = json.loads((STATE / "ledger.json").read_text())
    record = ledger["attempts"][turn]
    if record["thread"] != thread or record["state"] not in ("launching", "dispatched"):
        return
    receipt = dict(thread=thread, turn=turn, state="checking", started=stamp(time.time()))
    # Exclusive creation also guards against two workers for the same checkpoint.
    try:
        with (STATE / record["log"]).open("x") as log:
            state = json.loads((STATE / "status.json").read_text())
            path = next(SESSIONS.glob(f"*/*/*/*-{thread}.jsonl"), None)
            result = latest(path) if path else None
            if (state["action"] != "RUN" or time.time() - state["checked"] > state["interval"] + 90
                    or not result or result[0] != thread or result[1].get("turn_id") != turn
                    or not ready(result[1], state["checked"], ledger["since"], {})):
                receipt.update(state="superseded")
                return

            env = os.environ.copy()
            env.pop("CODEX_THREAD_ID", None)
            command = [CODEX, "exec", "resume", "--json", thread, PROMPT]
            matched = started = completed = False
            with subprocess.Popen(command, cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=log, text=True, errors="replace") as proc:
                for line in proc.stdout:
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    kind = event.get("type")
                    if kind == "thread.started":
                        matched = event.get("thread_id") == thread
                    elif kind == "turn.started" and matched:
                        started = True
                        receipt.update(state="turn_observed", observed=stamp(time.time()))
                        save(record["receipt"], receipt)
                    elif kind == "turn.completed" and started:
                        completed = True
                    if kind in ("thread.started", "turn.started", "turn.completed", "turn.failed", "error"):
                        print(stamp(time.time()), kind, file=log, flush=True)
                code = proc.wait()
            receipt["code"] = code
            if not started:
                receipt["state"] = "unconfirmed"
            elif completed and code == 0:
                receipt["state"] = "completed"
            else:
                receipt["state"] = "failed"
    except FileExistsError:
        return
    except (OSError, ValueError, KeyError, StopIteration) as error:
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


def _spawn_worker(worker_cmd, job, turn, use_tmux):
    if use_tmux and shutil.which("tmux"):
        command = ["tmux", "new-session", "-d", "-s", job, "-c", str(ROOT),
                   "env", "-u", "CODEX_THREAD_ID", f"CODEX_HOME={CODEX_HOME}",
                   f"XDG_STATE_HOME={STATE.parent.parent}", f"PATH={os.environ['PATH']}",
                   *worker_cmd]
        if subprocess.run(command, stdin=subprocess.DEVNULL).returncode == 0:
            return {"runner": "tmux", "session": job}
        return None
    env = os.environ.copy()
    env.pop("CODEX_THREAD_ID", None)
    env["CODEX_HOME"] = str(CODEX_HOME)
    env["XDG_STATE_HOME"] = str(STATE.parent.parent)
    runner_log = STATE / f"{turn}.runner.log"
    with runner_log.open("ab") as handle:
        proc = subprocess.Popen(
            worker_cmd, cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
            stdout=handle, stderr=subprocess.STDOUT,
            start_new_session=True, close_fds=True,
        )
    return {
        "runner": "detached",
        "session": f"pid:{proc.pid}",
        "pid": proc.pid,
        "runner_log": runner_log.name,
    }


def resume(path, ledger, now):
    result = latest(path)
    if not result:
        return
    thread, event = result
    if not ready(event, now, ledger["since"], ledger["attempts"]):
        return
    turn = str(UUID(event["turn_id"]))
    if turn != event["turn_id"] or latest(path) != result:
        return
    job = "5h-" + STATE.name[:8] + "-" + turn[-12:]
    record = dict(thread=thread, time=stamp(now), session=job, state="launching",
                  log=turn + ".log", receipt=turn + ".exit.json")
    ledger["attempts"][turn] = record
    save("ledger.json", ledger)
    worker_cmd = [sys.executable, str(Path(__file__).resolve()), "continue",
                  "--project", str(ROOT), "--thread-id", thread, "--turn-id", turn]
    launched = _spawn_worker(worker_cmd, job, turn, use_tmux=TMUX_AVAILABLE)
    if not launched:
        del ledger["attempts"][turn]
    else:
        record.update(launched)
        record["state"] = "dispatched"
    save("ledger.json", ledger)


def monitor():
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
            state = sample(query(), state, int(time.time()))
            save("status.json", state)
            print(state, flush=True)
            for turn, record in ledger["attempts"].items():
                if record["state"] in ("launching", "dispatched", "turn_observed"):
                    ledger["attempts"][turn] = with_receipt(turn, record)
            save("ledger.json", ledger)
            if state["action"] == "RUN":
                for path in SESSIONS.glob("*/*/*/*.jsonl"):
                    try:
                        if path.stat().st_mtime >= ledger["since"]:
                            resume(path, ledger, state["checked"])
                    except (ValueError, KeyError, StopIteration, OSError) as error:
                        print(stamp(start), type(error).__name__, flush=True)
        except Exception as error:
            print(stamp(start), type(error).__name__, flush=True)
        wait = INTERVAL
        if state.get("hold_until", 0) > start:
            wait = min(wait, state["hold_until"] - start + 5)
        time.sleep(max(1, start + wait - time.time()))


def main():
    global ROOT, STATE, SESSIONS, CODEX_HOME, CODEX, INTERVAL, THRESHOLD, TMUX_AVAILABLE
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("watch", "status", "continue"))
    parser.add_argument("--project", type=Path, required=True)
    parser.add_argument("--interval", type=int, default=300, metavar="SECONDS")
    parser.add_argument("--threshold", type=int, default=20, metavar="PERCENT")
    parser.add_argument("--thread-id", default=os.environ.get("CODEX_THREAD_ID"))
    parser.add_argument("--turn-id", help=argparse.SUPPRESS)
    parser.add_argument("--no-tmux", action="store_true",
                        help="Run resume jobs as detached background processes without tmux")
    args = parser.parse_args()
    if not args.project.is_dir() or args.interval < 1 or not 1 <= args.threshold <= 100:
        parser.error("expected a project directory, a positive interval, and a threshold of 1–100")
    ROOT = args.project.resolve()
    CODEX_HOME = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser().resolve()
    SESSIONS = CODEX_HOME / "sessions"
    state_base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    key = hashlib.sha256(os.fsencode(ROOT) + b"\0" + os.fsencode(CODEX_HOME)).hexdigest()[:24]
    STATE = state_base.resolve() / "codex-quota-monitor" / key
    INTERVAL, THRESHOLD = args.interval, args.threshold
    os.umask(0o077)
    try:
        if args.command == "status":
            status(args.thread_id)
        else:
            CODEX = shutil.which("codex")
            if not CODEX:
                parser.error("watch and continue require codex on PATH")
            if args.command == "continue":
                if not args.thread_id or not args.turn_id:
                    parser.error("internal resume requires thread and turn IDs")
                run_resume(str(UUID(args.thread_id)), str(UUID(args.turn_id)))
            else:
                TMUX_AVAILABLE = ensure_tmux(no_tmux=args.no_tmux)
                monitor()
    except BlockingIOError:
        parser.exit(1, "A monitor already owns this project's state.\n")
    except FileNotFoundError:
        parser.exit(1, "Project quota status is unavailable. Check the monitor.\n")


if __name__ == "__main__":
    main()
