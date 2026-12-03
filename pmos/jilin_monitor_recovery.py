"""Recover a pending Jilin attachment review from the scheduled monitor."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import time


PENDING_EVENT = "attachment_narrow_recovery_pending"
RECOVERED_EVENTS = frozenset({"attachment_config_collector_recovered", "attachment_narrow_recovery_failed"})
APPROVAL = "你直接监督codex一直到吉林稳定运行起来"
MAX_AGE_SECONDS = 10 * 60
ITEM_NAME = re.compile(r"[a-f0-9]{64}-[0-9]+")
WINDOW_NAME = re.compile(r"window-[0-9]{6}\.log")


def _event_time(event):
    value = event.get("at")
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.timestamp()


def _json_events(path):
    try:
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                if not line.startswith("{"):
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict):
                    yield event
    except (OSError, UnicodeError):
        return


def _safe_window(root, value):
    if not isinstance(value, str):
        return None
    path = Path(value)
    try:
        resolved = path.resolve(strict=True)
        base = root.resolve(strict=True)
    except OSError:
        return None
    if resolved.parent != base or not WINDOW_NAME.fullmatch(resolved.name) or not resolved.is_file():
        return None
    return resolved


def pending_event(roots, *, now=None):
    now = time.time() if now is None else now
    latest = None
    for root in roots:
        root = Path(root)
        if not root.is_dir() or root.is_symlink():
            continue
        for log in root.glob("*/window-*.log"):
            if log.is_symlink() or not log.is_file():
                continue
            events = list(_json_events(log))
            for index, event in enumerate(events):
                if event.get("event") != PENDING_EVENT:
                    continue
                at = _event_time(event)
                item = event.get("item")
                window = _safe_window(log.parent, event.get("window_log"))
                if at is None or not ITEM_NAME.fullmatch(str(item)) or window is None:
                    continue
                if at > now or now - at > MAX_AGE_SECONDS:
                    continue
                later = events[index + 1:]
                if any(row.get("event") in RECOVERED_EVENTS and row.get("item") == item for row in later):
                    continue
                candidate = {"item": item, "window_log": window, "event_at": at,
                             "event_sha256": hashlib.sha256(json.dumps(event, sort_keys=True).encode()).hexdigest(),
                             "package_root": log.parent}
                if latest is None or candidate["event_at"] > latest["event_at"]:
                    latest = candidate
    return latest


def _status(output):
    if re.search(r"\blogin_lock:\s+lock_busy\b", output):
        return "lock_busy"
    if re.search(r"\b(?:rate_limited|auto_budget_exhausted|sms_manual(?:_timeout)?|http_412|http_429)\b", output):
        return "login_protected"
    if re.search(r"(?:^|[\s\"':])logged_in(?:$|[\s\"',])", output) and "unknown_session" not in output:
        return "logged_in"
    if "unknown_session" in output or "logged_out" in output:
        return "not_logged_in"
    return "unverified"


@contextmanager
def _lock(root):
    path = Path(root) / ".jilin-attachment-monitor.lock"
    path.parent.mkdir(mode=0o700, exist_ok=True)
    with path.open("a+") as stream:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def _run(command, *, timeout, cwd=None):
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=timeout, check=False, cwd=cwd)
    except (OSError, subprocess.TimeoutExpired) as error:
        return 127, type(error).__name__
    return result.returncode, (result.stdout or "") + (result.stderr or "")


def recover_pending(pending, *, fleet_bin="fleet", python_bin=None, now=None):
    if not pending:
        return {"status": "none"}
    now = time.time() if now is None else now
    if now - pending["event_at"] > MAX_AGE_SECONDS:
        return {"status": "stale", "item": pending["item"]}
    root = Path(pending["package_root"]).resolve(strict=True)
    recovery = root / "jl103_config_recovery.py"
    if not recovery.is_file() or recovery.is_symlink():
        return {"status": "unavailable", "reason": "recovery_script_missing"}
    python_bin = python_bin or os.environ.get("JILIN_PYTHON", "python3")
    with _lock(root):
        check_path = root / ("fleet-check-" + time.strftime("%Y%m%d-%H%M%S") + ".log")
        commands = []
        login_attempted = False

        def run_fleet(flag):
            command = [fleet_bin, "login", "jilin", flag, "--device", "bound"]
            if flag == "--login-only":
                command.extend(("--approval", APPROVAL))
            code, output = _run(command, timeout=120, cwd=root)
            with check_path.open("a", encoding="utf-8") as stream:
                stream.write(output)
            status = _status(output)
            commands.append({"command": flag, "returncode": code, "status": status})
            return "unverified" if code and status == "logged_in" else status, code, output

        def check_or_relogin():
            nonlocal login_attempted
            status, _, output = run_fleet("--check-only")
            if status == "logged_in":
                return status, output
            if status == "lock_busy":
                return "login_lock_busy", None
            if status == "login_protected":
                return status, None
            if login_attempted:
                return "login_unverified", None
            login_attempted = True
            status, code, _ = run_fleet("--login-only")
            if status == "lock_busy":
                return "login_lock_busy", None
            if status == "login_protected":
                return status, None
            if code != 0 or status == "not_logged_in":
                return "login_failed", None
            status, _, output = run_fleet("--check-only")
            if status == "lock_busy":
                return "login_lock_busy", None
            if status == "login_protected":
                return status, None
            return (status, output) if status == "logged_in" else ("login_unverified", None)

        status, _ = check_or_relogin()
        if status != "logged_in":
            return {"status": status, "item": pending["item"], "commands": commands}

        base = [python_bin, "-B", str(recovery), "--item", pending["item"],
                "--window-log", str(pending["window_log"]), "--approval", APPROVAL, "--apply"]
        code, output = _run(base, timeout=180, cwd=root)
        commands.append({"command": "review-and-ack", "returncode": code})
        if code != 0:
            return {"status": "review_failed", "item": pending["item"], "commands": commands}
        status, output = check_or_relogin()
        if status != "logged_in":
            return {"status": "post_ack_" + status, "item": pending["item"], "commands": commands}
        resume_check_path = root / ("fleet-check-resume-" + time.strftime("%Y%m%d-%H%M%S") + ".log")
        resume_check_path.write_text(output, encoding="utf-8")
        command = [*base, "--fleet-check-log", str(resume_check_path)]
        code, output = _run(command, timeout=180, cwd=root)
        commands.append({"command": "resume", "returncode": code})
        return {"status": "recovered" if code == 0 else "resume_failed", "item": pending["item"],
                "commands": commands}
