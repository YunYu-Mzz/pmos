"""Reopen a settled Jilin recollection without rewriting earlier rounds."""

from contextlib import closing
from datetime import datetime
import hashlib
import json

from . import paging, production_jilin_list_retry as list_retry, production_recheck as rechecks
from .contracts import canonical
from .engine import Engine, Result, collection_page_scope, task_identity
from .ledger import Ledger
from .periods import CHINA, parse, today
from .production import _jilin_page_requests_unsent, collection_page_result, pending_requests
from .production_handoff import ensure_receipt, validate_scope
from .production_jilin_recollect import (PURPOSE, REOPEN, REOPEN_SCHEMA, _prove_incomplete_target, baseline_page, reopen_evidence,
                                        request_fingerprint, retry_receipt)
from .production_jilin_service_unavailable import RELEASED, SITE_SERVICE_UNAVAILABLE
from .production_jilin_retained import _formal_page, _manifest_records, _response_manifest_entries, _verify_original
from .production_jilin_review import (
    AUTH_REQUEST, DAY_RECOLLECT, ISOLATE_RECOLLECTION, PAGE_PERIOD_REVIEW_REASONS, RECOLLECTION_ISOLATION,
    RATE_LIMIT_REQUEST, REOPEN_ISOLATIONS, REVIEWED_RECOLLECTION_5030, UNKNOWN_REQUEST,
    _attempt_facts, _companion_receipt, _day_recollect_receipt, _incomplete_no_original,
    _jsonl, _period_prefix, _period_requests, _reviewed_request, _unchanged_ledger,
)
from .production_jilin_unknown_evidence import PAGE_VIEW_APPROVAL
from .state import now_iso
from .validate import Response


MISMATCH = "review_recollection_reopen_mismatch"
RESUME_SERVICE_FAILED = "resume-recollection-service-unavailable"
SERVICE_REVIEWS = "jilin_recollection_service_reviews"


def restore_service_prefix(ledger, plan, cursor):
    if not ledger._table_exists(SERVICE_REVIEWS):
        return
    source = plan["source_attempt_id"]
    review = ledger.db.execute(f"SELECT * FROM {SERVICE_REVIEWS} WHERE source_attempt_id=?", (source,)).fetchone()
    if review is None or reopen_evidence(ledger, plan) is not None:
        return
    entry = json.loads(review["entry_json"])
    rows = ledger.db.execute(
        "SELECT page,received_sha256,records,reported_total FROM jilin_day_recollection_attempts "
        "WHERE source_attempt_id=? AND comparison IS NOT NULL ORDER BY page", (source,),
    ).fetchall()
    prefix = rows[:entry["verified_prefix_pages"]]
    pages = [{"page": row["page"], "sha256": row["received_sha256"], "records": row["records"]} for row in prefix]
    if (review["approval"] != PAGE_VIEW_APPROVAL or entry["decision"] != RESUME_SERVICE_FAILED
            or entry["plan_sha256"] != hashlib.sha256(plan["entry_json"].encode()).hexdigest()
            or entry["prefix_sha256"] != hashlib.sha256(canonical(pages)).hexdigest()
            or cursor["page_size"] != entry["page_size"] or [row["page"] for row in prefix] != list(range(1, entry["next_page"]))
            or any((row["records"], row["reported_total"]) != (entry["page_size"], entry["reported_total"]) for row in prefix)
            or sum(row["records"] for row in prefix) != entry["records_saved"]):
        raise ValueError(MISMATCH)
    cursor.update(page=entry["next_page"], records=entry["records_saved"], reported_total=entry["reported_total"], pages=pages)


def _isolation(ledger, instance, state, plan, spec, last, failed, compared, reason, plan_sha, *, service_failed=False):
    attempt, page = last["id"], last["page"]
    incident = last["reason"]
    if reason == RECOLLECTION_ISOLATION and (last["outcome"], incident) in (
            ("failed", AUTH_REQUEST), ("unknown", UNKNOWN_REQUEST)):
        from .production_jilin_review import _incomplete_receipt

        auth = incident == AUTH_REQUEST
        receipt = (_companion_receipt if auth else _incomplete_receipt)(ledger, attempt)
        if receipt is None or receipt["approval"] != PAGE_VIEW_APPROVAL or len(failed) != 1:
            raise ValueError(MISMATCH)
        target, _ = _reviewed_request(ledger, instance, last, spec, auth=auth, first_page=page == 1)
        saved = json.loads(receipt["entry_json"])
        expected = {"decision": ISOLATE_RECOLLECTION, "block_reason": incident, "plan_sha256": plan_sha,
                    "identity_key": last["identity_key"], "no_original": True, "verified_prefix_pages": len(compared),
                    "attempt_scope": last["scope"], "reviewed_attempt": _attempt_facts(last),
                    "target" if auth else "incomplete_target": target,
                    "previous_sha256": last["previous_sha256"]}
        phase = "recollection_plan_isolated"
    elif ((last["outcome"], last["http_status"], last["business_status"]) == ("not_sent", None, None)
          and PAGE_PERIOD_REVIEW_REASONS.get(last["reason"]) == reason and page > 1
          and _jilin_page_requests_unsent(ledger, attempt, spec.request["path"])):
        if len(failed) > 2:
            raise ValueError(MISMATCH)
        if len(failed) == 2:
            prior = failed[0]
            if not ledger._table_exists("jilin_unknown_attempt_reviews") or not retry_receipt(ledger.db, plan, prior, last["scope"]):
                raise ValueError(MISMATCH)
            _incomplete_no_original(ledger, instance, prior, plan["scope"], page, retained_sha=prior["previous_sha256"])
        saved = None
        expected = {"category": "local", "pages_saved": len(compared), "records_saved": sum(row["records"] for row in compared)}
        phase = "item_isolated"
    elif (service_failed and reason == RECOLLECTION_ISOLATION and len(failed) == 1
          and (attempt, plan["dataset"], plan["period"], page, plan["source_attempt_id"]) == REVIEWED_RECOLLECTION_5030
          and (last["outcome"], incident) == ("failed", RATE_LIMIT_REQUEST)):
        receipt = _companion_receipt(ledger, attempt)
        if receipt is None or receipt["approval"] != PAGE_VIEW_APPROVAL:
            raise ValueError(MISMATCH)
        target, _ = _reviewed_request(ledger, instance, last, spec, rate_limit=True, reviewed_5030=True)
        saved = json.loads(receipt["entry_json"])
        expected = {"decision": ISOLATE_RECOLLECTION, "block_reason": incident, "plan_sha256": plan_sha,
                    "identity_key": last["identity_key"], "no_original": True, "verified_prefix_pages": len(compared),
                    "attempt_scope": last["scope"], "reviewed_attempt": _attempt_facts(last), "target": target,
                    "previous_sha256": last["previous_sha256"]}
        if not any(event.get("phase") == "block_acknowledged" and event.get("reason") == incident
                   and event.get("approval") == PAGE_VIEW_APPROVAL and event["at"] >= saved["at"]
                   for _, event in _jsonl(state.root / "events.jsonl")):
            raise ValueError(MISMATCH)
        phase = "recollection_plan_isolated"
    else:
        raise ValueError(MISMATCH)
    expected.update(attempt=attempt, dataset=plan["dataset"], period=plan["period"], scope=plan["scope"], reason=reason,
                    next_page=page, recollection_source_attempt_id=plan["source_attempt_id"])
    events = [event for _, event in _jsonl(state.root / "events.jsonl") if event.get("phase") == phase
              and event.get("attempt") == attempt and event.get("recollection_source_attempt_id") == plan["source_attempt_id"]]
    if len(events) != 1 or any(events[0].get(key) != value for key, value in expected.items()):
        raise ValueError(MISMATCH)
    moment = datetime.fromisoformat(events[0]["at"])
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=CHINA)
    if (abs(moment.timestamp() - plan["finished_at"]) >= 2 or saved is not None
            and (events[0] != {"phase": phase, "approval": PAGE_VIEW_APPROVAL, **saved}
                 or any(saved.get(key) != value for key, value in expected.items()))):
        raise ValueError(MISMATCH)
    _incomplete_no_original(ledger, instance, last, plan["scope"], page, retained_sha=last["previous_sha256"])


def _previous_round(ledger, instance, plan, spec, handoff, rows, entry, prior, total):
    dataset, period, scope = (plan[key] for key in ("dataset", "period", "scope"))
    last = rows[-1]
    compared, failed = [], []
    saved = {}
    root = instance / "original"
    current = {row["id"]: row for row in rows if row["comparison"] in ("new", "changed")}
    responses = _response_manifest_entries(instance, current.values())
    if current:
        for record in _manifest_records(root):
            attempt = record.get("recollection_attempt_id")
            if attempt in current:
                if attempt in saved:
                    raise ValueError(MISMATCH)
                saved[attempt] = record
    cursor = {"reported_total": total}
    released = {row[0] for row in ledger.db.execute(
        f"SELECT attempt_id FROM jilin_day_recollection_attempts WHERE source_attempt_id=? AND attempt_id IN ({RELEASED})",
        (plan["source_attempt_id"], PAGE_VIEW_APPROVAL))}
    for row in rows:
        number = row["page"]
        identity = task_identity("jilin", handoff["account_alias"], spec, period, scope, page=number)
        baseline = baseline_page(entry, prior, number)
        previous = baseline["sha256"] if baseline else None
        if (row["scope"], row["identity_key"], row["identity_json"], row["previous_sha256"]) != (
                collection_page_scope(scope, number), identity.key, canonical(identity.document()).decode(), previous):
            raise ValueError(MISMATCH)
        if row["id"] in released and number == len(compared) + 1 and row["id"] != last["id"]:
            if any(row[key] is not None for key in ("received_sha256", "comparison", "records", "reported_total")):
                raise ValueError(MISMATCH)
            continue
        if row["outcome"] == "unknown" and list_retry.resolved(ledger.db, row["id"]) is not None:
            successor = list_retry.authorized_target(ledger.db, row["id"])["retry_attempt"]
            if not any(candidate["id"] == successor and candidate["page"] == number for candidate in rows):
                raise ValueError(MISMATCH)
            continue
        if row["comparison"] in ("same", "new", "changed") and not failed and row["id"] != last["id"]:
            digest = row["received_sha256"]
            verdict = ("same" if digest == previous else "changed") if previous else "new"
            wire = ledger.db.execute("SELECT method,path,outcome,charged,http_status,reason,started_at,ended_at "
                                     "FROM production_requests WHERE attempt_id=?", (row["id"],)).fetchall()
            target = [item for item in wire if (item["method"], item["path"]) == (spec.request["method"], spec.request["path"])
                      and item["charged"]]
            if ((number, row["outcome"], row["http_status"], row["records"], row["reported_total"], row["comparison"]) != (
                    len(compared) + 1, "success", 200, entry["page_size"], total, verdict)
                    or len(target) != 1 or tuple(target[0])[2:6] != ("finished", 1, 200, None)
                    or any(item["outcome"] not in ("finished", "not_sent") or item["ended_at"] is None
                           or not row["started_at"] <= item["started_at"] <= item["ended_at"] <= row["finished_at"] for item in wire)):
                raise ValueError(MISMATCH)
            if verdict != "same":
                record = saved.get(row["id"], {})
                if (record.get("page"), record.get("records"), record.get("recollection_source_attempt_id"),
                        record.get("comparison"), record.get("previous_sha256")) != (
                        number, row["records"], plan["source_attempt_id"], verdict, previous):
                    raise ValueError(MISMATCH)
                raw = _verify_original(root, record, identity, row["scope"], digest=digest)
                formal = _formal_page(ledger, instance, identity, period, scope, response_entries=responses, attempt=row)
                cursor["page"] = number
                if formal[0] != raw or collection_page_result(Result(None, Response(200, "application/json", raw)),
                                                               spec.request["pagination"], cursor) != (row["records"], False):
                    raise ValueError(MISMATCH)
            compared.append(row)
        elif number == last["page"] and all(row[key] is None for key in ("received_sha256", "comparison", "records", "reported_total")):
            failed.append(row)
        else:
            raise ValueError(MISMATCH)
    if len(compared) != last["page"] - 1 or not failed:
        raise ValueError(MISMATCH)
    return compared, failed


def validate_recollection_reopen(ledger, instance, province, state, source, approval, *, service_failed=False):
    """Check this isolated day and its evidence without mutating the instance."""
    handoff = ensure_receipt(ledger, province)
    plan = _day_recollect_receipt(ledger, source)
    if (approval != PAGE_VIEW_APPROVAL or plan is None or plan["status"] != "isolated"
            or plan["finished_at"] is None or not plan["approval"].strip()):
        raise ValueError(MISMATCH)
    prior = reopen_evidence(ledger, plan)
    dataset, period, scope = (plan[key] for key in ("dataset", "period", "scope"))
    task = ledger.task(dataset, period, scope)
    cursor = state.read("page_cursor") or {}
    if (scope or dataset not in handoff["scope"] or ledger._is_retired(dataset) or parse("day", period) >= today()
            or dataset in (state.read("dataset_holds") or {}) or state.blocked() is not None
            or (cursor.get("dataset"), cursor.get("period")) == (dataset, period)
            or task is None or task["status"] != "failed" or task["reason"] not in REOPEN_ISOLATIONS
            or task["artifact_sha256"] is not None):
        raise ValueError(MISMATCH)
    spec = validate_scope(province, [dataset])[dataset]
    pagination = spec.request.get("pagination", {})
    if (spec.period["kind"] != "day" or spec.period.get("daily") or spec.scopes or spec.documents is not None
            or spec.response.get("kind", "json") != "json" or not pagination.get("total") or paging.first_page(pagination) != 1
            or not rechecks.has_period_matcher(spec)):
        raise ValueError(MISMATCH)
    entry = json.loads(plan["entry_json"])
    size, next_page = entry.get("page_size"), entry.get("next_page")
    incomplete = entry.get("incomplete_target") is not None and entry.get("target_not_sent") is False
    if (type(size) is not int or size < 1 or ledger.page_sizes(dataset, period) != [size]
            or type(next_page) is not int or not 1 < next_page <= pagination.get("max_pages", 500)
            or not incomplete and (entry.get("target_not_sent") is not True or entry.get("incomplete_target") is not None)
            or any(entry.get(key) is not None for key in (
                "quarantined_member_page", "quarantined_zero_total", "native_page_size", "snapshot_resize"))):
        raise ValueError(MISMATCH)
    spec = Engine._sized(spec, size)
    if tuple(entry.get(key) for key in ("attempt", "dataset", "period", "scope", "decision", "request_fingerprint")) != (
            source, dataset, period, scope, DAY_RECOLLECT, request_fingerprint(spec)):
        raise ValueError(MISMATCH)
    rows = ledger.db.execute(
        "SELECT a.*,i.identity_key,i.identity_json,r.attempt_id,r.source_attempt_id,r.page,r.previous_sha256,r.received_sha256,"
        "r.comparison,r.records,r.reported_total FROM attempts a LEFT JOIN attempt_identities i ON i.attempt_id=a.id "
        "LEFT JOIN jilin_day_recollection_attempts r ON r.attempt_id=a.id "
        "WHERE (a.id>? AND (a.dataset,a.period)=(?,?)) OR r.source_attempt_id=? ORDER BY a.id",
        (source, dataset, period, source)).fetchall()
    limit = pagination.get("max_pages", 500) if prior or incomplete else next_page - 1
    if not rows or any(row["source_attempt_id"] != source or (row["dataset"], row["period"], row["kind"]) != (dataset, period, "collect")
                       or not isinstance(row["page"], int) or not 1 <= row["page"] <= limit or row["id"] <= source
                       or row["finished_at"] is None or not row["started_at"] <= row["finished_at"] <= plan["finished_at"]
                       for row in rows):
        raise ValueError(MISMATCH)
    source_row = ledger.db.execute("SELECT * FROM attempts WHERE id=?", (source,)).fetchone()
    if (source_row is None or (source_row["dataset"], source_row["period"], source_row["scope"], source_row["outcome"]) != (
            dataset, period, collection_page_scope(scope, next_page), "unknown" if incomplete else "not_sent") or ledger.db.execute(
                "SELECT 1 FROM released_attempts WHERE attempt_id IN (SELECT attempt_id FROM jilin_day_recollection_attempts "
                f"WHERE source_attempt_id=? AND attempt_id NOT IN ({RELEASED})) OR attempt_id=?",
                (source, PAGE_VIEW_APPROVAL, source)).fetchone()):
        raise ValueError(MISMATCH)
    if incomplete:
        identity = task_identity(province.id, handoff["account_alias"], spec, period, scope, page=next_page)
        _prove_incomplete_target(ledger, entry, source, source_row["scope"], identity.key, reopened={row["id"] for row in rows})
    else:
        source_proof = _period_requests(ledger, instance, {source: source_row}, source)
        if any(entry.get(key) != value for key, value in source_proof.items()):
            raise ValueError(MISMATCH)
    floor = prior["isolated_attempt"] if prior else source
    current = [row for row in rows if row["id"] > floor]
    if not current or prior and [row["id"] for row in rows if row["id"] <= floor] != prior.get("isolated_attempts"):
        raise ValueError(MISMATCH)
    prefix, total = _period_prefix(ledger, instance, province.id, handoff["account_alias"], spec, period, scope, next_page,
                                   include_identities=True, before_attempt=source, prior_recollections=bool(prior or incomplete))
    if (prefix, total) != (entry.get("saved_pages"), entry.get("reported_total")):
        raise ValueError(MISMATCH)
    compared, failed = _previous_round(ledger, instance, plan, spec, handoff, current, entry, prior, total)
    plan_sha = hashlib.sha256(plan["entry_json"].encode()).hexdigest()
    if service_failed and (prior is not None or (rows[-1]["id"], dataset, period, rows[-1]["page"], source) != REVIEWED_RECOLLECTION_5030):
        raise ValueError(MISMATCH)
    _isolation(ledger, instance, state, plan, spec, rows[-1], failed, compared, task["reason"], plan_sha,
               service_failed=service_failed)
    if service_failed:
        pages = [{"page": row["page"], "sha256": row["received_sha256"], "records": row["records"]} for row in compared]
        return {"decision": RESUME_SERVICE_FAILED, "attempt": rows[-1]["id"], "recollection_source_attempt_id": source,
                "dataset": dataset, "period": period, "scope": scope, "plan_sha256": plan_sha,
                "outcome": "failed", "reason": SITE_SERVICE_UNAVAILABLE, "http_status": 200, "business_status": "5030",
                "next_page": len(compared) + 1, "verified_prefix_pages": len(compared),
                "records_saved": sum(row["records"] for row in compared), "prefix_sha256": hashlib.sha256(canonical(pages)).hexdigest(),
                "reported_total": total, "page_size": size}
    tail = (prior or {}).get("retained_tail", [])
    added = [{"page": row["page"], "sha256": row["received_sha256"], "records": row["records"],
              "identity_key": row["identity_key"]} for row in compared if row["page"] > len(prefix) + len(tail)]
    return {"decision": REOPEN, "attempt": source, "dataset": dataset, "period": period, "scope": scope,
            "reason": task["reason"], "isolated_attempt": rows[-1]["id"], "isolated_at": plan["finished_at"], "plan_sha256": plan_sha,
            "isolated_attempts": [row["id"] for row in rows], "saved_prefix_pages": len(prefix),
            "previous_comparisons": len(compared), "next_page": 1, "page_size": size,
            **({"previous_isolated_attempt": floor} if prior else {}),
            **({"retained_tail": [*tail, *added]} if prior or added else {})}


def reopen_recollection_plan(path, instance, province, state, source, approval, record, *, service_failed=False):
    def validate(ledger):
        if state.read("page_cursor") is not None or ledger.unsettled() or pending_requests(ledger):
            raise ValueError(MISMATCH)
        return validate_recollection_reopen(ledger, instance, province, state, source, approval, service_failed=service_failed)

    with _unchanged_ledger(path) as ledger:
        entry = validate(ledger)
    with closing(Ledger(path)) as ledger, ledger.db:
        ledger.db.execute("BEGIN IMMEDIATE")
        if validate(ledger) != entry:
            raise ValueError("review_attempt_changed")
        record()
        entry["at"] = now_iso()
        if service_failed:
            ledger.db.execute(f"CREATE TABLE IF NOT EXISTS {SERVICE_REVIEWS} (attempt_id INTEGER PRIMARY KEY, "
                              "source_attempt_id INTEGER NOT NULL UNIQUE, entry_json TEXT NOT NULL, approval TEXT NOT NULL)")
            ledger.db.execute(f"INSERT INTO {SERVICE_REVIEWS} VALUES(?,?,?,?)",
                              (entry["attempt"], source, canonical(entry).decode(), approval))
            ledger.db.execute("INSERT INTO released_attempts VALUES(?,?,?)", (entry["attempt"], approval, ledger.clock()))
        elif any(row[1] == "isolated_attempt_id" and not row[5]
               for row in ledger.db.execute("PRAGMA table_info(jilin_day_recollection_reopens)")):
            ledger.db.execute("ALTER TABLE jilin_day_recollection_reopens RENAME TO jilin_day_recollection_reopens_legacy")
            ledger.db.execute(REOPEN_SCHEMA)
            ledger.db.execute("INSERT INTO jilin_day_recollection_reopens SELECT * FROM jilin_day_recollection_reopens_legacy")
            ledger.db.execute("DROP TABLE jilin_day_recollection_reopens_legacy")
        if not service_failed:
            ledger.db.execute(REOPEN_SCHEMA)
            ledger.db.execute("INSERT INTO jilin_day_recollection_reopens VALUES(?,?,?,?)",
                              (source, entry["isolated_attempt"], canonical(entry).decode(), approval))
        ledger.db.execute("UPDATE jilin_day_recollections SET status='pending',finished_at=NULL WHERE source_attempt_id=?", (source,))
        ledger.db.execute("UPDATE tasks SET status='pending',reason=?,updated_at=? WHERE (dataset,period,scope)=(?,?,?)",
                          (PURPOSE, ledger.clock(), entry["dataset"], entry["period"], entry["scope"]))
    state.event("recollection_service_failure_reviewed" if service_failed else "recollection_plan_reopened",
                approval=approval, **entry)
    return {"reviewed": entry, "task_status": "pending"}
