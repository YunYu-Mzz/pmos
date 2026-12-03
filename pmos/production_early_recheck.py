"""Schedule a single verification of a day collected before it was complete."""
from collections import Counter, defaultdict
from contextlib import closing
from copy import copy
from datetime import datetime, time, timedelta
from functools import cache
import hashlib
import json
import re
from zoneinfo import ZoneInfo

from . import periods, production_reopen as reopen
from .engine import collection_page_scope
from .faults import Fault
from .ledger import Ledger, validate_ledger_path
from .production_handoff import ensure_receipt, validate_scope
from .province_registry import registration
from .state import StateStore

SCHEMA = """
CREATE TABLE IF NOT EXISTS production_early_rechecks(
    source_attempt_id INTEGER PRIMARY KEY REFERENCES production_settled_recollections(source_attempt_id),
    original_updated_at REAL NOT NULL, first_target_started_at REAL NOT NULL,
    complete_at REAL NOT NULL, due_at REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','unchanged','replaced','not_sent','failed','unknown')),
    finished_at REAL, result_reason TEXT, checked_sha256 TEXT)
"""
AUTO_APPROVAL = "GATE-29: province registry automatic early day recheck"


def rule(gate, spec):
    if (gate.production_early_rechecks and spec.period["kind"] == "day"
            and spec.request["transport"] == "component" and spec.response.get("kind") == "json"
            and spec.documents is None):
        config = spec.period.get("early_recheck", {})
        if config.get("enabled", True):
            return config
    return None


def complete_at(spec, period):
    lag = spec.period.get("lag_days", 0)
    if type(lag) is not int or lag < 0:
        raise ValueError("early_recheck_lag_invalid")
    next_day = periods.parse("day", period) + timedelta(days=lag + 1)
    return datetime.combine(next_day, time.min, ZoneInfo(spec.period.get("timezone", "Asia/Shanghai"))).timestamp()


def index_requests(ledger):
    if ledger._table_exists("production_requests"):
        ledger.db.execute("CREATE INDEX IF NOT EXISTS production_requests_completed_attempt "
                          "ON production_requests(attempt_id,method,path,started_at) "
                          "WHERE charged=1 AND outcome='finished' AND http_status=200 AND reason IS NULL")


def _target_starts(ledger, *, attempt=None):
    # The gate only admits the bound data request on the dataset path. A
    # navigation call, aborted default, or attempt reservation is not its send.
    return ledger.db.execute(
        "SELECT w.attempt_id,w.method,w.path,MIN(w.started_at) AS started_at FROM production_requests w "
        "JOIN attempts a ON a.id=w.attempt_id WHERE w.charged=1 AND w.outcome='finished' AND w.http_status=200 "
        "AND w.reason IS NULL AND a.kind='collect' AND a.started_at<=w.started_at "
        "AND w.started_at<=w.ended_at AND w.ended_at<=a.finished_at"
        + (" AND w.attempt_id=?" if attempt is not None else "") + " GROUP BY w.attempt_id,w.method,w.path",
        (attempt,) if attempt is not None else ())


def _spooled_hashes(instance):
    manifest = instance / "responses" / "manifest.jsonl"
    if not manifest.is_file() or manifest.resolve() != manifest:
        return {}
    hashes = {}
    with manifest.open(encoding="utf-8") as stream:
        for line in stream:
            if line.strip():
                entry = json.loads(line)
                key = (entry["province"], entry["dataset"], entry["period"], entry.get("scope"), entry.get("outcome"))
                hashes[key] = entry["sha256"] if key not in hashes else None
    return hashes


def _already_planned(ledger, task):
    return ledger._table_exists("production_settled_recollections") and ledger.db.execute(
        "SELECT 1 FROM production_settled_recollections WHERE (dataset,period,scope)=(?,?,?)",
        (task["dataset"], task["period"], task["scope"])).fetchone() is not None


def _entry(ledger, province, handoff, spec, task, config, *, starts=None, hashes=None, result=None, cursor=None):
    period, scope = task["period"], task["scope"]
    if _already_planned(ledger, task):
        return None, "already_planned"
    try:
        complete = complete_at(spec, period)
        paginated = bool(spec.request.get("pagination"))
        _, sources = reopen._source_attempts(ledger, province, handoff, spec, period, scope, task,
                                             "period_incomplete", None, first_only=True)
        source = next(iter(sources.values()))["attempt"]
        request = spec.request_for_scope(spec.scope_values(scope))
        target = (source, request.get("method", "POST"), request["path"])
        if starts is None:
            starts = {(r[0], r[1], r[2]): r[3] for r in _target_starts(ledger, attempt=source)}
        started = starts.get(target)
        if started is None:
            return None, "source_target_missing"
        if started >= complete:
            return None, "already_complete"
        if paginated and task["status"] == "saved":
            _, sources = reopen._source_attempts(ledger, province, handoff, spec, period, scope, task,
                                                 "period_incomplete", None)
    except (ValueError, Fault, OverflowError):
        return None, "source_attempt_unproved"

    original = task["artifact_sha256"]
    live_pages = {} if cursor is None else {collection_page_scope(scope, p["page"]): p["sha256"] for p in cursor["pages"]}
    for slot, entry in sources.items():
        if task["status"] == "saved" and len(sources) == 1:
            sha = original
        elif task["status"] == "saved" and result is not None:
            sha = live_pages.get(slot)
        elif task["status"] == "empty" and result is not None:
            sha = hashlib.sha256(result.response.body).hexdigest()
        else:
            archived = (province.id, spec.id, period, f"attempt_{entry['attempt']}", task["status"])
            sha = hashes().get(archived)
            if sha is None and task["status"] == "empty" and ledger._table_exists("production_quarantine_acceptances"):
                accepted = ledger.db.execute("SELECT source_sha256 FROM production_quarantine_acceptances "
                                             "WHERE attempt_id=? AND outcome='empty'", (entry["attempt"],)).fetchone()
                sha = accepted[0] if accepted else None
        if not isinstance(sha, str) or re.fullmatch(r"[0-9a-f]{64}", sha) is None:
            return None, "source_original_missing"
        entry["response_sha256"] = sha
    if task["status"] == "saved" and list(sources.values())[-1]["response_sha256"] != original:
        return None, "source_original_mismatch"
    return {"source_attempt_id": source, "dataset": spec.id, "period": period, "scope": scope, "source_attempts": sources,
            "paginated": paginated, "original_status": task["status"], "original_reason": task["reason"],
            "original_sha256": original, "original_updated_at": task["updated_at"], "first_target_started_at": started,
            "complete_at": complete, "due_at": complete + config.get("grace_seconds", 7200)}, None


def _store(ledger, entries, approval):
    ledger.db.execute(reopen.RECOLLECTIONS)
    ledger.db.execute(reopen.DISPATCHES)
    ledger.db.execute(SCHEMA)
    at = ledger.clock()
    for entry in entries:
        reopen.store_plan(ledger, entry, "period_incomplete", approval, at)
        ledger.db.execute("INSERT INTO production_early_rechecks "
                          "(source_attempt_id,original_updated_at,first_target_started_at,complete_at,due_at) VALUES(?,?,?,?,?)",
                          (entry["source_attempt_id"], entry["original_updated_at"], entry["first_target_started_at"],
                           entry["complete_at"], entry["due_at"]))


def register(ledger, province, spec, period, scope, config, result, cursor):
    """Run in the transaction confirming an original day."""
    if not ledger._table_exists("production_requests"):
        return
    task = ledger.task(spec.id, period, scope)
    if task["status"] in ("saved", "empty"):
        entry, _ = _entry(ledger, province, ensure_receipt(ledger, province), spec, task, config, result=result, cursor=cursor)
        if entry is not None:
            _store(ledger, [entry], AUTO_APPROVAL)


def next_task(ledger, spec, *, period=None, scope=None, include_future=False, scoped=None):
    if not ledger._table_exists("production_early_rechecks"):
        return None
    args = [spec.id]
    if not include_future:
        args.append(ledger.clock())
    if period is not None:
        args.extend((period, scope))
    if scoped is not None:
        args.append(scoped)
    rows = ledger.db.execute(
        "SELECT t.*,e.source_attempt_id AS early_recheck_source FROM production_settled_recollections r "
        "JOIN production_early_rechecks e USING(source_attempt_id) JOIN tasks t USING(dataset,period,scope) "
        "WHERE r.dataset=? AND e.status='pending' AND r.superseded_at IS NULL "
        "AND (t.status,t.updated_at)=(r.original_status,e.original_updated_at) "
        "AND t.reason IS r.original_reason AND t.artifact_sha256 IS r.original_sha256"
        + (" AND e.due_at<=?" if not include_future else "")
        + (" AND (t.period,t.scope)=(?,?)" if period is not None else "")
        + (" AND (t.scope<>'')=?" if scoped is not None else "")
        + (" AND NOT EXISTS (SELECT 1 FROM production_option_scope_holds h WHERE (h.dataset,h.scope)=(t.dataset,t.scope))"
           if ledger._table_exists("production_option_scope_holds") else "")
        + " ORDER BY e.due_at,t.period DESC,t.scope", args)
    with closing(rows):
        scopes = spec.scope_index()
        return next((row for row in rows if row["scope"] in scopes), None)


def plan_for(ledger, task):
    plan = ledger.db.execute("SELECT * FROM production_settled_recollections WHERE source_attempt_id=?",
                             (task["early_recheck_source"],)).fetchone()
    return {**plan, "early_recheck": dict(reopen.early_info(ledger, plan["source_attempt_id"]))}


def same_content(plan, result, cursor):
    empty = result.outcome.result == "empty" if cursor is None else not cursor["records"]
    if empty or plan["original_status"] == "empty":
        return empty and plan["original_status"] == "empty"
    original = {slot: item["response_sha256"] for slot, item in json.loads(plan["source_attempts_json"]).items()}
    if cursor is None:
        actual = {plan["scope"]: hashlib.sha256(result.response.body).hexdigest()}
    else:
        actual = {collection_page_scope(plan["scope"], p["page"]): p["sha256"] for p in cursor["pages"]}
    return original == actual


def finish(ledger, plan, status, *, reason=None, sha=None):
    changed = ledger.db.execute("UPDATE production_early_rechecks SET status=?,finished_at=?,result_reason=?,checked_sha256=? "
                                "WHERE source_attempt_id=? AND status IN ('pending','failed')",
                                (status, ledger.clock(), reason, sha, plan["source_attempt_id"]))
    if changed.rowcount != 1:
        raise ValueError("early_recheck_no_longer_open")


def _original_matches(engine, plan):
    dataset, period = plan["dataset"], plan["period"]
    sources = json.loads(plan["source_attempts_json"])
    if not sources or plan["original_status"] not in ("saved", "empty"):
        return False
    if plan["original_status"] == "saved" and list(sources.values())[-1]["response_sha256"] != plan["original_sha256"]:
        return False
    for slot, source in sources.items():
        digest = source["response_sha256"]
        if re.fullmatch(r"[a-f0-9]{64}", digest) is None:
            return False
        if plan["original_status"] == "saved":
            path = engine.archive.directory(dataset, period, slot) / (digest + ".json")
        else:
            attempt = source["attempt"]
            ledger = engine.ledger
            accepted = ledger._table_exists("production_quarantine_acceptances") and ledger.db.execute(
                "SELECT 1 FROM production_quarantine_acceptances WHERE attempt_id=? AND source_sha256=? AND outcome='empty'",
                (attempt, digest)).fetchone()
            archive, extension = (engine.quarantine, ".bin") if accepted else (engine.responses, ".json")
            path = archive.directory(dataset, period, f"attempt_{attempt}") / (digest + extension)
        if not path.is_file() or path.resolve() != path.absolute():
            return False
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                return False
    return True


def retry_refusal(engine, plan, row, identity):
    """Only the in-progress, unspent reservation of this verification may be dropped."""
    ledger, source = engine.ledger, plan["source_attempt_id"]
    checks = reopen.early_info(ledger, source)
    task = ledger.task(plan["dataset"], plan["period"], plan["scope"])
    if (checks is None or checks["status"] != "pending" or (row["dataset"], row["period"]) != (plan["dataset"], plan["period"])
            or not reopen.original_task_matches(task, plan, checks)):
        return "early_recheck_task_changed"
    claims = ledger.db.execute("SELECT attempt_id,attempt_scope,identity_key FROM production_settled_recollection_attempts "
                               "WHERE source_attempt_id=?", (source,)).fetchall()
    if [tuple(claim) for claim in claims] != [(row["id"], row["scope"], identity.key)]:
        return "early_recheck_permission_spent"
    try:
        if _original_matches(engine, plan):
            return None
    except (OSError, ValueError, TypeError, KeyError, RuntimeError):
        pass  # Missing or unreadable original does not authorize another attempt.
    return "early_recheck_original_changed"


def reschedule(ledger, plan, attempt, due_at):
    source = plan["source_attempt_id"]
    # The attempt and navigation budget stay in the audit trail. Only the
    # reservation which never dispatched can make way for the same plan.
    released = ledger.db.execute("DELETE FROM production_settled_recollection_attempts "
                                 "WHERE source_attempt_id=? AND attempt_id=?", (source, attempt))
    queued = ledger.db.execute("UPDATE production_early_rechecks SET due_at=? WHERE source_attempt_id=? AND status='pending'",
                               (due_at, source))
    if released.rowcount != 1 or queued.rowcount != 1:
        raise ValueError("early_recheck_no_longer_open")


def _backfill_plan(ledger, province, instance):
    from .production import pending_requests

    handoff = ensure_receipt(ledger, province)
    if ledger.unsettled() or pending_requests(ledger):
        raise ValueError("production_unsettled_requires_review")
    specs = validate_scope(province, handoff["scope"]) if handoff["scope"] else {}
    registration_for_province = registration(province.id)
    starts = {(r[0], r[1], r[2]): r[3] for r in _target_starts(ledger)}
    hashes = cache(lambda: _spooled_hashes(instance))
    counts, entries = defaultdict(Counter), []
    for dataset in handoff["scope"]:
        spec = specs[dataset]
        config = rule(registration_for_province, spec)
        if config is None:
            continue
        for task in ledger.db.execute("SELECT * FROM tasks WHERE dataset=? AND status IN ('saved','empty') ORDER BY period,scope",
                                      (dataset,)):
            entry, deferred = _entry(ledger, province, handoff, spec, task, config, starts=starts, hashes=hashes)
            counts[dataset][deferred or "new"] += 1
            if entry is not None:
                entries.append(entry)
    return entries, {dataset: dict(count) for dataset, count in counts.items()}


def backfill(province, *, approval=None, dry_run=False):
    from .browser.observation import province_owner
    from .production_quarantine import _stopped_worker, _unchanged_ledger

    if not registration(province.id).production_early_rechecks or not getattr(province, "production_release", False):
        raise ValueError("production_early_rechecks_not_registered")
    if not dry_run and (not isinstance(approval, str) or not approval.strip()):
        raise ValueError("approval_required")
    instance = province.instance().resolve()
    path = instance / "ledger.sqlite3"
    if not path.is_file() or path.is_symlink():
        raise ValueError("production_handoff_required")
    validate_ledger_path(path)
    with province_owner(province.id, create=False), _stopped_worker(instance):
        province = copy(province)
        province.extra_scopes = StateStore(instance / "state").read("discovered_options", {}) or {}
        with _unchanged_ledger(path) as ledger:
            entries, counts = _backfill_plan(ledger, province, instance)
        if entries and not dry_run:
            with closing(Ledger(path)) as ledger, ledger.db:
                ledger.db.execute("BEGIN IMMEDIATE")
                if _backfill_plan(ledger, province, instance) != (entries, counts):
                    raise ValueError("early_recheck_backfill_plan_changed")
                _store(ledger, entries, approval)
    by_period = Counter(entry["period"] for entry in entries)
    return {"province": province.id, "dry_run": dry_run, "eligible": len(entries),
            "registered": 0 if dry_run else len(entries), "by_period": dict(by_period), "datasets": counts}
