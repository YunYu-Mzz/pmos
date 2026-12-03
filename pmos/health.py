"""Fleet's read-only snapshot. No StateStore, Ledger, archive or browser access."""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import sqlite3
import stat
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from . import monitor
from .province import REPO

# (required columns, SQL aggregate); missing columns only disable dependent fields.
BUSINESS = "kind IN ('collect','sample')"
ANSWER = "outcome IN ('success','empty')"
METRICS = {
    "last_answer_at": ({"kind", "finished_at", "outcome"},
                       f"MAX(CASE WHEN {BUSINESS} AND {ANSWER} THEN finished_at END)"),
    "last_keepalive_at": ({"kind", "finished_at", "outcome"},
                          f"MAX(CASE WHEN kind='keepalive' AND {ANSWER} THEN finished_at END)"),
    "last_watch_at": ({"kind", "finished_at", "outcome"},
                      f"MAX(CASE WHEN kind='watch' AND {ANSWER} THEN finished_at END)"),
    "attempts_pending": ({"outcome"}, "COUNT(CASE WHEN outcome='pending' THEN 1 END)"),
    "attempts_unknown": ({"outcome"}, "COUNT(CASE WHEN outcome='unknown' THEN 1 END)"),
    "requests_last_hour": ({"kind", "started_at"},
                           f"COUNT(CASE WHEN {BUSINESS} AND started_at>=:hour THEN 1 END)"),
    "answers_last_24h": ({"kind", "outcome", "finished_at"},
                         f"COUNT(CASE WHEN {BUSINESS} AND {ANSWER} AND finished_at BETWEEN :day AND :now THEN 1 END)"),
}


def _regular(path):
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError("not a regular file")


def _read(path):
    # Reject symlinks at open time, including a file replaced after directory lookup.
    def nofollow(name, flags):
        return os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)
    with open(path, encoding="utf-8", opener=nofollow) as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise ValueError("not a regular file")
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError("not an object")
    return data


def _sql_metrics(db, now, *, production=False):
    result = {}
    db.execute("PRAGMA query_only=ON")
    db.execute("PRAGMA temp_store=MEMORY")
    db.execute("PRAGMA trusted_schema=OFF")
    db.execute("BEGIN")
    tables = {r[0] for r in db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name IN "
        "('tasks','attempts','owner_handoff','handoff_extensions','handoff_budget_policies')")}
    if "tasks" in tables and "status" in {r[1] for r in db.execute("PRAGMA table_info(tasks)")}:
        counts = dict(db.execute("SELECT status,COUNT(*) FROM tasks GROUP BY status"))
        if all(_code(key) is not None for key in counts):
            result["tasks"] = counts
    if "attempts" in tables:
        columns = {r[1] for r in db.execute("PRAGMA table_info(attempts)")}
        selected = {key: sql for key, (needs, sql) in METRICS.items() if needs <= columns}
        if selected:
            row = db.execute("SELECT " + ",".join(selected.values()) + " FROM attempts",
                             {"hour": now - 3600, "day": now - 86400, "now": now}).fetchone()
            result.update(zip(selected, row))
    # Isolate optional budget fields from the existing metrics. No receipt body leaves
    # SQLite: only the type and integer at this one JSON path are selected.
    result.update(_budget(db, tables))
    if production:
        from .production_accounting import request_metrics
        result.update(request_metrics(db, now))
        if "business_requests" in result:
            requests = result["business_requests"]
            result.update(attempts_used=requests["used"], requests_last_hour=requests["charged_last_hour"])
            result.setdefault("budget_mode", "finite")
    return result


def _budget(db, tables):
    """Project Ledger.request_budget's policy precedence without opening a writable Ledger."""
    result = {}
    try:
        if "owner_handoff" not in tables:
            return result
        owner_columns = {r[1] for r in db.execute("PRAGMA table_info(owner_handoff)")}
        if "receipt_json" not in owner_columns:
            return result
        rows = db.execute("SELECT CASE WHEN json_valid(receipt_json) THEN json_type(receipt_json,'$.request_budget') END,"
                          "CASE WHEN json_valid(receipt_json) THEN json_extract(receipt_json,'$.request_budget') END "
                          "FROM owner_handoff").fetchmany(2)
        if len(rows) != 1:
            return result
        receipt_type, receipt_budget = rows[0]
        valid_receipt = receipt_type == "null" or (
            receipt_type == "integer" and type(receipt_budget) is int and receipt_budget > 0)
        if valid_receipt and "attempts" in tables and "outcome" in {
                r[1] for r in db.execute("PRAGMA table_info(attempts)")}:
            result["attempts_used"] = db.execute(
                "SELECT COUNT(*) FROM attempts WHERE outcome IS NULL OR outcome!='not_sent'").fetchone()[0]
        unlimited = False
        if "handoff_budget_policies" in tables:
            policy_columns = {r[1] for r in db.execute("PRAGMA table_info(handoff_budget_policies)")}
            if "receipt_sha256" not in owner_columns or not {"receipt_sha256", "mode"} <= policy_columns:
                return result  # An unreadable policy is not proof that a finite cap still applies.
            unlimited = bool(db.execute(
                "SELECT EXISTS(SELECT 1 FROM handoff_budget_policies p JOIN owner_handoff h "
                "ON p.receipt_sha256=h.receipt_sha256 WHERE p.mode='unlimited')").fetchone()[0])
        unlimited = unlimited or receipt_type == "null"
        if not unlimited and not valid_receipt:
            return result
        if unlimited and "attempts_used" not in result and "attempts" in tables and "outcome" in {
                r[1] for r in db.execute("PRAGMA table_info(attempts)")}:
            result["attempts_used"] = db.execute(
                "SELECT COUNT(*) FROM attempts WHERE outcome IS NULL OR outcome!='not_sent'").fetchone()[0]
        if unlimited:
            result.update(request_budget=None, budget_mode="unlimited")
            return result  # Like Ledger, unlimited mode does not depend on extension rows.
        if "handoff_extensions" in tables and "added_budget" in {
                r[1] for r in db.execute("PRAGMA table_info(handoff_extensions)")}:
            invalid, added = db.execute("SELECT COUNT(CASE WHEN typeof(added_budget)!='integer' OR added_budget<=0 THEN 1 END),"
                                        "COALESCE(SUM(added_budget),0) FROM handoff_extensions").fetchone()
            total = rows[0][1] + added if type(added) is int else None
            if invalid == 0 and type(total) is int and 0 < total <= 2**63 - 1:
                result["request_budget"] = total
    except (sqlite3.Error, ValueError, TypeError, OverflowError):
        pass
    return result


def _ledger(path, now, *, production=False):
    """SQLite owns the read transaction and any WAL/SHM housekeeping."""
    try:
        _regular(path)
        # Do not let an existing sidecar redirect SQLite out of the instance.
        # Missing sidecars are normal, including after an interrupted shutdown.
        for suffix in ("-wal", "-shm", "-journal"):
            try:
                _regular(path.with_name(path.name + suffix))
            except FileNotFoundError:
                pass
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.1)) as db:
            return _sql_metrics(db, now, production=production)
    except (OSError, sqlite3.Error, ValueError):
        return {}


def _code(value):
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_:-]{0,127}", value):
        return value
    return None


def _date(value):
    if isinstance(value, str):
        try:
            datetime.fromisoformat(value)
            return value
        except ValueError:
            pass
    return None


def _iso(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat(timespec="seconds")


def _integer(value):
    return value if type(value) is int and value >= 0 else None


def _bool(value):
    return value if type(value) is bool else None


def _period(value):
    return value if isinstance(value, str) and re.fullmatch(r"[0-9]{4}(?:-?[0-9]{2}){0,2}", value) else None


def _until(value):
    return value if type(value) in (float, int) and math.isfinite(value) else _date(value)


FIELDS = {
    "status": {"phase": _code, "updated_at": _date, "pid": _integer},
    "block": {"reason": _code, "category": _code, "at": _date, "keepalive_allowed": _bool,
              "dataset": _code, "http_status": _integer},
    "control": {"collect": _bool, "paused": _bool, "stop_all": _bool},
    "dataset_holds": {"reason": _code, "at": _date, "until": _until},
    "new_options": {"count": _integer, "period": _period},
}


def _project(name, items, unavailable):
    def fields(row, prefix):
        if not isinstance(row, dict):
            raise ValueError("invalid state")
        values = {}
        for key, decode in FIELDS[name].items():
            value = decode(row.get(key))
            values[key] = value
            if key not in row or (row[key] is not None and value is None):
                unavailable.add(f"{prefix}.{key}")
        return values

    if name in ("dataset_holds", "new_options"):
        if any(_code(dataset) is None for dataset in items):
            raise ValueError("invalid dataset")
        return {dataset: fields(row, f"{name}.{dataset}") for dataset, row in items.items()}
    return fields(items, name)


def _instance_directory(instance: Path, province: str, *, production=False) -> Path | None:
    """Allow a mounted instance, but never follow it into a private or other province's tree."""
    from .province_registry import PROVINCE_GATES

    registered = PROVINCE_GATES.get(province) if production else None
    provinces = {"anhui", "liaoning", "shanxi", "shaanxi", "jibei",
                 *(entry.instance_directory for entry in PROVINCE_GATES.values())}
    if province not in {"anhui", "liaoning", "shanxi"} and registered is None:
        return None

    def permitted(path):
        parts = path.parts
        if parts[:3] in (("/", "private", "var"), ("/", "private", "tmp")):  # macOS /var and /tmp
            parts = parts[3:]
        private = {".ssh", ".config", "private", "reporting-private", "browser", "browser-profile",
                   "user data", "profile", "profiles", "cookie", "cookies", "token", "tokens",
                   "secret", "secrets", "original", "credentials"}
        for part in parts:
            name = part.casefold()
            if name in private or (provinces - {province}).intersection(re.split(r"[^a-z0-9]+", name)):
                return False
        return True

    try:
        linked = instance.is_symlink()
        if linked and not permitted(instance.readlink()):
            return None
        resolved = instance.resolve(strict=True)
        # PMOS_DATA names an operator-selected directory. An ordinary instance
        # is valid even under a mount named, for example, "shared-config".
        if linked and not permitted(resolved):
            return None
        if registered and resolved.name.casefold() in provinces - {registered.instance_directory}:
            return None
        return resolved if resolved.is_dir() else None
    except (OSError, RuntimeError):
        return None


def health(instance: Path, province: str, unit_state: str | None = None, *, now=None, production=False):
    now = time.time() if now is None else now
    unavailable = set()
    instance = _instance_directory(instance, province, production=production)
    exists = instance is not None
    result = {"schema": "pmos-health/1", "province": province, "generated_at": _iso(now),
              "code_root": str(REPO), "release": None, "instance_exists": exists,
              "unit_state": unit_state, "conditions": None}
    try:
        release = _read(REPO / "RELEASE.json")
        if re.fullmatch(r"[a-f0-9]{7,64}", str(release.get("commit"))):
            result["release"] = {"commit": release["commit"], "built_at": _date(release.get("built_at"))}
        else:
            unavailable.add("release")
    except FileNotFoundError:
        pass  # ordinary checkout instead of a deployed probe
    except (OSError, ValueError):
        unavailable.add("release")

    states = {}
    invalid_state = False
    state_dir = instance / "state" if exists else None
    usable = state_dir is not None and not state_dir.is_symlink() and state_dir.is_dir()
    for name in FIELDS:
        try:
            if not usable:
                raise OSError("no state directory")
            states[name] = _project(name, _read(state_dir / (name + ".json")), unavailable)
        except FileNotFoundError:
            # These files are normally absent when nothing is blocked/held/new.
            if name in ("block", "dataset_holds", "new_options"):
                states[name] = None if name == "block" else {}
            else:
                unavailable.add(name)
        except (OSError, ValueError):
            invalid_state = True
            unavailable.add(name)

    result["control"] = states.get("control")
    result["block"] = states.get("block")
    for name in ("dataset_holds", "new_options"):
        items = states.get(name)
        result[name] = [{"dataset": k, **v} for k, v in items.items()] if items is not None else None
    status = states.get("status", {})
    for key, field in (("phase", "phase"), ("updated_at", "status_updated_at"), ("pid", "worker_pid")):
        result[field] = status.get(key)
        unavailable.discard("status." + key)
        if result[field] is None:
            unavailable.add(field)
    unavailable.discard("status")

    metrics = _ledger(instance / "ledger.sqlite3", now, production=production) if exists else {}
    fields = (*METRICS, "tasks", "request_budget", "budget_mode", "attempts_used")
    if production:
        fields += ("business_requests", "site_retry")
    for field in fields:
        value = metrics.get(field)
        if field not in metrics:
            unavailable.add(field)
        elif field in ("last_answer_at", "last_keepalive_at", "last_watch_at") and value is not None:
            try:
                value = _iso(value)
            except (OSError, ValueError, TypeError, OverflowError):
                unavailable.add(field)
                metrics.pop(field)
                value = None
        result[field] = value
    try:
        if not exists:
            raise FileNotFoundError
        usage = shutil.disk_usage(instance)
        result.update(disk_free_bytes=usage.free, disk_total_bytes=usage.total)
    except OSError:
        result.update(disk_free_bytes=None, disk_total_bytes=None)
        unavailable.update(("disk_free_bytes", "disk_total_bytes"))

    if unit_state is not None:
        control = states.get("control") or {}
        block = states.get("block")
        needs_answer = monitor.watches_progress(control, block, unit_state)
        if usable and not invalid_state and (not needs_answer or "last_answer_at" in metrics):
            result["conditions"] = monitor.conditions_from_snapshot(
                control, status, block, states["dataset_holds"], states["new_options"],
                metrics.get("last_answer_at"), unit_state, now)
            retry = result.get("site_retry")
            if production and retry and not (block or control.get("stop_all")):
                result["conditions"].pop("stalled", None)
                key = "site_retry_exhausted" if retry["exhausted"] else "site_retry_backoff"
                result["conditions"][key] = "站点不可达，退避次数已达上限。" if retry["exhausted"] else "站点不可达，等待自动重试。"
        if result["conditions"] is None:
            unavailable.add("conditions")
    result["unavailable"] = sorted(unavailable)
    return result
