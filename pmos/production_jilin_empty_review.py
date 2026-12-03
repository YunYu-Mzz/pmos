"""Close an interrupted empty-period recheck and reserve its verified replay."""

from contextlib import closing

from . import production_jilin_empty_recheck as rechecks
from .contracts import canonical
from .engine import Result, collection_page_scope, task_identity
from .ledger import Ledger
from .production import _jilin_page_requests_unsent, collection_page_result, pending_requests
from .production_handoff import ensure_receipt, validate_scope
from .production_jilin_retained import _formal_page, _manifest_records, _response_manifest_entries, _verify_original
from .production_jilin_review import _incomplete_no_original, _period_requests, _unchanged_ledger
from .validate import Response


MISMATCH = "review_empty_recheck_restart_mismatch"
APPROVED = (435, "JL294", "2026-11-26", "", 52944, 89155, 89631)


def validate_restart(ledger, instance, province, state, attempt, approval):
    handoff = ensure_receipt(ledger, province)
    if (approval != rechecks.APPROVAL or state.blocked() or state.read("page_cursor") is not None
            or pending_requests(ledger) or ledger.unsettled()):
        raise ValueError(MISMATCH)
    recheck, dataset, period, scope, source, failure, hold_attempt = APPROVED
    if attempt != failure:
        raise ValueError(MISMATCH)
    plan = rechecks.active(ledger, dataset, period, scope)
    task = ledger.task(dataset, period, scope)
    hold = (state.read("dataset_holds") or {}).get(dataset) or {}
    if (plan is None or (plan["id"], plan["source_attempt"], plan["approval"]) != (recheck, source, approval)
            or task is None or (task["status"], task["reason"], task["artifact_sha256"]) != ("empty", rechecks.EMPTY_REASON, None)
            or (hold.get("reason"), hold.get("wanted_period"), hold.get("jilin_page_period_review_attempt")) != (
                "unsent:jilin_page_period_requires_review", period, hold_attempt)):
        raise ValueError(MISMATCH)
    spec = validate_scope(province, [dataset])[dataset]
    if not rechecks.eligible(spec):
        raise ValueError(MISMATCH)
    rows = ledger.db.execute(
        "SELECT a.*,p.page,i.identity_key,i.identity_json FROM jilin_empty_recheck_pages p JOIN attempts a ON a.id=p.attempt_id "
        "JOIN attempt_identities i ON i.attempt_id=a.id WHERE p.recheck_id=? ORDER BY a.id", (recheck,),
    ).fetchall()
    if ([row["id"] for row in rows] != [*range(89145, failure), failure, 89156, 89439, hold_attempt]
            or [row["page"] for row in rows] != [*range(1, 11), 11, 11, 11, 11]):
        raise ValueError(MISMATCH)
    pagination = spec.request["pagination"]
    for row in rows:
        page = row["page"]
        identity = task_identity(province.id, handoff["account_alias"], spec, period, scope, page=page)
        if (not rechecks._identified(row, identity) or (row["dataset"], row["period"], row["scope"], row["kind"]) != (
                dataset, period, collection_page_scope(scope, page), "collect") or row["finished_at"] is None
                or not plan["started_at"] <= row["started_at"] <= row["finished_at"]):
            raise ValueError(MISMATCH)
    failed, *unsent = rows[10:]
    if ((failed["outcome"], failed["reason"], failed["http_status"], failed["business_status"]) != (
            "not_sent", "production_site_unavailable", None, None) or any(
            (row["outcome"], row["reason"], row["http_status"], row["business_status"]) != (
                "not_sent", "jilin_page_period_requires_review", None, None)
            or not _jilin_page_requests_unsent(ledger, row["id"], spec.request["path"]) for row in unsent)):
        raise ValueError(MISMATCH)
    wire = ledger.db.execute(
        "SELECT method,path,outcome,reason,charged,http_status FROM production_requests WHERE attempt_id=? AND outcome='unavailable'",
        (attempt,),
    ).fetchall()
    if [tuple(row) for row in wire] != [("POST", spec.request["path"], "unavailable", "empty_response", 0, None)]:
        raise ValueError(MISMATCH)
    _period_requests(ledger, instance, {row["id"]: row for row in rows[10:]}, hold_attempt)
    _incomplete_no_original(ledger, instance, failed, scope, 11)
    first_identity = task_identity(province.id, handoff["account_alias"], spec, period, scope, page=1)
    original_empty = ledger.db.execute(
        "SELECT a.*,i.identity_key,i.identity_json FROM attempts a JOIN attempt_identities i ON i.attempt_id=a.id WHERE a.id=?",
        (source,),
    ).fetchone()
    if (not rechecks._identified(original_empty, first_identity) or not rechecks._answered(original_empty)
            or original_empty["outcome"] != "empty"):
        raise ValueError(MISMATCH)
    prefix = []
    root = instance / "original"
    originals = {}
    for record in _manifest_records(root):
        if (record.get("dataset"), record.get("period")) == (dataset, period):
            originals.setdefault(record.get("scope"), []).append(record)
    responses = _response_manifest_entries(instance, rows[:10])
    cursor = {}
    for row in rows[:10]:
        page = row["page"]
        identity = task_identity(province.id, handoff["account_alias"], spec, period, scope, page=page)
        candidates = originals.get(row["scope"], [])
        if not rechecks._answered(row) or row["outcome"] != "success" or len(candidates) != 1:
            raise ValueError(MISMATCH)
        record, = candidates
        raw = _verify_original(root, record, identity, row["scope"])
        reply = _formal_page(ledger, instance, identity, period, scope, response_entries=responses, attempt=row)
        cursor["page"] = page
        if (raw != reply[0] or record.get("records") != pagination["page_size"] or collection_page_result(
                Result(None, Response(200, "application/json", raw)), pagination, cursor) != (pagination["page_size"], False)):
            raise ValueError(MISMATCH)
        prefix.append({"page": page, "attempt": row["id"], "identity_key": identity.key, "sha256": record["sha256"],
                       "records": record["records"]})
    return {"attempt": attempt, "decision": rechecks.RESTART, "previous_recheck": recheck,
            "dataset": dataset, "period": period, "scope": scope, "source_attempt": source, "next_page": 1,
            "prefix": prefix, "terminal_attempts": [row["id"] for row in rows[10:]], "failure": "empty_response", "charged": 0}


def restart_empty_recheck(path, instance, province, state, attempt, approval, record):
    with _unchanged_ledger(path) as ledger:
        entry = validate_restart(ledger, instance, province, state, attempt, approval)
    with closing(Ledger(path)) as ledger, ledger.db:
        ledger.db.execute("BEGIN IMMEDIATE")
        if validate_restart(ledger, instance, province, state, attempt, approval) != entry:
            raise ValueError("review_attempt_changed")
        ledger.db.execute("CREATE TABLE IF NOT EXISTS jilin_empty_recheck_restarts("
                          "recheck_id INTEGER PRIMARY KEY, previous_id INTEGER NOT NULL UNIQUE, entry_json TEXT NOT NULL)")
        record()
        previous = entry["previous_recheck"]
        rechecks.review(ledger, previous, "jilin_empty_recheck_interrupted")
        new = ledger.db.execute(
            "INSERT INTO jilin_empty_rechecks(dataset,period,scope,round,source_attempt,approval,started_at,status) "
            "VALUES(?,?,?,?,?,?,?,'active')", (entry["dataset"], entry["period"], entry["scope"], f"review-{previous}",
                                               entry["source_attempt"], approval, ledger.clock()),
        ).lastrowid
        entry["recheck"] = new
        ledger.db.execute("INSERT INTO jilin_empty_recheck_restarts VALUES(?,?,?)", (new, previous, canonical(entry).decode()))
    state.event("jilin_empty_recheck_restarted", approval=approval, **entry)
    return {"reviewed": entry, "recheck_status": "active"}
