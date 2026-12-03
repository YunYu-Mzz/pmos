"""One approved recollection of an already settled production period."""
from contextlib import closing
from copy import copy
from dataclasses import replace
from datetime import datetime, time, timedelta
import hashlib
import json
from pathlib import Path
import re
from time import time as epoch

from . import paging, periods
from .archive import Archive
from .contracts import canonical, period_matches
from .engine import Engine, collection_page_scope, task_identity
from .faults import Fault
from .ledger import EARLY_RECHECK_OPERATION as EARLY_PURPOSE, Ledger, validate_ledger_path
from .platform import SUCCESS_STATUS
from .production_handoff import ensure_receipt, validate_scope
from .province_registry import PRODUCTION_PROVINCES, registration
from .state import StateStore

PURPOSE = "settled_period_recollection"
REASONS = ("request_fixed", "period_incomplete")
RECOLLECTIONS = """
CREATE TABLE IF NOT EXISTS production_settled_recollections(
    source_attempt_id INTEGER PRIMARY KEY REFERENCES attempts(id),
    dataset TEXT NOT NULL, period TEXT NOT NULL, scope TEXT NOT NULL,
    source_attempts_json TEXT NOT NULL, paginated INTEGER NOT NULL,
    original_status TEXT NOT NULL, original_reason TEXT, original_sha256 TEXT,
    reason TEXT NOT NULL CHECK(reason IN ('request_fixed','period_incomplete')),
    approval TEXT NOT NULL, authorized_at REAL NOT NULL,
    superseded_at REAL, replacement_status TEXT, replacement_sha256 TEXT,
    UNIQUE(dataset,period,scope))
"""
DISPATCHES = """
CREATE TABLE IF NOT EXISTS production_settled_recollection_attempts(
    identity_key TEXT PRIMARY KEY,
    source_attempt_id INTEGER NOT NULL REFERENCES production_settled_recollections(source_attempt_id),
    attempt_scope TEXT NOT NULL, attempt_id INTEGER NOT NULL UNIQUE REFERENCES attempts(id),
    UNIQUE(source_attempt_id,attempt_scope))
"""


def plan_for(ledger, dataset, period, scope):
    if not ledger._table_exists("production_settled_recollections"):
        return None
    plan = ledger.db.execute(
        "SELECT r.* FROM production_settled_recollections r JOIN tasks t USING(dataset,period,scope) "
        "WHERE (r.dataset,r.period,r.scope)=(?,?,?) AND t.status='pending' AND r.superseded_at IS NULL",
        (dataset, period, scope)).fetchone()
    return None if plan is not None and early_info(ledger, plan["source_attempt_id"]) else plan


def early_info(ledger, source):
    if ledger._table_exists("production_early_rechecks"):
        return ledger.db.execute("SELECT * FROM production_early_rechecks WHERE source_attempt_id=?", (source,)).fetchone()
    return None


def original_task_matches(task, plan, early):
    return task is not None and (task["status"], task["reason"], task["artifact_sha256"], task["updated_at"]) == (
        plan["original_status"], plan["original_reason"], plan["original_sha256"], early["original_updated_at"])


def claimed_attempt(ledger, source, scope):
    return ledger.db.execute(
        "SELECT a.*,r.identity_key FROM production_settled_recollection_attempts r JOIN attempts a ON a.id=r.attempt_id "
        "WHERE r.source_attempt_id=? AND r.attempt_scope=?", (source, scope)).fetchone()


def early_attempt(ledger, attempt):
    if ledger._table_exists("production_early_rechecks"):
        return ledger.db.execute(
            "SELECT 1 FROM production_settled_recollection_attempts r JOIN production_early_rechecks e USING(source_attempt_id) "
            "WHERE r.attempt_id=?", (attempt,)).fetchone() is not None
    return False


def plan_for_quarantined_attempt(ledger, attempt, scope, page):
    if not ledger._table_exists("production_settled_recollection_attempts"):
        return None
    claim = ledger.db.execute("SELECT * FROM production_settled_recollection_attempts WHERE attempt_id=?",
                              (attempt["id"],)).fetchone()
    if claim is None:
        return None
    plan = ledger.db.execute("SELECT * FROM production_settled_recollections WHERE source_attempt_id=?",
                             (claim["source_attempt_id"],)).fetchone()
    if (plan is None or plan["superseded_at"] is not None
            or (plan["dataset"], plan["period"], plan["scope"], bool(plan["paginated"])) !=
               (attempt["dataset"], attempt["period"], scope, page is not None)
            or (claim["identity_key"], claim["attempt_scope"]) != (attempt["identity_key"], attempt["scope"])):
        raise ValueError("quarantined_recollection_mismatch")
    early = early_info(ledger, plan["source_attempt_id"])
    if early is not None:
        if early["status"] not in ("pending", "failed"):
            raise ValueError("quarantined_recollection_mismatch")
        return {**plan, "early_recheck": dict(early)}
    return dict(plan)


def _latest(ledger, dataset, period, scope, key):
    return ledger.db.execute(
        "SELECT a.*,i.identity_key,i.identity_json FROM attempts a LEFT JOIN attempt_identities i ON i.attempt_id=a.id "
        "WHERE a.id IN (SELECT id FROM attempts WHERE (dataset,period,scope)=(?,?,?) "
        "UNION SELECT attempt_id FROM attempt_identities WHERE identity_key=?) "
        "AND a.kind IN ('collect','sample') AND a.outcome!='not_sent' ORDER BY a.id DESC LIMIT 1",
        (dataset, period, scope, key)).fetchone()


def authorize_attempt(ledger, kind, dataset, period, attempt_scope, identity, source, handoff):
    """Called in Ledger.begin, before granting an exception for this exact identity."""
    refused = "settled_recollection_not_authorized"
    if (type(source) is not int or kind != "collect" or identity is None
            or not handoff or handoff["province"] not in PRODUCTION_PROVINCES
            or (identity.province, identity.account_alias, identity.dataset) !=
            (handoff["province"], handoff["account_alias"], dataset)
            or not period_matches(period, identity.period["kind"], identity.document()["period"])):
        raise ValueError(refused)
    plan = ledger.db.execute("SELECT * FROM production_settled_recollections WHERE source_attempt_id=?",
                             (source,)).fetchone() if ledger._table_exists("production_settled_recollections") else None
    if (plan is None or plan["superseded_at"] is not None or (plan["dataset"], plan["period"]) != (dataset, period)
            or (plan["paginated"] and identity.page is None)):
        raise ValueError(refused)
    scope = plan["scope"]
    expected_scope = collection_page_scope(scope, identity.page) if plan["paginated"] else scope
    task = ledger.task(dataset, period, scope)
    early = early_info(ledger, source)
    if early is None:
        if identity.operation != "query" or task is None or task["status"] != "pending":
            raise ValueError(refused)
    else:
        if (identity.operation != EARLY_PURPOSE or not registration(handoff["province"]).production_early_rechecks
                or early["status"] != "pending" or ledger.clock() < early["due_at"]
                or not original_task_matches(task, plan, early) or ledger.consumed_identity(identity.key)):
            raise ValueError(refused)
    if (attempt_scope != expected_scope
            or ledger.db.execute("SELECT 1 FROM production_settled_recollection_attempts "
                                 "WHERE identity_key=? OR (source_attempt_id,attempt_scope)=(?,?)",
                                 (identity.key, source, attempt_scope)).fetchone()):
        raise ValueError(refused)
    query_identity = replace(identity, operation="query") if early is not None else identity
    original = json.loads(plan["source_attempts_json"]).get(attempt_scope)
    if original is None:
        # A larger corrected result may need a page that has never been asked.
        if not plan["paginated"] or ledger.consumed_identity(query_identity.key) or ledger.consumed(dataset, period, attempt_scope):
            raise ValueError(refused)
    else:
        latest = _latest(ledger, dataset, period, attempt_scope, query_identity.key)
        if (query_identity.key != original["identity_key"] or latest is None or latest["id"] != original["attempt"]
                or latest["identity_json"] != canonical(query_identity.document()).decode()
                or ledger.db.execute("SELECT 1 FROM released_attempts WHERE attempt_id=?", (latest["id"],)).fetchone()):
            raise ValueError(refused)


def claim(ledger, source, scope, identity_key, attempt):
    ledger.db.execute("INSERT INTO production_settled_recollection_attempts VALUES(?,?,?,?)",
                      (identity_key, source, scope, attempt))


def record_replacement(ledger, plan):
    # Called in the same transaction as task confirmation. An empty answer
    # replaces the old artifact too, even though ordinary empty tasks have no hash.
    key = plan["dataset"], plan["period"], plan["scope"]
    task = ledger.task(*key)
    sha = task["artifact_sha256"] if task["status"] == "saved" else None
    ledger.db.execute("UPDATE tasks SET artifact_sha256=? WHERE (dataset,period,scope)=(?,?,?)", (sha, *key))
    ledger.db.execute("UPDATE production_settled_recollections SET superseded_at=?, replacement_status=?, "
                      "replacement_sha256=? WHERE source_attempt_id=?",
                      (ledger.clock(), task["status"], sha, plan["source_attempt_id"]))


def _complete_at(spec, period):
    kind = spec.period["kind"]
    if kind not in ("day", "month"):
        raise ValueError("reopen_settled_period_kind_unsupported")
    lag = spec.period.get("lag_days", 0) if kind == "day" else 0
    if type(lag) is not int or lag < 0:
        raise ValueError("reopen_settled_period_lag_invalid")
    end = periods.last_day(kind, period) + timedelta(days=lag + 1)
    return datetime.combine(end, time.min, periods.CHINA).timestamp()


def response_record(archive, dataset, period, attempt, outcome):
    records = [row for row in archive.records(dataset)
               if row["period"] == period and row.get("scope") == f"attempt_{attempt}"]
    if len(records) != 1:
        raise ValueError("settled_recollection_response_missing")
    record = records[0]
    digest = record.get("sha256")
    if (record.get("province") != archive.province or record.get("outcome") != outcome
            or not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None):
        raise ValueError("settled_recollection_response_mismatch")
    path = archive.directory(dataset, period, f"attempt_{attempt}") / (digest + ".json")
    if path.resolve() != path.absolute() or record.get("path") != path.relative_to(archive.root).as_posix():
        raise ValueError("settled_recollection_response_mismatch")
    return record, path


def _source_attempts(ledger, province, handoff, spec, period, scope, task, reason, complete, *, first_only=False):
    pagination = spec.request.get("pagination")
    if pagination:
        sizes = ledger.page_sizes(spec.id, period)
        if len(sizes) > 1:
            raise ValueError("period_page_sizes_mixed")
        spec = Engine._sized(spec, sizes[0] if sizes else None)
        first = paging.first_page(pagination)
        count = 1
        if task["status"] == "saved":
            match = re.fullmatch(r"pages=([1-9][0-9]*),records=[1-9][0-9]*", task["reason"] or "")
            if match is None or (count := int(match[1])) > pagination.get("max_pages", 500):
                raise ValueError("reopen_settled_source_pagination_unproved")
        pages = range(first, first + (1 if first_only else count))
    else:
        pages = (None,)
    originals = {}
    for page in pages:
        identity = task_identity(province.id, handoff["account_alias"], spec, period, scope, page=page)
        slot = collection_page_scope(scope, page) if pagination else scope
        old = _latest(ledger, spec.id, period, slot, identity.key)
        if (old is None or (old["kind"], old["http_status"]) != ("collect", 200)
                or (old["dataset"], old["period"], old["scope"], old["identity_key"]) != (spec.id, period, slot, identity.key)
                or old["identity_json"] != canonical(identity.document()).decode()
                or old["finished_at"] is None or not old["started_at"] <= old["finished_at"] <= task["updated_at"]
                or ledger.db.execute("SELECT 1 FROM released_attempts WHERE attempt_id=?", (old["id"],)).fetchone()):
            raise ValueError("reopen_settled_source_attempt_mismatch")
        expected = "empty" if task["status"] == "empty" else "success"
        if (old["outcome"] != expected or old["business_status"] not in SUCCESS_STATUS):
            accepted = (reason == "period_incomplete" and old["outcome"] == "failed"
                        and ledger._table_exists("production_quarantine_acceptances") and ledger.db.execute(
                            "SELECT 1 FROM production_quarantine_acceptances WHERE attempt_id=? AND outcome=?",
                            (old["id"], task["status"])).fetchone())
            if not accepted:
                raise ValueError("reopen_settled_source_attempt_mismatch")
        if complete is not None:
            # An attempt starts before navigation. Use the latest successful
            # wire start in it so an early navigation cannot make a late target eligible.
            start = ledger.db.execute(
                "SELECT MAX(started_at) FROM production_requests WHERE attempt_id=? AND charged=1 AND outcome='finished' "
                "AND http_status=200 AND started_at>=? AND ended_at<=?", (old["id"], old["started_at"], old["finished_at"])
            ).fetchone()[0]
            if start is None:
                raise ValueError("reopen_settled_source_request_missing")
            if start >= complete:
                raise ValueError("reopen_settled_source_already_complete")
        originals[slot] = {"attempt": old["id"], "identity_key": identity.key}
    return spec, originals


def _verify_empty(province, instance, spec, period, scope, attempt):
    # The validated attempt says empty. Verify its retained bytes too, since
    # an empty field alone does not prove that the decoder saw zero rows.
    from .production import _decode
    from .sampling_decoders import load_decoder
    from .validate import Response, decoded_outcome, evaluate

    root = instance / "responses"
    manifest = root / "manifest.jsonl"
    if manifest.resolve() != manifest or not manifest.is_file():
        raise ValueError("settled_recollection_response_missing")
    archive = Archive(root, province.id)
    record, path = response_record(archive, spec.id, period, attempt, "empty")
    if not path.is_file():
        raise ValueError("settled_recollection_response_missing")
    raw = path.read_bytes()
    if len(raw) != record.get("size") or hashlib.sha256(raw).hexdigest() != record["sha256"]:
        raise ValueError("settled_recollection_response_mismatch")
    try:
        response = Response(200, "application/json", raw)
        outcome = evaluate(spec.response, response)
        parsed = _decode(load_decoder(province.id), spec, period, None, raw, period_bound=True,
                         scope=spec.scope_values(scope))
        outcome = decoded_outcome(response, outcome, parsed)
    except Fault:
        raise ValueError("reopen_settled_source_not_verified_empty") from None
    if outcome.result != "empty" or parsed.empty is not True or parsed.rows:
        raise ValueError("reopen_settled_source_not_verified_empty")
    return record["sha256"]


def _validate(ledger, province, instance, dataset, selected, scope, reason, at):
    from .production import pending_requests

    handoff = ensure_receipt(ledger, province)
    if ledger.unsettled() or pending_requests(ledger):
        raise ValueError("production_unsettled_requires_review")
    if dataset not in handoff["scope"]:
        raise ValueError("dataset_outside_handoff_scope")
    spec = validate_scope(province, [dataset])[dataset]
    if spec.response.get("kind", "json") != "json":
        raise ValueError("reopen_settled_response_kind_unsupported")
    spec.scope_values(scope)
    entries = []
    for period in selected:
        try:
            periods.validate(spec.period["kind"], period, on=datetime.fromtimestamp(at, periods.CHINA).date())
            if ledger._table_exists("production_settled_recollections") and ledger.db.execute(
                    "SELECT 1 FROM production_settled_recollections WHERE (dataset,period,scope)=(?,?,?)",
                    (dataset, period, scope)).fetchone():
                raise ValueError("reopen_settled_already_authorized")
            task = ledger.task(dataset, period, scope)
            if task is None or task["status"] not in ("empty", "saved"):
                raise ValueError("reopen_settled_task_not_settled")
            complete = None
            if reason == "request_fixed":
                if (task["status"], task["reason"]) != ("empty", "verified_empty_response"):
                    raise ValueError("reopen_settled_source_not_verified_empty")
            else:
                complete = _complete_at(spec, period)
                if at < complete:
                    raise ValueError("reopen_settled_period_not_complete")
            sized, sources = _source_attempts(ledger, province, handoff, spec, period, scope, task, reason, complete)
            source = next(iter(sources.values()))
            if reason == "request_fixed":
                source["response_sha256"] = _verify_empty(province, instance, sized, period, scope, source["attempt"])
            entries.append({"dataset": dataset, "period": period, "scope": scope, "source_attempt_id": source["attempt"],
                            "source_attempts": sources, "original_status": task["status"], "original_reason": task["reason"],
                            "original_sha256": task["artifact_sha256"], "paginated": bool(spec.request.get("pagination"))})
        except ValueError as error:
            raise ValueError(f"{error}:{period}") from None
    return entries


def reopen_settled(province, dataset, selected, *, scope="", reason, approval):
    from .browser.observation import province_owner
    from .production_quarantine import _stopped_worker, _unchanged_ledger

    if province.id not in PRODUCTION_PROVINCES or not getattr(province, "production_release", False):
        raise ValueError("production_release_mode_required")
    if not isinstance(approval, str) or not approval.strip():
        raise ValueError("approval_required")
    if reason not in REASONS:
        raise ValueError("reopen_settled_reason_invalid")
    if not selected or len(set(selected)) != len(selected):
        raise ValueError("reopen_settled_periods_invalid")
    instance = Path(province.instance()).resolve()
    path = instance / "ledger.sqlite3"
    if not path.is_file() or path.is_symlink():
        raise ValueError("production_handoff_required")
    validate_ledger_path(path)
    with province_owner(province.id, create=False), _stopped_worker(instance):
        province = copy(province)
        province.extra_scopes = StateStore(instance / "state").read("discovered_options", {}) or {}
        at = epoch()
        args = (province, instance, dataset, selected, scope, reason, at)
        with _unchanged_ledger(path) as ledger:
            entries = _validate(ledger, *args)
        with closing(Ledger(path)) as ledger, ledger.db:
            ledger.db.execute("BEGIN IMMEDIATE")
            if _validate(ledger, *args) != entries:
                raise ValueError("reopen_settled_source_changed")
            ledger.db.execute(RECOLLECTIONS)
            ledger.db.execute(DISPATCHES)
            for entry in entries:
                store_plan(ledger, entry, reason, approval, at)
                ledger.db.execute("UPDATE tasks SET status='pending',reason=?,updated_at=? WHERE (dataset,period,scope)=(?,?,?)",
                                  (PURPOSE, at, dataset, entry["period"], scope))
    return {"reopened": entries, "reason": reason, "authorized_at": at}


def store_plan(ledger, entry, reason, approval, at):
    ledger.db.execute(
        "INSERT INTO production_settled_recollections VALUES(?,?,?,?,?,?,?,?,?,?,?,?,NULL,NULL,NULL)",
        (entry["source_attempt_id"], entry["dataset"], entry["period"], entry["scope"],
         canonical(entry["source_attempts"]).decode(), entry["paginated"], entry["original_status"],
         entry["original_reason"], entry["original_sha256"], reason, approval, at))
