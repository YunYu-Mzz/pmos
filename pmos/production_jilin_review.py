"""Offline review of Jilin production attempts with specific, proven outcomes."""

from contextlib import closing
from copy import copy
from datetime import datetime, timedelta
import hashlib
import json
import re

from . import paging, platform, production_recheck as rechecks
from .browser.jilin_navigation import MEMBER_LISTS
from .browser.observation import province_owner
from .contracts import canonical
from .engine import Engine, Result, collection_page_scope, task_identity
from .ledger import Ledger, validate_ledger_path
from .periods import CHINA, today
from .production import (CONSUMED_QUERY, JILIN_MEMBER_LIST_PATH, JILIN_MEMBER_SCOPE_MISSING,
                         JILIN_OPTIONAL_TICKET_MENU, _jilin_page_requests_unsent, collection_page_result, pending_requests)
from .production_handoff import ensure_receipt, validate_scope
from .production_jilin_filter_coverage import RESUME_REFUNDED_PROOF, RESUME_ZERO_TOTAL_PROOF
from .production_jilin_recollect import (REOPEN, REFUNDED_NETWORK_FAILURES, ZERO_TOTAL_FAILURE, ZERO_TOTAL_ISOLATED,
                                         _prove_zero_total_target, reopened_page_attempts, request_fingerprint)
from .production_jilin_retained import _formal_page, _response_manifest_entries, _sample_page, _verify_original
from .production_jilin_timeout_cooldown import (BASE_DAY_LIMIT, COOLDOWN_DECISION, EXTENDED_DAY_LIMIT,
                                                ensure_no_cooldown_requests, fleet_check_receipt,
                                                guard_timeout_cooldown, validate_cooldown)
from .production_jilin_unknown_evidence import (FIRST_PAGE_DECISION, GUARD_UNKNOWN, HELD_CURSOR, HELD_INCOMPLETE, LIST_QUERY,
                                                INTERRUPTED_LIST_RETRY,
                                                LIST_TIMEOUT_DECISION, LIST_TIMEOUT_HOLD,
                                                HELD_FIRST_PAGE, PAGE_VIEW_APPROVAL, PROOF_UNKNOWN, PROOF_UNKNOWN_DECISION,
                                                RECOLLECT_PAGE_TIMEOUT,
                                                 EXPLICIT_GUARD_TIMEOUT_REVIEW,
                                                guard_response_deadline, held_first_page, held_incomplete,
                                                held_proof_unknown, reviewed_page_view)
from .production_quarantine import _original, _require_hold, _stopped_worker, _task_coordinates, _unchanged_ledger
from .state import StateStore, now_iso
from .validate import Response


REVIEWABLE_REASON = "jilin_native_date_picker_missing"
PAGE_CLICK = "/px-common-gateway/px-gateway/GatewayConfig/pageClick"
DEFAULT_NOT_SENT = "production_navigation_default_not_sent"
TICKET_FAILURE = "observation_unexpected_business_status"
PAGE_PERIOD_REASON = "jilin_page_period_requires_review"
PAGE_PERIOD_ISOLATION = "isolated:" + PAGE_PERIOD_REASON
TARGET_NOT_SENT = "production_target_not_sent"
DAY_RECOLLECT = "recollect-day"
ISOLATE_INCOMPLETE = "isolate-incomplete-day"
ISOLATE_RECOLLECTION = "isolate-recollection-plan"
RECOLLECTION_ISOLATION = "isolated:jilin_day_recollect_interrupted"
UNKNOWN_REQUEST = "observation_unknown_request"
AUTH_REQUEST = "observation_business_unauthenticated"
RECOLLECT_AFTER_RELOGIN = "recollect-after-relogin"
RATE_LIMIT_REQUEST = "observation_rate_limited"
RESUME_RATE_LIMIT_PAGE = "resume-rate-limited-page"
REVIEWED_RECOLLECTION_5030 = (89710, "JL254", "2026-04-06", 79, 77201)
RELEASE_UNSENT_MEMBER = "release-unsent-member"
RELEASE_UNSENT_MONTH = "release-unsent-month"
INCOMPLETE_ISOLATION = "isolated:jilin_incomplete_page_response"
UNKNOWN_REVIEW_PHASE = "period_incomplete_isolated"
PAGE_PERIOD_REVIEW_REASONS = {
    PAGE_PERIOD_REASON: PAGE_PERIOD_ISOLATION,
    TARGET_NOT_SENT: "isolated:" + TARGET_NOT_SENT,
}
REOPEN_ISOLATIONS = frozenset((*PAGE_PERIOD_REVIEW_REASONS.values(), RECOLLECTION_ISOLATION))
REQUEST_EVIDENCE_MISMATCH = "review_request_evidence_mismatch"
REVIEW_RECEIPTS = """
CREATE TABLE IF NOT EXISTS jilin_attempt_reviews(
    attempt_id INTEGER PRIMARY KEY REFERENCES attempts(id),
    entry_json TEXT NOT NULL, approval TEXT NOT NULL)
"""
UNKNOWN_REVIEW_RECEIPTS = """
CREATE TABLE IF NOT EXISTS jilin_unknown_attempt_reviews(
    attempt_id INTEGER PRIMARY KEY REFERENCES attempts(id),
    run TEXT NOT NULL, sequence INTEGER NOT NULL, entry_json TEXT NOT NULL, approval TEXT NOT NULL,
    UNIQUE(run,sequence), FOREIGN KEY(run,sequence) REFERENCES production_requests(run,sequence))
"""


def _request_evidence(ledger, attempt, spec):
    rows = ledger.db.execute("SELECT * FROM production_requests WHERE attempt_id=?", (attempt["id"],)).fetchall()
    if len({row["run"] for row in rows}) != 1:
        raise ValueError("review_request_evidence_mismatch")
    navigation = target_not_sent = 0
    path, method = spec.request["path"], spec.request["method"].upper()
    for row in rows:
        if (row["ended_at"] is None or not
                attempt["started_at"] <= row["started_at"] <= row["ended_at"] <= attempt["finished_at"]):
            raise ValueError("review_request_evidence_mismatch")
        fact = (row["outcome"], row["charged"], row["http_status"], row["reason"])
        if (row["path"], row["method"]) == (path, method) and fact == ("not_sent", 0, None, DEFAULT_NOT_SENT):
            target_not_sent += 1
        elif (row["path"], row["method"]) == (PAGE_CLICK, "POST") and fact == ("finished", 1, 200, None):
            navigation += 1
        else:
            raise ValueError("review_request_evidence_mismatch")
    if not target_not_sent or navigation > 1:
        raise ValueError("review_request_evidence_mismatch")
    return navigation, target_not_sent


def _validate(ledger, province, state, attempt_id):
    handoff = ensure_receipt(ledger, province)
    if ledger.unsettled() or pending_requests(ledger):
        raise ValueError("production_unsettled_requires_review")
    attempt = ledger.db.execute(
        "SELECT a.*,i.identity_key,i.identity_json FROM attempts a JOIN attempt_identities i ON i.attempt_id=a.id "
        "WHERE a.id=? AND a.id=(SELECT MAX(id) FROM attempts) "
        "AND a.id NOT IN (SELECT attempt_id FROM released_attempts)", (attempt_id,)).fetchone()
    if attempt is None or (attempt["kind"], attempt["outcome"], attempt["http_status"], attempt["business_status"],
                           attempt["reason"]) != ("collect", "failed", None, None, REVIEWABLE_REASON):
        raise ValueError("latest_reviewable_local_attempt_required")
    if attempt["finished_at"] is None or not attempt["dataset"] or not attempt["period"]:
        raise ValueError("latest_reviewable_local_attempt_required")
    block = state.blocked() or {}
    if (block.get("category"), block.get("reason"), block.get("dataset"), block.get("http_status"),
            block.get("business_status")) != ("local", REVIEWABLE_REASON, attempt["dataset"], None, None):
        raise ValueError("matching_local_block_required")
    if attempt["dataset"] not in handoff["scope"]:
        raise ValueError("dataset_outside_handoff_scope")
    spec = validate_scope(province, [attempt["dataset"]])[attempt["dataset"]]
    sized_spec, scope, _ = _task_coordinates(ledger, province.id, handoff["account_alias"], spec, attempt)
    navigation, target_not_sent = _request_evidence(ledger, attempt, sized_spec)
    return {"dataset": attempt["dataset"], "period": attempt["period"], "scope": scope, "attempt": attempt_id,
            "attempt_scope": attempt["scope"], "decision": "isolated", "category": "local",
            "reason": "isolated:" + REVIEWABLE_REASON, "navigation_requests": navigation,
            "target_not_sent": target_not_sent}


def _jsonl(path, *, missing_ok=False):
    if not path.exists() and not path.is_symlink() and missing_ok:
        return
    if not path.is_file() or path.resolve() != path:
        raise ValueError("review_evidence_path_invalid")
    with path.open(encoding="utf-8") as stream:
        for line_number, line in enumerate(stream, 1):
            try:
                row = json.loads(line)
            except ValueError:
                raise ValueError("review_evidence_invalid_jsonl") from None
            if not line.endswith("\n") or not isinstance(row, dict):
                raise ValueError("review_evidence_invalid_jsonl")
            yield line_number, row


def _proof(ledger, instance, attempt, prior, spec, decision):
    """Bind sent, completed, and aborted events to their official accounting rows."""
    attempts = {row["id"]: row for row in [*prior, attempt]}
    requests = {(row["run"], row["sequence"]): row for attempt_id in attempts
                for row in ledger.db.execute("SELECT * FROM production_requests WHERE attempt_id=?", (attempt_id,))}
    events, stops = {}, []
    current_runs = {row["run"] for row in requests.values() if row["attempt_id"] == attempt["id"]}
    if len(current_runs) != 1:
        raise ValueError(REQUEST_EVIDENCE_MISMATCH)
    run, = current_runs
    for line, event in _jsonl(instance / "evidence/production_requests.jsonl"):
        name = event.get("event")
        owner = event.get("official_attempt_id")
        if name == "observation_stopped" and owner == attempt["id"]:
            stops.append((line, event))
        if name not in ("business_request", "business_response", "business_aborted"):
            continue
        key = (event.get("run"), event.get("sequence"))
        if owner not in attempts and key not in requests:
            continue
        row = requests.get(key)
        pair = events.setdefault(key, {})
        if row is None or row["attempt_id"] != owner or name in pair:
            raise ValueError(REQUEST_EVIDENCE_MISMATCH)
        pair[name] = (line, event)

    target, companions, completed, aborted_after = [], [], [], []
    target_route = (spec.request["method"].upper(), spec.request["path"])
    for key, row in requests.items():
        owner = attempts[row["attempt_id"]]
        if (row["ended_at"] is None or not
                owner["started_at"] <= row["started_at"] <= row["ended_at"] <= owner["finished_at"]):
            raise ValueError(REQUEST_EVIDENCE_MISMATCH)
        pair = events.get(key, {})
        route = (row["method"], row["path"])
        facts = (row["outcome"], row["charged"], row["http_status"], row["reason"])
        if facts[:3] == ("not_sent", 0, None) and set(pair) == {"business_aborted"}:
            line, event = pair["business_aborted"]
            if (event.get("method"), event.get("path"), event.get("outcome"), event.get("reason")) != (
                    *route, "not_sent", row["reason"]):
                raise ValueError(REQUEST_EVIDENCE_MISMATCH)
            if owner["id"] == attempt["id"] and row["reason"] == TICKET_FAILURE:
                aborted_after.append(line)
            continue
        if set(pair) != {"business_request", "business_response"}:
            raise ValueError(REQUEST_EVIDENCE_MISMATCH)
        request_line, request = pair["business_request"]
        response_line, response = pair["business_response"]
        stage = request.get("navigation_stage")
        if (request_line >= response_line or (request.get("method"), request.get("path")) != route
                or response.get("navigation_stage") != stage or response.get("source") != "request_handler"
                or response.get("finish_confirmed") is not True or response.get("response_complete") is not True
                or (response.get("outcome"), 1, response.get("http_status"), response.get("reason")) != facts):
            raise ValueError(REQUEST_EVIDENCE_MISMATCH)
        business = response.get("business_status")
        if facts == ("finished", 1, 200, None) and business in platform.SUCCESS_STATUS:
            if owner["id"] == attempt["id"]:
                completed.append((response_line, row["ended_at"]))
                if route == target_route:
                    target.append((request_line, response_line, row, stage, business))
            elif route == target_route and stage not in ("entry", "section", "leaf", "controls"):
                # An earlier navigation can load a default view at the same URL.
                raise ValueError(REQUEST_EVIDENCE_MISMATCH)
        elif (owner["id"] == attempt["id"] and route == ("POST", JILIN_OPTIONAL_TICKET_MENU)
              and facts == ("stopped", 1, 200, TICKET_FAILURE) and business == "40301"):
            companions.append((request_line, response_line, row, stage))
        else:
            raise ValueError(REQUEST_EVIDENCE_MISMATCH)

    if len(stops) != 1 or len(companions) != 1:
        raise ValueError(REQUEST_EVIDENCE_MISMATCH)
    stop_line, stop = stops[0]
    companion_start, companion_end, companion, stage = companions[0]
    if ((stop.get("run"), stop.get("reason"), stop.get("source"), stop.get("navigation_stage"), stop.get("needs_review"))
            != (run, TICKET_FAILURE, "request_handler", stage, False)
            or not companion_start < stop_line < companion_end
            or any(line >= companion_start or ended > companion["started_at"] for line, ended in completed)
            or any(line <= companion_end for line in aborted_after)):
        raise ValueError(REQUEST_EVIDENCE_MISMATCH)
    proof = {"run": run, "companion_sequence": companion["sequence"], "companion_response_line": companion_end}
    if decision == "recollect" and len(target) == 1 and target[0][3] is None:
        _, line, row, _, business = target[0]
        return {**proof, "target_sequence": row["sequence"], "target_response_line": line, "target_business_status": business}
    if decision == "isolated" and not target:
        return {**proof, "target_not_sent": True}
    raise ValueError(REQUEST_EVIDENCE_MISMATCH)


def _require_no_original(ledger, instance, state, attempt, scope):
    dataset, period = attempt["dataset"], attempt["period"]
    key = attempt["identity_key"]
    cursor = state.read("page_cursor") or {}
    if ((cursor.get("dataset"), cursor.get("period"), cursor.get("scope")) == (dataset, period, scope)
            or ledger.db.execute("SELECT 1 FROM production_sample_pages WHERE identity_key=?", (key,)).fetchone()
            or ledger.db.execute("SELECT 1 FROM file_tombstones WHERE identity_key=?", (key,)).fetchone()
            or (ledger._table_exists("production_quarantine_acceptances") and ledger.db.execute(
                "SELECT 1 FROM production_quarantine_acceptances WHERE attempt_id=?", (attempt["id"],)).fetchone())):
        raise ValueError("review_attempt_has_original")
    # This reviews the first page of a fresh task. A stray file can predate the manifest append.
    for name in ("original", "responses", "quarantine", "samples"):
        root = instance / name
        directory = root / dataset / period
        if (root.resolve() != root or directory.resolve() != directory or
                (directory.exists() and (not directory.is_dir() or any(directory.iterdir())))):
            raise ValueError("review_attempt_has_original")
        for _, row in _jsonl(root / "manifest.jsonl", missing_ok=True):
            if ((row.get("dataset"), row.get("period")) == (dataset, period)
                    or row.get("identity_key") == key
                    or (name != "samples" and attempt["id"] in (row.get("attempt_id"), row.get("source_attempt_id")))):
                raise ValueError("review_attempt_has_original")


def _validate_companion(ledger, instance, province, state, attempt_id, decision):
    handoff = ensure_receipt(ledger, province)
    if ledger.unsettled() or pending_requests(ledger):
        raise ValueError("production_unsettled_requires_review")
    attempt = ledger.db.execute(
        "SELECT a.*,i.identity_key,i.identity_json FROM attempts a JOIN attempt_identities i ON i.attempt_id=a.id "
        "WHERE a.id=?", (attempt_id,)).fetchone()
    expected = ("failed", 200) if decision == "recollect" else ("not_sent", None)
    if (attempt is None or attempt["kind"] != "collect" or attempt["finished_at"] is None
            or not attempt["dataset"] or not attempt["period"] or attempt["business_status"] is not None
            or attempt["reason"] != TICKET_FAILURE or (attempt["outcome"], attempt["http_status"]) != expected):
        raise ValueError("review_ticket_attempt_not_eligible")
    dataset, period = attempt["dataset"], attempt["period"]
    if dataset not in handoff["scope"]:
        raise ValueError("dataset_outside_handoff_scope")
    hold = (state.read("dataset_holds") or {}).get(dataset) or {}
    status, reason = (("quarantined", TICKET_FAILURE) if decision == "recollect"
                      else ("paused", "unsent:" + TICKET_FAILURE))
    if (hold.get("status"), hold.get("reason"), hold.get("until")) != (status, reason, None):
        raise ValueError("review_ticket_hold_mismatch")
    spec = validate_scope(province, [dataset])[dataset]
    spec, scope, _ = _task_coordinates(ledger, province.id, handoff["account_alias"], spec, attempt)
    if ledger.task(dataset, period, scope)["status"] != "pending":
        raise ValueError("pending_task_required")
    prior = []
    for row in ledger.db.execute(
            "SELECT a.*,r.attempt_id AS released FROM attempts a LEFT JOIN attempt_identities i ON i.attempt_id=a.id "
            "LEFT JOIN released_attempts r ON r.attempt_id=a.id WHERE a.kind IN ('collect','sample') "
            "AND (i.identity_key=? OR (a.dataset=? AND a.period=? AND (a.scope=? OR a.scope GLOB ?)))",
            (attempt["identity_key"], dataset, period, scope, (scope + "." if scope else "") + "p[0-9]*")):
        if row["released"] is not None:
            raise ValueError("review_identity_already_released")
        if row["id"] != attempt_id:
            if (row["id"] >= attempt_id or row["finished_at"] is None or row["outcome"] != "not_sent"
                    or row["http_status"] is not None or row["business_status"] is not None):
                raise ValueError("review_identity_has_other_attempts")
            prior.append(row)
    if ledger.db.execute("SELECT 1 FROM legacy_records WHERE identity_key=? AND consumed=1", (attempt["identity_key"],)).fetchone():
        raise ValueError("review_identity_has_other_attempts")
    _require_no_original(ledger, instance, state, attempt, scope)
    proof = _proof(ledger, instance, attempt, prior, spec, decision)
    return {"attempt": attempt_id, "dataset": dataset, "period": period, "scope": scope,
            "attempt_scope": attempt["scope"], "identity_key": attempt["identity_key"], "decision": decision,
            "reason": "recollect:" + reason if decision == "recollect" else "isolated:" + TICKET_FAILURE, **proof}


def _companion_receipt(ledger, attempt):
    if ledger._table_exists("jilin_attempt_reviews"):
        return ledger.db.execute("SELECT * FROM jilin_attempt_reviews WHERE attempt_id=?", (attempt,)).fetchone()


def _period_requests(ledger, instance, attempts, current, *, refunded_current=False):
    """Every sent request must belong to navigation, even if its URL equals the report URL."""
    requests = {(row["run"], row["sequence"]): row for row in ledger.db.execute(
        "SELECT * FROM production_requests WHERE attempt_id IN (" + ",".join("?" for _ in attempts) + ")",
        tuple(attempts))}
    pairs = {key: {} for key in requests}
    for line, event in _jsonl(instance / "evidence/production_requests.jsonl"):
        owner, name = event.get("official_attempt_id"), event.get("event")
        if name not in ("business_request", "business_response", "business_aborted"):
            continue
        key = (event.get("run"), event.get("sequence"))
        row = requests.get(key)
        if owner not in attempts and row is None:
            continue
        if row is None or row["attempt_id"] != owner or name in pairs[key]:
            raise ValueError(REQUEST_EVIDENCE_MISMATCH)
        pairs[key][name] = (line, event)

    count = aborted = 0
    for key, row in requests.items():
        attempt = attempts[row["attempt_id"]]
        if (row["ended_at"] is None or not
                attempt["started_at"] <= row["started_at"] <= row["ended_at"] <= attempt["finished_at"]):
            raise ValueError(REQUEST_EVIDENCE_MISMATCH)
        evidence = pairs[key]
        fact = (row["outcome"], row["charged"], row["http_status"], row["reason"])
        route = (row["method"], row["path"])
        if fact[:3] == ("not_sent", 0, None) and set(evidence) == {"business_aborted"}:
            _, event = evidence["business_aborted"]
            if (event.get("method"), event.get("path"), event.get("outcome"), event.get("reason")) != (
                    *route, "not_sent", row["reason"]):
                raise ValueError(REQUEST_EVIDENCE_MISMATCH)
            aborted += int(attempt["id"] == current)
            continue
        if (fact[:3] == ("unavailable", 0, None) and row["reason"] in REFUNDED_NETWORK_FAILURES
                and (attempt["id"] < current or refunded_current) and attempt["reason"] == "production_site_unavailable"
                and set(evidence) == {"business_request", "business_response"}):
            request_line, request = evidence["business_request"]
            response_line, response = evidence["business_response"]
            response_route = (response.get("method"), response.get("path"))
            if (request_line >= response_line or (request.get("method"), request.get("path")) != route
                    or response.get("source") != "request_handler"
                    or (response_route != (None, None) and response_route != route)
                    or (response.get("outcome"), response.get("http_status"), response.get("reason")) !=
                    ("unavailable", None, row["reason"])
                    or response.get("headers_received") is not False
                    or response.get("response_complete") is not False
                    or response.get("finish_confirmed") is not False
                    or response.get("response_ended") is not None
                    or refunded_current and (request.get("navigation_stage") is not None
                                             or response.get("navigation_stage") is not None)):
                raise ValueError(REQUEST_EVIDENCE_MISMATCH)
            continue
        if fact != ("finished", 1, 200, None) or set(evidence) != {"business_request", "business_response"}:
            raise ValueError(REQUEST_EVIDENCE_MISMATCH)
        request_line, request = evidence["business_request"]
        response_line, response = evidence["business_response"]
        stage = request.get("navigation_stage")
        if (stage not in ("entry", "section", "leaf", "controls") or request_line >= response_line
                or (request.get("method"), request.get("path")) != route or response.get("navigation_stage") != stage
                or response.get("source") != "request_handler" or response.get("finish_confirmed") is not True
                or response.get("response_complete") is not True or response.get("business_status") not in platform.SUCCESS_STATUS
                or (response.get("outcome"), response.get("http_status"), response.get("reason")) != ("finished", 200, None)):
            raise ValueError(REQUEST_EVIDENCE_MISMATCH)
        count += int(attempt["id"] == current)
    return {"target_not_sent": True, "navigation_requests": count, "aborted_requests": aborted}


def _period_prefix(ledger, instance, province, account, spec, period, scope, page, *, include_identities=False,
                   before_attempt=None, prior_recollections=False):
    root = instance / "original"
    pagination = spec.request["pagination"]
    first = paging.first_page(pagination)
    expected_scopes = {collection_page_scope(scope, p): p for p in range(first, page)}
    page_scope = re.compile(re.escape(scope + "." if scope else "") + r"p[0-9]{4,}")
    records = {}
    for _, record in _jsonl(root / "manifest.jsonl"):
        if ((record.get("dataset"), record.get("period")) != (spec.id, period)
                or not page_scope.fullmatch(record.get("scope", ""))):
            continue
        if prior_recollections and record.get("recollection_source_attempt_id") == before_attempt:
            continue
        p = expected_scopes.get(record["scope"])
        if p is None or p in records or record.get("page") != p:
            raise ValueError("review_period_originals_mismatch")
        records[p] = record
    if set(records) != set(expected_scopes.values()):
        raise ValueError("review_period_originals_mismatch")
    pending_path = root / spec.id / period / collection_page_scope(scope, page)
    if (pending_path.resolve() != pending_path or
            pending_path.exists() and (not pending_path.is_dir() or not prior_recollections and any(pending_path.iterdir()))):
        raise ValueError("review_period_originals_mismatch")

    identities = {page: task_identity(province, account, spec, period, scope, page=page) for page in records}
    formal_attempts = {page: rechecks.formal_page_attempt(ledger.db, item.key, before_attempt=before_attempt)
                       for page, item in identities.items()}
    response_entries = _response_manifest_entries(instance, formal_attempts.values())
    prefix, cursor = [], {}
    for p, record in sorted(records.items()):
        identity = identities[p]
        raw = _verify_original(root, record, identity, record["scope"])
        source = _formal_page(ledger, instance, identity, period, scope, response_entries=response_entries,
                              attempt=formal_attempts[p])
        if source is None:
            sample = ledger.db.execute("SELECT path,sha256,state FROM production_sample_pages WHERE identity_key=?",
                                       (identity.key,)).fetchone()
            source = _sample_page(ledger, instance, identity, scope, sample) if sample else None
        if source is None or source[1] != "saved" or source[0] != raw or not ledger.consumed_identity(identity.key):
            raise ValueError("review_period_original_source_mismatch")
        cursor["page"] = p
        result = Result(None, Response(200, "application/json", raw))
        count, done = collection_page_result(result, pagination, cursor)
        if done or type(record.get("records")) is not int or record["records"] != count:
            raise ValueError("review_period_originals_mismatch")
        saved = {"page": p, "sha256": record["sha256"], "records": count}
        if include_identities:
            saved["identity_key"] = identity.key
        prefix.append(saved)
    return prefix, cursor["reported_total"]


def _day_recollect_receipt(ledger, attempt):
    if ledger._table_exists("jilin_day_recollections"):
        return ledger.db.execute("SELECT * FROM jilin_day_recollections WHERE source_attempt_id=?", (attempt,)).fetchone()


def _incomplete_receipt(ledger, attempt):
    if ledger._table_exists("jilin_unknown_attempt_reviews"):
        return ledger.db.execute("SELECT * FROM jilin_unknown_attempt_reviews WHERE attempt_id=?", (attempt,)).fetchone()


def _state_snapshot(state, name):
    path = state.path(name)
    if path.resolve() != path:
        raise ValueError("review_incomplete_state_mismatch")
    if not path.is_file():
        return None, None
    raw = path.read_bytes()
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("review_incomplete_state_mismatch")
    return value, hashlib.sha256(raw).hexdigest()


def _event_moment(event):
    try:
        moment = datetime.fromisoformat(event["at"])
        if moment.tzinfo is not None:
            return moment
    except (KeyError, TypeError, ValueError):
        pass
    raise ValueError(REQUEST_EVIDENCE_MISMATCH)


def _target_facts(row):
    return {key: row[key] for key in ("run", "sequence", "method", "path", "started_at", "ended_at", "http_status",
                                     "outcome", "reason", "charged")}


def _attempt_facts(row):
    return {key: row[key] for key in ("outcome", "reason", "http_status", "business_status", "started_at", "finished_at")}


def _before_headers_failed(http_status, response):
    return (http_status is None and response.get("http_status") is None
            and response.get("stage") == "response" and response.get("headers_received") is False
            and response.get("finish_confirmed") is False and response.get("response_complete") is False
            and response.get("response_ended") is None and response.get("business_status") is None
            and response.get("failure") == "failed")


def _guard_failure_evidence(guards, lifecycle, stop_at, response_at, start_line, stop_line, end_line):
    if len(guards) != 1:
        raise ValueError(REQUEST_EVIDENCE_MISMATCH)
    line, event = guards[0]
    moment = _event_moment(event)
    recent = event.get("recent_events")
    if (not start_line < stop_line < line < end_line or not 0 <= (moment - stop_at).total_seconds() < 2
            or (response_at - moment).total_seconds() < 10
            or (event.get("guard_phase"), event.get("cdp_method"), event.get("navigation_stage")) != (
                "response", "Fetch.continueRequest", None)
            or event.get("resource_type") not in ("XHR", "Fetch")
            or event.get("http_status") not in (None, 200)
            or event.get("error_type") not in ("Error", "RuntimeError", "TimeoutError")
            or not isinstance(recent, list)
            or any(not isinstance(item, dict) or item.get("event") in ("framedetached", "crash") for item in recent)
            or any(abs((_event_moment(item) - moment).total_seconds()) <= 10 for item in lifecycle)):
        raise ValueError(REQUEST_EVIDENCE_MISMATCH)
    return {"line": line, "at": event["at"], "method": event["cdp_method"], "resource_type": event["resource_type"],
            "error_type": event["error_type"]}


def _reviewed_request(ledger, instance, attempt, spec, *, auth=False, auth_entry=False, first_page=False,
                      rate_limit=False, checkpoint=None, paired_retry=False, guard_failure=False,
                      interrupted_retry=False, reviewed_5030=False):
    rows = ledger.db.execute("SELECT * FROM production_requests WHERE attempt_id=?", (attempt["id"],)).fetchall()
    official = ("POST", PAGE_CLICK) if auth_entry else (spec.request["method"].upper(), spec.request["path"])
    outcome, reason = ("stopped", RATE_LIMIT_REQUEST) if rate_limit else (
        ("stopped", AUTH_REQUEST) if auth else ("unknown", GUARD_UNKNOWN if guard_failure else UNKNOWN_REQUEST))
    if guard_failure and (official != ("POST", LIST_QUERY) or first_page or auth or rate_limit or checkpoint or paired_retry):
        raise ValueError(REQUEST_EVIDENCE_MISMATCH)
    candidates = [row for row in rows if row["outcome"] == outcome]
    if len(candidates) != 1:
        raise ValueError(REQUEST_EVIDENCE_MISMATCH)
    target, = candidates
    if ((target["method"], target["path"], target["reason"], target["charged"])
            != (*official, reason, 1) or any(row["run"] != target["run"] for row in rows)):
        raise ValueError(REQUEST_EVIDENCE_MISMATCH)
    requests = {(row["run"], row["sequence"]): row for row in rows}
    pairs, stops = {key: {} for key in requests}, []
    guards, lifecycle = [], []
    for line, event in _jsonl(instance / "evidence/production_requests.jsonl"):
        action, owner = event.get("event"), event.get("official_attempt_id")
        if guard_failure and event.get("run") == target["run"]:
            if action == "jilin_browser_guard_failure" and owner == attempt["id"]:
                guards.append((line, event))
            if (action == "jilin_browser_guard_lifecycle" and event.get("kind") in ("framedetached", "crash")
                    or action in ("framedetached", "crash") or event.get("reason") in ("page_crashed", "page_crashed_repeatedly")):
                lifecycle.append(event)
        if action == "observation_stopped" and owner == attempt["id"]:
            stops.append((line, event))
        if action not in ("business_request", "business_response", "business_aborted"):
            continue
        key = (event.get("run"), event.get("sequence"))
        if key not in requests and owner != attempt["id"]:
            continue
        if key not in requests or owner != attempt["id"] or action in pairs[key]:
            raise ValueError(REQUEST_EVIDENCE_MISMATCH)
        pairs[key][action] = (line, event)
    if len(stops) != (0 if checkpoint is not None and not interrupted_retry else 1):
        raise ValueError(REQUEST_EVIDENCE_MISMATCH)
    stop_line, stop = stops[0] if stops else (None, None)
    stop_at = _event_moment(stop) if stop else None
    source = "page_guard" if guard_failure else "request_handler"
    expected_stop_stage = "leaf" if auth_entry else None
    if stop and ((stop.get("run"), stop.get("reason"), stop.get("source"), stop.get("navigation_stage")) !=
                 (target["run"], reason, source, expected_stop_stage) or stop.get("needs_review") is not True):
        raise ValueError(REQUEST_EVIDENCE_MISMATCH)
    proof = None
    for key, row in requests.items():
        if (row["ended_at"] is None or not
                attempt["started_at"] <= row["started_at"] <= row["ended_at"] <= attempt["finished_at"]):
            raise ValueError(REQUEST_EVIDENCE_MISMATCH)
        pair = pairs[key]
        route = (row["method"], row["path"])
        facts = (row["outcome"], row["charged"], row["http_status"], row["reason"])
        if facts[:3] == ("not_sent", 0, None) and set(pair) == {"business_aborted"}:
            _, event = pair["business_aborted"]
            if (event.get("method"), event.get("path"), event.get("outcome"), event.get("reason")) != (
                    *route, "not_sent", row["reason"]):
                raise ValueError(REQUEST_EVIDENCE_MISMATCH)
            continue
        if set(pair) != {"business_request", "business_response"}:
            raise ValueError(REQUEST_EVIDENCE_MISMATCH)
        start_line, sent = pair["business_request"]
        end_line, response = pair["business_response"]
        if (start_line >= end_line or (sent.get("method"), sent.get("path")) != route
                or response.get("source") != (source if row is target else "request_handler")
                or (response.get("outcome"), 1, response.get("http_status"), response.get("reason")) != facts):
            raise ValueError(REQUEST_EVIDENCE_MISMATCH)
        if row is not target:
            companion = (first_page and sent.get("navigation_stage") == response.get("navigation_stage") == "leaf"
                         and sent.get("dataset") == attempt["dataset"])
            if ((row["path"] == official[1] and not companion) or facts != ("finished", 1, 200, None)
                    or response.get("business_status") not in platform.SUCCESS_STATUS
                    or response.get("response_complete") is not True or response.get("finish_confirmed") is not True
                    or row["ended_at"] > target["started_at"] or stop_line is not None and end_line >= stop_line):
                raise ValueError(REQUEST_EVIDENCE_MISMATCH)
            continue
        finish = response.get("finish_confirmed")
        stage, response_end = response.get("stage"), response.get("response_ended")
        headers = response.get("headers_received")
        complete = response.get("response_complete")
        business = response.get("business_status")
        expected_navigation_stage = "leaf" if auth_entry else None
        if ((sent.get("navigation_stage") != expected_navigation_stage
             or response.get("navigation_stage") != expected_navigation_stage)
                or stop and not interrupted_retry and (not start_line < stop_line < end_line
                    or not _event_moment(sent) <= stop_at <= _event_moment(response)
                    or not target["started_at"] - 1 <= stop_at.timestamp() <= target["ended_at"] + 1)):
            raise ValueError(REQUEST_EVIDENCE_MISMATCH)
        if auth or rate_limit:
            eligible_status = (isinstance(business, str) and business not in platform.AUTH_STATUS
                               and business not in platform.PERMISSION_STATUS and business not in platform.SUCCESS_STATUS
                               if rate_limit else isinstance(business, str) and business in platform.AUTH_STATUS)
            if (target["http_status"] != 200 or stage != "classify" or headers is not True or finish is not True
                    or complete is not True or type(response_end) not in (int, float)
                    or not eligible_status
                    or response.get("data_shape") != {"type": "null"}):
                raise ValueError(REQUEST_EVIDENCE_MISMATCH)
            if reviewed_5030 and (business, response.get("rate_limit_trigger")) != ("5030", "retry_later"):
                raise ValueError(REQUEST_EVIDENCE_MISMATCH)
            proof = {**_target_facts(target), "business_status": business, "response_complete": True,
                     "request_line": start_line, "response_line": end_line, "stop_line": stop_line, "stop_at": stop["at"]}
            continue
        before_headers = target["http_status"] is None and stage == "response" and headers is False and finish is False
        after_headers = (target["http_status"] == 200 and headers is True and type(finish) is bool
                         and (stage, finish) in (("finish", False), ("body", True)))
        list_failed = official == ("POST", LIST_QUERY) and _before_headers_failed(target["http_status"], response)
        if (not (before_headers or after_headers) or complete is not False or business is not None
                or (response.get("failure") != "deadline" and not list_failed)
                or (type(response_end) not in (int, float) if finish else response_end is not None)):
            raise ValueError(REQUEST_EVIDENCE_MISMATCH)
        proof = {**_target_facts(target), "attempt": attempt["id"], "identity_key": attempt["identity_key"],
                 "stage": stage, "headers_received": headers, "finish_confirmed": finish, "response_complete": False,
                 "request_line": start_line, "response_line": end_line, "stop_line": stop_line,
                 "stop_at": stop["at"] if stop else None}
        if guard_failure:
            if not guard_response_deadline(response):
                raise ValueError(REQUEST_EVIDENCE_MISMATCH)
            proof["failure"] = "deadline"
            proof["guard_failure"] = _guard_failure_evidence(guards, lifecycle, stop_at, _event_moment(response),
                                                             start_line, stop_line, end_line)
        if checkpoint or paired_retry:
            failure = response.get("failure")
            if (official != ("POST", LIST_QUERY) or not before_headers or response.get("response_ended") is not None
                    or not _event_moment(sent) <= _event_moment(response)
                    or abs(_event_moment(sent).timestamp() - target["started_at"]) >= 2
                    or abs(_event_moment(response).timestamp() - target["ended_at"]) >= 2
                    or checkpoint and ((target["run"], target["sequence"], failure) != (
                        checkpoint["run"], checkpoint["sequence"], checkpoint["failure"])
                        or response.get("browser_terminated_before_headers") is not True)):
                raise ValueError(REQUEST_EVIDENCE_MISMATCH)
            proof["failure"] = failure
        if interrupted_retry:
            if (not list_failed or not start_line < end_line < stop_line
                    or not _event_moment(sent) <= _event_moment(response) < stop_at
                    or not 0 < stop_at.timestamp() - attempt["finished_at"] <= 10
                    or stop_at.timestamp() - target["ended_at"] > 10
                    or not 58 <= target["ended_at"] - target["started_at"] <= 62
                    or (response.get("retry_reason"), response.get("net_error_code")) != (
                        "page_timeout_aborted", "net::ERR_ABORTED")):
                raise ValueError(REQUEST_EVIDENCE_MISMATCH)
            proof.update(retry_reason=response["retry_reason"], net_error_code=response["net_error_code"])
    if proof is None:
        raise ValueError(REQUEST_EVIDENCE_MISMATCH)
    return proof, stop_at


def _incomplete_no_original(ledger, instance, attempt, scope, page, *, whole_day=False, retained_sha=None):
    dataset, period, identity = (attempt[key] for key in ("dataset", "period", "identity_key"))
    if (ledger.db.execute("SELECT 1 FROM production_sample_pages WHERE identity_key=?", (identity,)).fetchone()
            or ledger.db.execute("SELECT 1 FROM file_tombstones WHERE identity_key=?", (identity,)).fetchone()
            or (ledger._table_exists("production_quarantine_acceptances") and ledger.db.execute(
                "SELECT 1 FROM production_quarantine_acceptances WHERE attempt_id=?", (attempt["id"],)).fetchone())):
        raise ValueError("review_attempt_has_original")
    attempt_slot = f"attempt_{attempt['id']}"
    slots = {collection_page_scope(scope, page), (scope + "." if scope else "") + f"p{page}"}
    for name in ("original", "responses", "quarantine", "samples"):
        root = instance / name
        directory = root / dataset / period
        retained_slot = collection_page_scope(scope, page) if retained_sha and name == "original" else None
        if (root.resolve() != root or directory.resolve() != directory or directory.exists() and not directory.is_dir()):
            raise ValueError("review_attempt_has_original")
        for path in directory.iterdir() if directory.exists() else ():
            if path.name == retained_slot and not path.is_symlink() and path.is_dir() and {
                    item.name for item in path.iterdir()} == {retained_sha + ".json"}:
                continue
            if (path.name in slots or path.name == attempt_slot or path.name.startswith(attempt_slot + ".")
                    or whole_day and re.fullmatch(r"p[0-9]+", path.name)) and (
                    path.is_symlink() or not path.is_dir() or any(path.iterdir())):
                raise ValueError("review_attempt_has_original")
        for _, row in _jsonl(root / "manifest.jsonl", missing_ok=True):
            slot = row.get("scope", "")
            matching_period = (row.get("dataset"), row.get("period")) == (dataset, period)
            incident_record = attempt["id"] in (row.get("attempt_id"), row.get("source_attempt_id"),
                                                 row.get("recollection_attempt_id"))
            if (retained_slot is not None and matching_period and slot == retained_slot
                    and row.get("sha256") == retained_sha and not incident_record):
                continue
            if (row.get("identity_key") == identity or slot == attempt_slot
                    or isinstance(slot, str) and slot.startswith(attempt_slot + ".")
                    or matching_period and (slot in slots or row.get("page") == page
                                            or whole_day and (type(row.get("page")) is int or
                                                              isinstance(slot, str) and re.fullmatch(r"p[0-9]+", slot))
                                            or incident_record)):
                raise ValueError("review_attempt_has_original")


def _auth_retry_history(ledger, attempt, spec, *, allow_rate_limit_followup=False,
                        allow_auth_entry_followup=False, require_previous=False):
    key = attempt["identity_key"]
    if ledger.legacy_states(key):
        raise ValueError("review_identity_has_other_attempts")
    day = datetime.fromtimestamp(ledger.clock(), CHINA).replace(hour=0, minute=0, second=0, microsecond=0)
    previous = ledger.db.execute(
        "SELECT a.id,a.kind,a.outcome,a.reason,i.identity_key,r.released_at,r.approval "
        "FROM attempts a LEFT JOIN attempt_identities i ON i.attempt_id=a.id "
        "LEFT JOIN released_attempts r ON r.attempt_id=a.id WHERE a.kind IN ('collect','sample') AND a.id!=? "
        "AND (i.identity_key=? OR (a.dataset,a.period,a.scope)=(?,?,?))",
        (attempt["id"], key, attempt["dataset"], attempt["period"], attempt["scope"]),
    )
    rate_limit_followups = 0
    auth_entry_followups = 0
    for old in previous:
        if old["id"] >= attempt["id"]:
            raise ValueError("review_identity_has_other_attempts")
        if old["outcome"] == "not_sent" and old["released_at"] is None and not ledger.db.execute(
                "SELECT 1 FROM production_requests WHERE attempt_id=? AND method=? AND path=? AND charged=1",
                (old["id"], spec.request["method"].upper(), spec.request["path"])).fetchone():
            continue
        receipt = _companion_receipt(ledger, old["id"])
        valid_reason = old["reason"] in (AUTH_REQUEST, RATE_LIMIT_REQUEST)
        valid_outcome = old["outcome"] == "failed" or (
            allow_auth_entry_followup and old["reason"] == AUTH_REQUEST and old["outcome"] == "not_sent")
        if (not receipt or not old["approval"] or receipt["approval"] != old["approval"]
                or old["kind"] != "collect" or not valid_outcome or old["identity_key"] != key
                or not valid_reason
                or old["released_at"] is None):
            raise ValueError("review_identity_has_other_attempts")
        entry = json.loads(receipt["entry_json"])
        if (entry.get("decision"), entry.get("attempt"), entry.get("identity_key")) != (
                RECOLLECT_AFTER_RELOGIN, old["id"], key):
            raise ValueError("review_identity_has_other_attempts")
        if old["reason"] == RATE_LIMIT_REQUEST:
            if not allow_rate_limit_followup or rate_limit_followups:
                raise ValueError("review_identity_has_other_attempts")
            rate_limit_followups += 1
            continue
        if allow_auth_entry_followup:
            if auth_entry_followups:
                raise ValueError("review_identity_has_other_attempts")
            auth_entry_followups += 1
            continue
        if max(old["released_at"], attempt["started_at"]) >= day.timestamp():
            raise ValueError("review_auth_identity_already_retried_today")
        if old["released_at"] > attempt["started_at"]:
            raise ValueError("review_identity_has_other_attempts")
    if require_previous and not (rate_limit_followups or auth_entry_followups):
        raise ValueError("review_auth_previous_attempt_required")


def _relogin_check_receipt(path):
    if path is None or not path.is_file() or path.is_symlink() or path.stat().st_size > 32768:
        raise ValueError("review_relogin_fleet_receipt_invalid")
    event_pattern = re.compile(
        r"^\[设备：原绑定\](?:\s+\[[^]]+\])?\s+(\S+)\s+jilin\s+(check_only|login):\s+([a-z_]+)(?=\s|$)"
    )
    events = []
    try:
        raw = path.read_bytes()
        for line in raw.decode("utf-8").splitlines():
            if not line.startswith("[设备：原绑定] "):
                continue
            match = event_pattern.match(line)
            if match is None:
                continue
            events.append((datetime.fromisoformat(match.group(1)), match.group(2), match.group(3)))
    except (OSError, UnicodeError, ValueError):
        raise ValueError("review_relogin_fleet_receipt_invalid") from None
    if any(moment.tzinfo is None for moment, _, _ in events):
        raise ValueError("review_relogin_fleet_receipt_invalid")
    before = [event for event in events if event[1:] == ("check_only", "unknown_session")]
    login = [event for event in events if event[1:] == ("login", "logged_in")]
    after = [event for event in events if event[1:] == ("check_only", "logged_in")]
    if len(before) != 1 or len(login) != 1 or len(after) != 1 or not before[0][0] < login[0][0] < after[0][0]:
        raise ValueError("review_relogin_fleet_not_proven")
    return {"status": "relogged_in", "before": before[0][0].timestamp(),
            "login": login[0][0].timestamp(), "after": after[0][0].timestamp(),
            "sha256": hashlib.sha256(raw).hexdigest()}


def _validate_auth_retry(ledger, instance, province, state, attempt_id, *, relogin=None):
    handoff = ensure_receipt(ledger, province)
    if ledger.unsettled() or pending_requests(ledger):
        raise ValueError("production_unsettled_requires_review")
    attempt = ledger.db.execute(
        "SELECT a.*,i.identity_key,i.identity_json FROM attempts a JOIN attempt_identities i ON i.attempt_id=a.id "
        "WHERE a.id=? AND a.id=(SELECT MAX(id) FROM attempts) "
        "AND a.id NOT IN (SELECT attempt_id FROM released_attempts)", (attempt_id,),
    ).fetchone()
    rate_limit_relogin = relogin is not None and attempt is not None and attempt["reason"] == RATE_LIMIT_REQUEST
    auth_entry = attempt is not None and attempt["outcome"] == "not_sent"
    if (attempt is None or not attempt["dataset"] or not attempt["period"] or attempt["finished_at"] is None
            or (attempt["kind"], attempt["outcome"], attempt["http_status"], attempt["business_status"])
            not in (("collect", "failed", None, None), ("collect", "not_sent", None, None))
            or attempt["reason"] not in ((AUTH_REQUEST, RATE_LIMIT_REQUEST) if relogin is not None else (AUTH_REQUEST,))):
        raise ValueError("review_auth_attempt_not_eligible")
    if auth_entry and attempt["reason"] != AUTH_REQUEST:
        raise ValueError("review_auth_attempt_not_eligible")
    dataset, period = attempt["dataset"], attempt["period"]
    if dataset not in handoff["scope"]:
        raise ValueError("dataset_outside_handoff_scope")
    spec = validate_scope(province, [dataset])[dataset]
    spec, scope, page = _task_coordinates(ledger, province.id, handoff["account_alias"], spec, attempt,
                                          allow_continuation=True)
    identity = task_identity(province.id, handoff["account_alias"], spec, period, scope, page=page)
    task = ledger.task(dataset, period, scope)
    if (task["status"], task["reason"], identity.operation, identity.file_key) != ("pending", None, "query", None):
        raise ValueError("review_auth_task_not_eligible")
    target, stop_at = _reviewed_request(ledger, instance, attempt, spec, rate_limit=rate_limit_relogin,
                                        auth=not rate_limit_relogin, auth_entry=auth_entry)
    block = state.blocked() or {}
    auth_block = block
    if (not rate_limit_relogin and
            (block.get("reason"), block.get("category"), block.get("dataset"), block.get("keepalive_allowed")) == (
                CONSUMED_QUERY, "unknown", dataset, False)):
        auth_block = state.read("block_history_last") or {}
    expected_block = (RATE_LIMIT_REQUEST, "rate_limit", False) if rate_limit_relogin else (AUTH_REQUEST, "auth", False)
    if ((auth_block.get("reason"), auth_block.get("category"), auth_block.get("keepalive_allowed"))
            != expected_block or abs((_event_moment(auth_block) - stop_at).total_seconds()) >= 2):
        raise ValueError("review_auth_block_mismatch")
    if not rate_limit_relogin:
        _auth_retry_history(ledger, attempt, spec, allow_rate_limit_followup=auth_entry,
                            allow_auth_entry_followup=auth_entry, require_previous=auth_entry)
    if page is not None and page != paging.first_page(spec.request["pagination"]):
        cursor = state.read("page_cursor") or {}
        if ((cursor.get("dataset"), cursor.get("period"), cursor.get("scope"), cursor.get("page"))
                != (dataset, period, scope, page) or "jilin_day_recollect" in cursor):
            raise ValueError("review_auth_cursor_mismatch")
        _incomplete_no_original(ledger, instance, attempt, scope, page)
    else:
        _require_no_original(ledger, instance, state, attempt, scope)
    return {"attempt": attempt_id, "dataset": dataset, "period": period, "scope": scope,
            "attempt_scope": attempt["scope"], "page": page, "identity_key": identity.key,
            "decision": RECOLLECT_AFTER_RELOGIN, "reason": attempt["reason"], "no_original": True,
            "target": target, **({"relogin": relogin} if rate_limit_relogin else {})}


def _validate_rate_limit_retry(ledger, instance, province, state, attempt_id):
    handoff = ensure_receipt(ledger, province)
    if ledger.unsettled() or pending_requests(ledger):
        raise ValueError("production_unsettled_requires_review")
    attempt = ledger.db.execute(
        "SELECT a.*,i.identity_key,i.identity_json FROM attempts a JOIN attempt_identities i ON i.attempt_id=a.id "
        "WHERE a.id=? AND a.id=(SELECT MAX(id) FROM attempts) "
        "AND a.id NOT IN (SELECT attempt_id FROM released_attempts)", (attempt_id,),
    ).fetchone()
    if (attempt is None or attempt["dataset"] not in handoff["scope"] or attempt["finished_at"] is None
            or (attempt["kind"], attempt["outcome"], attempt["http_status"], attempt["business_status"], attempt["reason"])
            != ("collect", "failed", None, None, RATE_LIMIT_REQUEST)):
        raise ValueError("review_rate_limit_attempt_not_eligible")
    dataset, period = attempt["dataset"], attempt["period"]
    spec = validate_scope(province, [dataset])[dataset]
    account = handoff["account_alias"]
    spec, scope, page = _task_coordinates(ledger, province.id, account, spec, attempt, allow_continuation=True)
    pagination = spec.request.get("pagination", {})
    task = ledger.task(dataset, period, scope)
    if (scope or type(page) is not int or page <= 1 or paging.first_page(pagination) != 1
            or spec.period.get("kind") != "day" or spec.documents is not None or not rechecks.has_period_matcher(spec)
            or task is None or (task["status"], task["reason"], task["artifact_sha256"]) != ("pending", None, None)):
        raise ValueError("review_rate_limit_task_not_eligible")
    identity = task_identity(province.id, account, spec, period, scope, page=page)
    if (ledger.legacy_states(identity.key) or ledger.db.execute(
            "SELECT 1 FROM attempts a LEFT JOIN attempt_identities i ON i.attempt_id=a.id "
            "WHERE a.id!=? AND a.kind IN ('collect','sample') AND a.outcome!='not_sent' "
            "AND (i.identity_key=? OR (a.dataset,a.period,a.scope)=(?,?,?)) LIMIT 1",
            (attempt_id, identity.key, dataset, period, attempt["scope"])).fetchone()):
        raise ValueError("review_identity_has_other_attempts")
    target, stop_at = _reviewed_request(ledger, instance, attempt, spec, rate_limit=True)
    block = state.blocked() or {}
    if ((block.get("reason"), block.get("category"), block.get("keepalive_allowed"))
            != (RATE_LIMIT_REQUEST, "rate_limit", False) or abs((_event_moment(block) - stop_at).total_seconds()) >= 2):
        raise ValueError("review_rate_limit_block_mismatch")
    incident_count = ledger.db.execute(
        "SELECT COUNT(*) FROM production_requests WHERE charged=1 AND outcome='stopped' AND reason=? "
        "AND ended_at BETWEEN ? AND ?", (RATE_LIMIT_REQUEST, stop_at.timestamp() - 86400, target["ended_at"]),
    ).fetchone()[0]
    if incident_count != 1 or province.policy.response_interval_seconds != 1:
        raise ValueError("review_rate_limit_requires_new_decision")
    not_before = max(stop_at + timedelta(minutes=30), stop_at.astimezone(CHINA).replace(
        second=0, microsecond=0) + timedelta(minutes=31))
    _incomplete_no_original(ledger, instance, attempt, scope, page)
    prefix, total = _period_prefix(ledger, instance, province.id, account, spec, period, scope, page)
    cursor, cursor_sha256 = _state_snapshot(state, "page_cursor")
    if (not cursor or (cursor.get("dataset"), cursor.get("period"), cursor.get("scope"), cursor.get("page"),
                       cursor.get("page_size"), cursor.get("reported_total"), cursor.get("pages"),
                       cursor.get("records"), cursor.get("new_items")) != (
                           dataset, period, scope, page, pagination["page_size"], total, prefix,
                           sum(item["records"] for item in prefix), 0) or "jilin_day_recollect" in cursor):
        raise ValueError("review_rate_limit_cursor_mismatch")
    if datetime.now(CHINA) < not_before:
        raise ValueError("review_rate_limit_cooldown_active")
    return {"attempt": attempt_id, "dataset": dataset, "period": period, "scope": scope,
            "attempt_scope": attempt["scope"], "page": page, "identity_key": identity.key,
            "decision": RESUME_RATE_LIMIT_PAGE, "reason": RATE_LIMIT_REQUEST, "no_original": True,
            "cursor_sha256": cursor_sha256, "verified_prefix_pages": len(prefix), "target": target,
            "cooldown_until": not_before.isoformat()}


def _reviewed_rate_limit_predecessor(ledger, instance, old, current, spec, page, scope):
    receipt = _companion_receipt(ledger, old["id"])
    released = ledger.db.execute("SELECT approval,released_at FROM released_attempts WHERE attempt_id=?",
                                 (old["id"],)).fetchone()
    if (receipt is None or released is None or receipt["approval"] != PAGE_VIEW_APPROVAL
            or released["approval"] != PAGE_VIEW_APPROVAL or released["released_at"] > current["started_at"]):
        raise ValueError("review_period_prior_send_unproven")
    entry = json.loads(receipt["entry_json"])
    target, _ = _reviewed_request(ledger, instance, old, spec, rate_limit=True)
    expected = {"attempt": old["id"], "dataset": current["dataset"], "period": current["period"], "scope": scope,
                "attempt_scope": current["scope"], "page": page, "identity_key": current["identity_key"],
                "decision": RESUME_RATE_LIMIT_PAGE, "reason": RATE_LIMIT_REQUEST, "no_original": True,
                "verified_prefix_pages": page - 1, "target": target}
    try:
        cooldown = datetime.fromisoformat(entry["cooldown_until"])
    except (KeyError, TypeError, ValueError):
        raise ValueError("review_period_prior_send_unproven") from None
    if (old["finished_at"] is None or old["finished_at"] > released["released_at"]
            or cooldown.tzinfo is None or released["released_at"] < cooldown.timestamp()
            or (old["dataset"], old["period"], old["scope"]) != (current["dataset"], current["period"], current["scope"])
            or (old["kind"], old["outcome"], old["reason"], old["http_status"], old["business_status"],
                old["identity_key"], old["identity_json"]) != (
                    "collect", "failed", RATE_LIMIT_REQUEST, None, None, current["identity_key"], current["identity_json"])
            or any(entry.get(key) != value for key, value in expected.items())):
        raise ValueError("review_period_prior_send_unproven")
    _incomplete_no_original(ledger, instance, old, scope, page)


def _validate_unsent_member(ledger, instance, province, state, attempt_id):
    handoff = ensure_receipt(ledger, province)
    if ledger.unsettled() or pending_requests(ledger):
        raise ValueError("production_unsettled_requires_review")
    attempt = ledger.db.execute(
        "SELECT a.*,i.identity_key,i.identity_json FROM attempts a JOIN attempt_identities i ON i.attempt_id=a.id "
        "WHERE a.id=?", (attempt_id,),
    ).fetchone()
    if (attempt is None or attempt["dataset"] not in MEMBER_LISTS or not attempt["period"]
            or attempt["finished_at"] is None
            or (attempt["kind"], attempt["outcome"], attempt["http_status"], attempt["business_status"], attempt["reason"])
            != ("collect", "failed", None, None, JILIN_MEMBER_SCOPE_MISSING)):
        raise ValueError("review_member_attempt_not_eligible")
    dataset, period, identity_key = (attempt[key] for key in ("dataset", "period", "identity_key"))
    if dataset not in handoff["scope"]:
        raise ValueError("dataset_outside_handoff_scope")
    hold = (state.read("dataset_holds") or {}).get(dataset) or {}
    if (state.blocked() is not None or (hold.get("status"), hold.get("reason"), hold.get("until"))
            != ("paused", "operator:" + CONSUMED_QUERY, None)):
        raise ValueError("review_member_hold_mismatch")
    spec = validate_scope(province, [dataset])[dataset]
    spec, scope, page = _task_coordinates(ledger, province.id, handoff["account_alias"], spec, attempt)
    task = ledger.task(dataset, period, scope)
    if (spec.request["path"] != JILIN_MEMBER_LIST_PATH or page != 1 or scope
            or (task["status"], task["reason"], task["artifact_sha256"]) != ("pending", None, None)):
        raise ValueError("review_member_task_not_eligible")
    attempts = {}
    for row in ledger.db.execute(
            "SELECT a.*,r.attempt_id AS released FROM attempts a LEFT JOIN attempt_identities i ON i.attempt_id=a.id "
            "LEFT JOIN released_attempts r ON r.attempt_id=a.id WHERE a.kind IN ('collect','sample') "
            "AND (i.identity_key=? OR (a.dataset=? AND a.period=? AND (a.scope='' OR a.scope GLOB 'p[0-9]*')))",
            (identity_key, dataset, period)):
        if (row["released"] is not None or row["kind"] != "collect" or row["id"] > attempt_id
                or (row["id"] != attempt_id and (row["finished_at"] is None
                    or (row["outcome"], row["http_status"], row["business_status"]) != ("not_sent", None, None)))):
            raise ValueError("review_identity_has_other_attempts")
        attempts[row["id"]] = row
    if ledger.db.execute("SELECT 1 FROM legacy_records WHERE identity_key=? AND consumed=1", (identity_key,)).fetchone():
        raise ValueError("review_identity_has_other_attempts")
    for owner in attempts:
        if ledger.db.execute(
                "SELECT 1 FROM production_requests WHERE attempt_id=? AND (outcome NOT IN ('finished','not_sent') "
                "OR (path=? AND (outcome!='not_sent' OR charged!=0))) LIMIT 1", (owner, JILIN_MEMBER_LIST_PATH),
        ).fetchone():
            raise ValueError(REQUEST_EVIDENCE_MISMATCH)
    _require_no_original(ledger, instance, state, attempt, scope)
    proof = _period_requests(ledger, instance, attempts, attempt_id)
    if not proof["navigation_requests"]:
        raise ValueError(REQUEST_EVIDENCE_MISMATCH)
    return {"attempt": attempt_id, "dataset": dataset, "period": period, "scope": scope,
            "attempt_scope": attempt["scope"], "page": page, "identity_key": identity_key,
            "decision": RELEASE_UNSENT_MEMBER, "reason": JILIN_MEMBER_SCOPE_MISSING, "no_original": True, **proof}


def _validate_unsent_month(ledger, instance, province, state, attempt_id):
    dataset, period = "JL295", "2026-10"
    handoff = ensure_receipt(ledger, province)
    hold = (state.read("dataset_holds") or {}).get(dataset, {})
    if (attempt_id != 42907 or dataset not in handoff["scope"] or state.blocked() or ledger.unsettled()
            or pending_requests(ledger) or hold.get("attempt_id") != attempt_id
            or (hold.get("status"), hold.get("reason")) != ("paused", "operator:jilin_month_picker_review")):
        raise ValueError("review_month_attempt_not_eligible")
    attempt = ledger.db.execute(
        "SELECT a.*,i.identity_key,i.identity_json FROM attempts a JOIN attempt_identities i ON i.attempt_id=a.id "
        "WHERE a.id=?", (attempt_id,),
    ).fetchone()
    if (attempt is None or not attempt["finished_at"] or
            tuple(attempt[key] for key in ("dataset", "period", "kind", "outcome", "reason", "http_status", "business_status"))
            != (dataset, period, "collect", "failed", REVIEWABLE_REASON, None, None)):
        raise ValueError("review_month_attempt_not_eligible")
    spec = validate_scope(province, [dataset])[dataset]
    _, scope, page = _task_coordinates(ledger, province.id, handoff["account_alias"], spec, attempt)
    task = ledger.task(dataset, period, scope)
    if (page != 1 or scope or task is None or (task["status"], task["reason"], task["artifact_sha256"])
            != ("pending", None, None)):
        raise ValueError("review_month_task_not_eligible")
    if (ledger.db.execute("SELECT 1 FROM attempts a LEFT JOIN attempt_identities i ON i.attempt_id=a.id "
                          "WHERE a.id!=? AND a.kind IN ('collect','sample') AND "
                          "(i.identity_key=? OR (a.dataset=? AND a.period=?)) LIMIT 1",
                          (attempt_id, attempt["identity_key"], dataset, period)).fetchone()
            or ledger.db.execute("SELECT 1 FROM legacy_records WHERE identity_key=? AND consumed=1",
                                 (attempt["identity_key"],)).fetchone()):
        raise ValueError("review_identity_has_other_attempts")
    _require_no_original(ledger, instance, state, attempt, scope)
    proof = _period_requests(ledger, instance, {attempt_id: attempt}, attempt_id)
    paths = ledger.db.execute("SELECT path FROM production_requests WHERE attempt_id=? ORDER BY sequence",
                              (attempt_id,)).fetchall()
    if ([row["path"] for row in paths] != [PAGE_CLICK, spec.request["path"]]
            or proof["navigation_requests"] != 2 or proof["aborted_requests"]):
        raise ValueError(REQUEST_EVIDENCE_MISMATCH)
    return {"attempt": attempt_id, "dataset": dataset, "period": period, "scope": scope,
            "attempt_scope": attempt["scope"], "page": page, "identity_key": attempt["identity_key"],
            "decision": RELEASE_UNSENT_MONTH, "reason": REVIEWABLE_REASON, "no_original": True, **proof}


def _only_reviewable_unknown(ledger, state, attempt, target, stop_at, *, approved_first_page=False,
                             allowed_held_first_page=False, linked_original=None):
    from . import production_jilin_list_retry as list_retry

    day = stop_at.astimezone(CHINA).replace(hour=0, minute=0, second=0, microsecond=0)
    if not approved_first_page and linked_original is None and ledger.db.execute("SELECT 1 FROM attempts WHERE id!=? "
                         "AND kind='collect' AND outcome='unknown' AND reason=? "
                         "AND finished_at>=? AND finished_at<? LIMIT 1", (attempt["id"], UNKNOWN_REQUEST,
                         day.timestamp(), (day + timedelta(days=1)).timestamp())).fetchone():
        raise ValueError("review_incomplete_same_day_repeated")
    try:
        others = {(run, sequence) for run, sequence, _ in reviewed_page_view(ledger.db, state.root / "events.jsonl")}
    except ValueError:
        raise ValueError("review_incomplete_other_unknown") from None
    for old in ledger.db.execute("SELECT * FROM attempts WHERE outcome='unknown' AND id!=?", (attempt["id"],)):
        linked = list_retry.resolved(ledger.db, old["id"])
        if linked is None and list_retry.available(ledger.db) and ledger.db.execute(
                "SELECT 1 FROM jilin_in_place_list_retries WHERE original_attempt=? AND retry_attempt=?",
                (old["id"], attempt["id"])).fetchone():
            linked = list_retry.recorded(ledger.db, old["id"], finished=False)
        if linked is not None:
            others.add(linked[:2])
            continue
        receipt = _incomplete_receipt(ledger, old["id"])
        if receipt is None and allowed_held_first_page and old["id"] == HELD_FIRST_PAGE[2]:
            (run, sequence, _), _ = held_first_page(ledger.db, state, PAGE_VIEW_APPROVAL, old["id"], verify_events=True)
            others.add((run, sequence))
            continue
        if receipt is None or not receipt["approval"].strip():
            raise ValueError("review_incomplete_other_unknown")
        entry = json.loads(receipt["entry_json"])
        request = ledger.db.execute("SELECT * FROM production_requests WHERE run=? AND sequence=? AND attempt_id=? "
                                    "AND outcome='unknown'", (receipt["run"], receipt["sequence"], old["id"])).fetchone()
        nested = entry.get("incomplete_target") or {}
        decisions = {ISOLATE_INCOMPLETE: INCOMPLETE_ISOLATION, ISOLATE_RECOLLECTION: RECOLLECTION_ISOLATION,
                     FIRST_PAGE_DECISION: INCOMPLETE_ISOLATION,
                     PROOF_UNKNOWN_DECISION: INCOMPLETE_ISOLATION, RECOLLECT_PAGE_TIMEOUT: INCOMPLETE_ISOLATION}
        if (request is None or decisions.get(entry.get("decision")) != entry.get("reason")
                or entry.get("decision") not in decisions or entry.get("no_original") is not True
                or entry.get("attempt") != old["id"] or entry.get("reviewed_attempt") != _attempt_facts(old)
                or any(nested.get(key) != value for key, value in _target_facts(request).items())):
            raise ValueError("review_incomplete_other_unknown")
        others.add((receipt["run"], receipt["sequence"]))
    if any((row["run"], row["sequence"]) not in others | {(target["run"], target["sequence"])}
           for row in ledger.db.execute("SELECT run,sequence FROM production_requests WHERE outcome='unknown'")):
        raise ValueError("review_incomplete_other_unknown")


def _proof_attempt_no_original(ledger, instance, row, *, quarantined=False):
    attempt_id, scope, identity = (row[field] for field in ("id", "scope", "identity_key"))
    attempt_slot = f"attempt_{attempt_id}"
    if (ledger.db.execute("SELECT 1 FROM production_sample_pages WHERE identity_key=? UNION ALL "
                          "SELECT 1 FROM file_tombstones WHERE identity_key=?", (identity, identity)).fetchone()
            or ledger._table_exists("production_quarantine_acceptances") and ledger.db.execute(
                "SELECT 1 FROM production_quarantine_acceptances WHERE attempt_id=?", (attempt_id,)).fetchone()):
        raise ValueError("review_attempt_has_original")
    for name in ("original", "responses", "quarantine", "samples"):
        root = instance / name
        directory = root / row["dataset"] / row["period"]
        if root.resolve() != root or directory.resolve() != directory or directory.exists() and not directory.is_dir():
            raise ValueError("review_attempt_has_original")
        if directory.exists() and any(path.name == scope or (path.name == attempt_slot and not (
                                      quarantined and name == "quarantine")) or path.name.startswith(attempt_slot + ".")
                                      for path in directory.iterdir()):
            raise ValueError("review_attempt_has_original")
        if any(entry.get("identity_key") == identity or entry.get("scope") in (scope, attempt_slot)
               or str(entry.get("scope", "")).startswith(attempt_slot + ".")
               or attempt_id in (entry.get("attempt_id"), entry.get("source_attempt_id"))
               for _, entry in _jsonl(root / "manifest.jsonl", missing_ok=True)
               if not (quarantined and name == "quarantine" and entry.get("scope") == attempt_slot)):
            raise ValueError("review_attempt_has_original")


def _proof_recovery(ledger, row, plan, prefix_pages, *, prior=(), restart=False, charged=0):
    previous = plan.get("last_recovery") or {}
    consecutive = previous.get("consecutive", 0) + 1 if previous.get("prefix_pages") == prefix_pages else 1
    restarts = 0
    if restart:
        moment = datetime.fromtimestamp(row["finished_at"], CHINA)
        day = moment.replace(hour=0, minute=0, second=0, microsecond=0)
        if ledger._table_exists("jilin_unknown_attempt_reviews"):
            for receipt in ledger.db.execute(
                    "SELECT r.entry_json FROM jilin_unknown_attempt_reviews r JOIN attempts a ON a.id=r.attempt_id "
                    "WHERE a.dataset=? AND a.finished_at>=? AND a.finished_at<? AND a.id<? AND r.approval=?",
                    (row["dataset"], day.timestamp(), (day + timedelta(days=1)).timestamp(), row["id"], PAGE_VIEW_APPROVAL)):
                entry = json.loads(receipt["entry_json"])
                restarts += int(entry.get("decision") == PROOF_UNKNOWN_DECISION and entry.get("resume_page") is not True)
        restarts += 1
    consecutive = max(consecutive, len(prior) + 1)
    return {"attempt": row["id"], "prefix_pages": prefix_pages, "consecutive": consecutive, "daily_restarts": restarts,
            "charged_retries": 0 if restart else plan.get("last_recovery", {}).get("charged_retries", 0) + charged,
            "alert": consecutive >= 2 or restarts >= 4}


def _proof_zero_total(ledger, instance, row, spec, page, size):
    contract = spec.source["decoder_contract"]
    if page <= 1 or contract.get("shape") != "mybatis_page":
        raise ValueError("review_zero_total_spec_not_supported")
    raw, digest = _original(instance, "jilin", row)
    quarantine = instance / "quarantine" / row["dataset"] / row["period"] / f"attempt_{row['id']}"
    payload = json.loads(raw)
    data = payload.get("data") if isinstance(payload, dict) else None
    business = payload.get(contract.get("status_field", "status")) if isinstance(payload, dict) else None
    if (not isinstance(data, dict) or type(business) not in (str, int) or business not in contract["success_statuses"]
            or payload.get("success") is False or data.get("records") != []
            or any(type(data.get(key)) is not int or data[key] != value for key, value in
                   {"current": page, "size": size, "total": 0, "pages": 0}.items())
            or set(quarantine.iterdir()) != {quarantine / (digest + ".bin")}):
        raise ValueError("review_zero_total_payload_mismatch")
    targets = ledger.db.execute("SELECT * FROM production_requests WHERE attempt_id=? AND charged=1",
                                (row["id"],)).fetchall()
    if len(targets) != 1:
        raise ValueError(REQUEST_EVIDENCE_MISMATCH)
    target, = targets
    if ((target["method"], target["path"], target["outcome"], target["http_status"], target["reason"])
            != ("POST", LIST_QUERY, "finished", 200, None) or target["ended_at"] is None
            or not row["started_at"] <= target["started_at"] <= target["ended_at"] <= row["finished_at"]):
        raise ValueError(REQUEST_EVIDENCE_MISMATCH)
    events = [event for _, event in _jsonl(instance / "evidence/production_requests.jsonl")
              if (event.get("run"), event.get("sequence")) == (target["run"], target["sequence"])
              and event.get("event") in ("business_request", "business_response", "business_aborted")]
    if (len(events) != 2 or [event.get("event") for event in events] != ["business_request", "business_response"]
            or any(event.get("official_attempt_id") != row["id"] or event.get("navigation_stage") is not None
                   for event in events)):
        raise ValueError(REQUEST_EVIDENCE_MISMATCH)
    request, response = events
    if ((request.get("method"), request.get("path")) != ("POST", LIST_QUERY)
            or (response.get("source"), response.get("outcome"), response.get("http_status"),
                str(response.get("business_status"))) != ("request_handler", "finished", 200, str(business))
            or any(response.get(key) is not True for key in ("headers_received", "finish_confirmed", "response_complete"))):
        raise ValueError(REQUEST_EVIDENCE_MISMATCH)
    return {**_target_facts(target), "sha256": digest, "total": 0, "records": 0}


def _validate_refunded_filter_page(ledger, instance, province, state, plan, attempt, approval, *, zero_total=False):
    from .contracts import TaskIdentity
    from .production_jilin_filter_coverage import (PAGED_OPTION_DATASETS, _replay_query, _scope_paths,
                                                   archived_responses, evidence_directory, proof_retry_attempts,
                                                   proof_scope, tree_from_survey)
    from .production_jilin_filter_trial import _next_query, _trial_id
    from .spec import scope_key

    error = "review_refunded_filter_page_mismatch"
    if ledger.unsettled() or pending_requests(ledger) or state.blocked() or state.read("page_cursor"):
        raise ValueError("production_unsettled_requires_review")
    row = ledger.db.execute("SELECT a.*,i.identity_key,i.identity_json FROM attempts a JOIN attempt_identities i "
                            "ON i.attempt_id=a.id WHERE a.id=?", (attempt,)).fetchone()
    handoff = ensure_receipt(ledger, province)
    expected = ("collect", "failed", ZERO_TOTAL_FAILURE, 200, None) if zero_total else (
        "collect", "not_sent", "production_site_unavailable", None, None)
    if (approval != PAGE_VIEW_APPROVAL or row is None or row["dataset"] not in PAGED_OPTION_DATASETS
            or row["dataset"] not in handoff["scope"] or row["finished_at"] is None
            or (row["kind"], row["outcome"], row["reason"], row["http_status"], row["business_status"])
            != expected):
        raise ValueError(error)
    dataset, period, scope = row["dataset"], row["period"], row["scope"]
    spec = validate_scope(province, [dataset])[dataset]
    if (spec.period["kind"] != "day" or spec.scopes or spec.documents is not None
            or (spec.request.get("method"), spec.request.get("path")) != ("POST", LIST_QUERY)):
        raise ValueError(error)
    proof_id = _trial_id(spec, period, restarted_unknown=plan.get("restarted_unknown"),
                         restarted_unsent=plan.get("restarted_unsent"))
    if ((plan.get("status"), plan.get("reason"), plan.get("period"), plan.get("proof_id"), plan.get("approval"))
            != ("review", row["reason"], period, proof_id, approval) or plan.get("inventory_only")
            or not plan.get("native") or not plan.get("queries")):
        raise ValueError(error)
    evidence = evidence_directory(instance)
    pending = _next_query(spec, plan, evidence)
    if pending is None:
        raise ValueError(error)
    selection, page, survey = pending
    prior = tuple(item for item in proof_retry_attempts(ledger, dataset, period, scope, proof_id) if item != attempt)
    current = tuple(item["id"] for item in ledger.db.execute(
        "SELECT id FROM attempts WHERE (dataset,period,scope)=(?,?,?) ORDER BY id", (dataset, period, scope)))
    size = spec.request["pagination"]["page_size"]
    prior_retry = {"_jilin_filter_retry_after": prior[-1]} if prior else {}
    identity = TaskIdentity("jilin", handoff["account_alias"], dataset, {"kind": "day", "label": period},
                            {**selection, **prior_retry, "_page_size": size, "_jilin_filter_proof": proof_id}, page)
    if (scope != collection_page_scope(proof_scope(proof_id, selection), page) or current != (*prior, attempt)
            or (row["identity_key"], row["identity_json"]) != (identity.key, canonical(identity.document()).decode())
            or ledger.db.execute("SELECT 1 FROM released_attempts WHERE attempt_id=?", (attempt,)).fetchone()):
        raise ValueError(error)
    if zero_total:
        if plan["queries"].get(scope_key(selection), {}).get("total", 0) <= 0:
            raise ValueError("review_zero_total_prefix_missing")
        target = _proof_zero_total(ledger, instance, row, spec, page, size)
    else:
        wire = ledger.db.execute("SELECT * FROM production_requests WHERE attempt_id=? AND outcome='unavailable'",
                                 (attempt,)).fetchall()
        if (len(wire) != 1 or (wire[0]["method"], wire[0]["path"], wire[0]["charged"], wire[0]["http_status"])
                != ("POST", LIST_QUERY, 0, None) or wire[0]["reason"] not in REFUNDED_NETWORK_FAILURES):
            raise ValueError(error)
        _period_requests(ledger, instance, {attempt: row}, attempt, refunded_current=True)
        target = _target_facts(wire[0])
    _proof_attempt_no_original(ledger, instance, row, quarantined=zero_total)
    views = {scope_key(view): view for view in _scope_paths(tree_from_survey(json.loads(survey)))} | {"": {}}
    response_refs = archived_responses(instance)
    references = []
    for key, query in plan["queries"].items():
        replay = _replay_query(spec, evidence, period, key, query["pages"], selection=views[key], proof_id=proof_id,
                               ledger=ledger, response_refs=response_refs)
        if ((replay["total"], replay["page_size"], max(1, (query["total"] + size - 1) // size))
                != (query["total"], size, query["expected"]) or any(
                    item["reported_total"] != query["total"] or len(item["rows"]) != min(
                        size, max(0, query["total"] - (item["number"] - 1) * size)) for item in replay["pages"])):
            raise ValueError(error)
        references.extend(query["pages"])
    return {"attempt": attempt, "dataset": dataset, "period": period, "scope": scope, "proof_id": proof_id,
            "decision": RESUME_ZERO_TOTAL_PROOF if zero_total else RESUME_REFUNDED_PROOF,
            "no_original": not zero_total, "next_page": page,
            "max_queries": plan["max_queries"], "reviewed_attempt": _attempt_facts(row), "target": target,
            "verified_prefix_pages": len(references), "verified_prefix_sha256": hashlib.sha256(canonical(references)).hexdigest(),
            "consecutive_retries": len(prior) + 1,
            "recovery": _proof_recovery(ledger, row, plan, len(references), prior=prior, charged=target["charged"])}


def _resume_refunded_filter_page(path, instance, province, state, attempt, approval, record, *, zero_total=False):
    from .production_jilin_filter_trial import TRIALS

    with state._edit_state_map(TRIALS) as plans, closing(Ledger(path)) as ledger, ledger.db:
        ledger.db.execute("BEGIN IMMEDIATE")
        row = ledger.db.execute("SELECT dataset FROM attempts WHERE id=?", (attempt,)).fetchone()
        dataset = row["dataset"] if row else None
        plan = plans.get(dataset, {})
        prior = _companion_receipt(ledger, attempt)
        if prior is not None and plan.get("status") == "pending":
            entry = json.loads(prior["entry_json"])
            if (prior["approval"] == approval == PAGE_VIEW_APPROVAL
                    and entry.get("decision") == (RESUME_ZERO_TOTAL_PROOF if zero_total else RESUME_REFUNDED_PROOF)
                    and (plan.get("proof_id"), plan.get("last_recovery")) == (entry.get("proof_id"), entry.get("recovery"))
                    and entry.get("recovery") is not None and not state.blocked() and not ledger.unsettled()
                    and not pending_requests(ledger) and not ledger.db.execute(
                        "SELECT 1 FROM attempts WHERE (dataset,period,scope)=(?,?,?) AND id>?",
                        (dataset, entry["period"], entry["scope"], attempt)).fetchone()):
                return {"reviewed": entry, "proof_status": "pending"}
            raise ValueError("review_refunded_filter_receipt_mismatch")
        entry = _validate_refunded_filter_page(ledger, instance, province, state, plan, attempt, approval,
                                               zero_total=zero_total)
        if prior is None:
            record()
            ledger.db.execute(REVIEW_RECEIPTS)
            ledger.db.execute("INSERT INTO jilin_attempt_reviews VALUES(?,?,?)", (attempt, canonical(entry).decode(), approval))
        elif (prior["approval"], json.loads(prior["entry_json"])) != (approval, entry):
            raise ValueError("review_refunded_filter_receipt_mismatch")
        ledger.db.commit()
        plans[dataset] = {**plan, "status": "pending", "reason": None, "last_recovery": entry["recovery"]}
    state.event("filter_zero_total_page_reviewed" if zero_total else "filter_refunded_page_reviewed", approval=approval, **entry)
    if entry["recovery"]["alert"]:
        state.event("jilin_filter_recovery_alert", dataset=dataset, period=entry["period"], **entry["recovery"])
    return {"reviewed": entry, "proof_status": "pending"}


def _restart_filter_proof_unknown(path, instance, province, state, attempt, approval, record, *, automatic=False):
    from .contracts import TaskIdentity
    from .production_jilin_filter_coverage import (_replay_query, _scope_paths, archived_responses, evidence_directory,
                                                   proof_retry_attempts, proof_scope, tree_from_survey)
    from .production_jilin_filter_trial import TRIALS, _next_query, _trial_id
    from .spec import scope_key

    if not automatic and attempt != PROOF_UNKNOWN[2]:
        raise ValueError("review_proof_unknown_attempt_mismatch")
    with state._edit_state_map(TRIALS) as plans, closing(Ledger(path)) as ledger, ledger.db:
        ledger.db.execute("BEGIN IMMEDIATE")
        if ledger.unsettled() or pending_requests(ledger) or state.read("page_cursor") is not None:
            raise ValueError("production_unsettled_requires_review")
        if not automatic:
            held_proof_unknown(ledger.db, state, approval, verify_events=True)
        row = ledger.db.execute("SELECT a.*,i.identity_key,i.identity_json FROM attempts a JOIN attempt_identities i "
                                "ON i.attempt_id=a.id WHERE a.id=?", (attempt,)).fetchone()
        handoff = ensure_receipt(ledger, province)
        if (row is None or row["dataset"] not in handoff["scope"]
                or (row["kind"], row["outcome"], row["reason"], row["http_status"], row["business_status"]) != (
                    "collect", "unknown", UNKNOWN_REQUEST, None, None)
                or automatic and row["id"] != ledger.db.execute("SELECT MAX(id) FROM attempts").fetchone()[0]):
            raise ValueError("review_proof_unknown_attempt_mismatch")
        dataset, period = row["dataset"], row["period"]
        spec = validate_scope(province, [dataset])[dataset]
        if (spec.period["kind"] != "day" or spec.scopes or spec.documents is not None
                or (spec.request.get("method"), spec.request.get("path")) != ("POST", LIST_QUERY)):
            raise ValueError("review_proof_unknown_spec_not_supported")
        size = spec.request["pagination"]["page_size"]
        replacement = _trial_id(spec, period, restarted_unknown=attempt)
        plan = plans.get(dataset, {})
        budget = plan.get("max_queries")
        if type(budget) is not int or not 2 <= budget <= 1000 or not automatic and budget != 512:
            raise ValueError("review_proof_unknown_plan_mismatch")
        new_plan = {"status": "pending", "proof_id": replacement, "period": period, "approval": approval,
                    "max_queries": budget, "queries": {}, "native": None, "dirty": False, "restarted_unknown": attempt}
        receipt = _incomplete_receipt(ledger, attempt)
        past_entry = json.loads(receipt["entry_json"]) if receipt is not None else None
        if receipt is not None and (receipt["approval"] != approval or past_entry.get("decision") != PROOF_UNKNOWN_DECISION
                or past_entry.get("replacement_proof_id") != (past_entry.get("proof_id") if past_entry.get("resume_page") else replacement)
                or past_entry.get("scope") != row["scope"]
                or (past_entry.get("automatic_timeout") is True) != automatic):
            raise ValueError("review_proof_unknown_receipt_mismatch")
        if receipt is not None and (plan == {**new_plan, **({"last_recovery": past_entry["recovery"]}
                                                              if "recovery" in past_entry else {})}
                or past_entry.get("resume_page") and (plan.get("status"), plan.get("proof_id"), plan.get("last_recovery"))
                == ("pending", past_entry["proof_id"], past_entry["recovery"])):
            return {"reviewed": past_entry, "proof_status": "pending"}
        proof_id = _trial_id(spec, period, restarted_unknown=plan.get("restarted_unknown"),
                             restarted_unsent=plan.get("restarted_unsent"))
        if (plan.get("status"), plan.get("reason"), plan.get("period"), plan.get("proof_id"), plan.get("approval")) != (
                "review", UNKNOWN_REQUEST, period, proof_id, approval) or plan.get("inventory_only"):
            raise ValueError("review_proof_unknown_plan_mismatch")
        evidence = evidence_directory(instance)
        pending = _next_query(spec, plan, evidence)
        if pending is None:
            raise ValueError("review_proof_unknown_plan_mismatch")
        selection, page, survey = pending
        retries = tuple(item for item in proof_retry_attempts(ledger, dataset, period, row["scope"], proof_id)
                        if item != attempt)
        recorded = tuple(item["id"] for item in ledger.db.execute(
            "SELECT id FROM attempts WHERE (dataset,period,scope)=(?,?,?) ORDER BY id", (dataset, period, row["scope"])))
        retry_dimension = {"_jilin_filter_retry_after": retries[-1]} if retries else {}
        identity = TaskIdentity("jilin", handoff["account_alias"], dataset, {"kind": "day", "label": period},
                                {**selection, **retry_dimension, "_page_size": size, "_jilin_filter_proof": proof_id}, page)
        if (row["scope"] != collection_page_scope(proof_scope(proof_id, selection), page)
                or recorded != (*retries, attempt)
                or (row["identity_key"], row["identity_json"]) != (identity.key, canonical(identity.document()).decode())
                or ledger.db.execute("SELECT 1 FROM released_attempts WHERE attempt_id=?", (attempt,)).fetchone()):
            raise ValueError("review_proof_unknown_identity_mismatch")
        target, stop_at = _reviewed_request(ledger, instance, row, spec, first_page=page == 1)
        counts = None
        if automatic:
            _active_timeout_hold(state, row, target, stop_at, approval, proof=True)
            counts = list_timeout_counts(ledger, instance, target)
            if list_timeout_threshold_reached(counts):
                raise ValueError("review_list_timeout_threshold")
        elif (selection or page != 135 or set(plan["queries"]) != {""} or plan.get("dirty") is not False
                or plan["queries"][""]["total"] != 29376):
            raise ValueError("review_proof_unknown_plan_mismatch")
        _only_reviewable_unknown(ledger, state, row, target, stop_at, approved_first_page=True,
                                 allowed_held_first_page=not automatic)
        _proof_attempt_no_original(ledger, instance, row)
        views = {"": {}}
        if survey is not None:
            views.update((scope_key(view), view) for view in _scope_paths(tree_from_survey(json.loads(survey))))
        response_refs = archived_responses(instance)
        for key, query in plan["queries"].items():
            if key not in views:
                raise ValueError("review_proof_unknown_prefix_mismatch")
            prior_pages = _replay_query(spec, evidence, period, key, query["pages"], selection=views[key],
                                        proof_id=proof_id, ledger=ledger, response_refs=response_refs)
            if (prior_pages["total"], prior_pages["page_size"], max(1, (query["total"] + size - 1) // size)) != (
                    query["total"], size, query["expected"]) or any(
                    item["reported_total"] != query["total"] or len(item["rows"]) != min(
                        size, max(0, query["total"] - (item["number"] - 1) * size)) for item in prior_pages["pages"]):
                raise ValueError("review_proof_unknown_prefix_mismatch")
        references = [ref for query in plan["queries"].values() for ref in query["pages"]]
        resume = automatic and bool(references)
        recovery = _proof_recovery(ledger, row, plan, len(references), prior=retries, restart=not resume,
                                   charged=target["charged"])
        entry = {"attempt": attempt, "dataset": dataset, "period": period, "scope": row["scope"],
                 "decision": PROOF_UNKNOWN_DECISION, "reason": INCOMPLETE_ISOLATION, "no_original": True,
                 "reviewed_attempt": _attempt_facts(row), "incomplete_target": target, "identity_key": identity.key,
                 "proof_id": proof_id, "replacement_proof_id": proof_id if resume else replacement, "max_queries": budget,
                 "verified_prefix_pages": len(references), "verified_prefix_sha256": hashlib.sha256(canonical(references)).hexdigest()}
        if automatic:
            entry.update(automatic_timeout=True, timeout_counts=counts, recovery=recovery, resume_page=resume, next_page=page)
        if resume:
            new_plan = {**plan, "status": "pending", "reason": None}
        if automatic:
            new_plan["last_recovery"] = recovery
        if receipt is None:
            record()
            ledger.db.execute(UNKNOWN_REVIEW_RECEIPTS)
            ledger.db.execute("INSERT INTO jilin_unknown_attempt_reviews VALUES(?,?,?,?,?)",
                              (attempt, target["run"], target["sequence"], canonical(entry).decode(), approval))
        elif json.loads(receipt["entry_json"]) != entry:
            raise ValueError("review_proof_unknown_receipt_mismatch")
        if resume:
            companion = _companion_receipt(ledger, attempt)
            if companion is None:
                ledger.db.execute(REVIEW_RECEIPTS)
                ledger.db.execute("INSERT INTO jilin_attempt_reviews VALUES(?,?,?)", (attempt, canonical(entry).decode(), approval))
            elif (companion["approval"], json.loads(companion["entry_json"])) != (approval, entry):
                raise ValueError("review_proof_unknown_receipt_mismatch")
        ledger.db.commit()
        plans[dataset] = new_plan
    state.event("filter_proof_unknown_reviewed", approval=approval, **entry)
    if automatic and recovery["alert"]:
        state.event("jilin_filter_recovery_alert", dataset=dataset, period=period, **recovery)
    return {"reviewed": entry, "proof_status": "pending"}


def _validate_first_page(ledger, instance, province, state, attempt_id, approval, *, automatic=False):
    handoff = ensure_receipt(ledger, province)
    if ledger.unsettled() or pending_requests(ledger):
        raise ValueError("production_unsettled_requires_review")
    attempt = ledger.db.execute("SELECT a.*,i.identity_key,i.identity_json FROM attempts a "
                                "JOIN attempt_identities i ON i.attempt_id=a.id WHERE a.id=?", (attempt_id,)).fetchone()
    if attempt is None or attempt["dataset"] not in handoff["scope"]:
        raise ValueError("review_first_page_attempt_mismatch")
    dataset, period = attempt["dataset"], attempt["period"]
    spec = validate_scope(province, [dataset])[dataset]
    pagination = spec.request.get("pagination", {})
    if (spec.period["kind"] != "day" or spec.period.get("daily") or spec.scopes or spec.documents is not None
            or spec.request.get("path") != LIST_QUERY or spec.response.get("kind", "json") != "json"
            or not pagination.get("total") or paging.first_page(pagination) != 1):
        raise ValueError("review_first_page_spec_not_supported")
    sizes = ledger.page_sizes(dataset, period)
    if len(sizes) != 1:
        raise ValueError("review_period_page_size_unproven")
    spec = Engine._sized(spec, sizes[0])
    identity = task_identity(province.id, handoff["account_alias"], spec, period, "", page=1)
    if ((identity.key, canonical(identity.document()).decode()) != (attempt["identity_key"], attempt["identity_json"])
            or ledger.legacy_states(identity.key) or not ledger.consumed_identity(identity.key)
            or ledger.db.execute("SELECT 1 FROM attempts a LEFT JOIN attempt_identities i ON i.attempt_id=a.id "
                                 "WHERE a.id!=? AND ((a.dataset,a.period)=(?,?) OR i.identity_key=?) "
                                 "AND a.kind IN ('collect','sample') AND a.outcome!='not_sent' LIMIT 1",
                                 (attempt_id, dataset, period, identity.key)).fetchone()):
        raise ValueError("review_first_page_identity_mismatch")
    task = ledger.task(dataset, period, "")
    cursor = state.read("page_cursor")
    if (task is None or (task["status"], task["reason"], task["artifact_sha256"]) != ("pending", None, None)
            or cursor is not None):
        raise ValueError("review_first_page_task_mismatch")
    target, stop_at = _reviewed_request(ledger, instance, attempt, spec, first_page=True)
    if automatic:
        _active_timeout_hold(state, attempt, target, stop_at, approval)
    else:
        _, hold = held_first_page(ledger.db, state, approval, attempt_id, verify_events=True)
        if target["http_status"] is not None or abs((_event_moment(hold["block"]) - stop_at).total_seconds()) >= 2:
            raise ValueError("review_first_page_attempt_mismatch")
    _only_reviewable_unknown(ledger, state, attempt, target, stop_at, approved_first_page=True)
    _incomplete_no_original(ledger, instance, attempt, "", 1, whole_day=True)
    return {"attempt": attempt_id, "dataset": dataset, "period": period, "scope": "", "attempt_scope": "p0001",
            "decision": FIRST_PAGE_DECISION, "reason": INCOMPLETE_ISOLATION, "no_original": True,
            "next_page": 1, "saved_pages": [], "page_size": sizes[0], "target_not_sent": False,
            "identity_key": identity.key, "incomplete_target": target, "reviewed_attempt": _attempt_facts(attempt),
            "request_fingerprint": request_fingerprint(spec)}


def _review_first_page(path, instance, province, state, attempt, approval, record):
    with closing(Ledger(path)) as ledger, ledger.db:
        ledger.db.execute("BEGIN IMMEDIATE")
        entry = _validate_first_page(ledger, instance, province, state, attempt, approval)
        target = entry["incomplete_target"]
        record()
        ledger.db.execute(UNKNOWN_REVIEW_RECEIPTS)
        ledger.db.execute("INSERT INTO jilin_unknown_attempt_reviews VALUES(?,?,?,?,?)",
                          (attempt, target["run"], target["sequence"], canonical(entry).decode(), approval))
        from .production_jilin_recollect import authorize

        authorize(ledger, {**entry, "decision": DAY_RECOLLECT}, approval)
    state.event("first_page_unknown_reviewed", approval=approval, **entry)
    return {"reviewed": entry, "task_status": "pending"}


def _validate_incomplete(ledger, instance, province, state, attempt_id, *, prior=None, approval=None, automatic=False,
                         fleet_check=None):
    from . import production_jilin_list_retry as list_retry

    handoff = ensure_receipt(ledger, province)
    if ledger.unsettled() or pending_requests(ledger):
        raise ValueError("production_unsettled_requires_review")
    row = ledger.db.execute("SELECT a.*,i.identity_key,i.identity_json FROM attempts a "
                            "JOIN attempt_identities i ON i.attempt_id=a.id WHERE a.id=?", (attempt_id,)).fetchone()
    guard_failure = row is not None and row["reason"] == GUARD_UNKNOWN
    explicit_guard_review = guard_failure and (attempt_id, row["dataset"], row["period"], row["scope"]) == EXPLICIT_GUARD_TIMEOUT_REVIEW
    if guard_failure and ((prior["approval"] if prior is not None else approval) != PAGE_VIEW_APPROVAL
                          or fleet_check is not None or automatic):
        raise ValueError("review_guard_timeout_not_approved")
    block_reason = GUARD_UNKNOWN if guard_failure else UNKNOWN_REQUEST
    held = prior is None and attempt_id == HELD_INCOMPLETE[2] and state.blocked() is None
    if (row is None or row["finished_at"] is None or not row["dataset"] or not row["period"]
            or row["finished_at"] < row["started_at"] or (row["kind"], row["outcome"], row["http_status"],
                row["business_status"], row["reason"]) != ("collect", "unknown", None, None, block_reason)
            or (prior is None and not held and attempt_id != ledger.db.execute("SELECT MAX(id) FROM attempts").fetchone()[0])
            or ledger.db.execute("SELECT 1 FROM released_attempts WHERE attempt_id=?", (attempt_id,)).fetchone()):
        raise ValueError("review_incomplete_attempt_not_eligible")
    dataset, period, scope = row["dataset"], row["period"], ""
    if dataset not in handoff["scope"]:
        raise ValueError("dataset_outside_handoff_scope")
    spec = validate_scope(province, [dataset])[dataset]
    pagination = spec.request.get("pagination", {})
    if (spec.period["kind"] != "day" or spec.period.get("daily") or spec.scopes or spec.documents is not None
            or spec.response.get("kind", "json") != "json" or not pagination.get("total")
            or paging.first_page(pagination) != 1 or not re.fullmatch(r"p[0-9]{4,5}", row["scope"])
            or not rechecks.has_period_matcher(spec)):
        raise ValueError("review_incomplete_spec_not_supported")
    page = int(row["scope"][1:])
    if not 1 < page <= pagination.get("max_pages", 500) or row["scope"] != collection_page_scope(scope, page):
        raise ValueError("review_incomplete_attempt_not_eligible")
    sizes = ledger.page_sizes(dataset, period)
    if len(sizes) != 1:
        raise ValueError("review_period_page_size_unproven")
    spec = Engine._sized(spec, sizes[0])
    account = handoff["account_alias"]
    identity = task_identity(province.id, account, spec, period, scope, page=page)
    if (identity.operation != "query" or identity.file_key or identity.key != row["identity_key"]
            or canonical(identity.document()).decode() != row["identity_json"]
            or ledger.legacy_states(identity.key) or not ledger.consumed_identity(identity.key)):
        raise ValueError("review_incomplete_identity_mismatch")
    task = ledger.task(dataset, period, scope)
    if (task is None or task["artifact_sha256"] is not None or (task["status"], task["reason"]) !=
            (("pending", None) if prior is None else ("failed", INCOMPLETE_ISOLATION))):
        raise ValueError("review_period_task_status_mismatch")
    linked_original = list_retry.predecessor(ledger.db, attempt_id)
    if linked_original is not None and (automatic or held or guard_failure or (spec.request["method"].upper(), spec.request["path"])
                                        != ("POST", LIST_QUERY)):
        raise ValueError("review_incomplete_identity_mismatch")
    earlier, original = {}, None
    for old in ledger.db.execute(
            "SELECT a.*,i.identity_key,i.identity_json,r.attempt_id AS released FROM attempts a "
            "LEFT JOIN attempt_identities i ON i.attempt_id=a.id LEFT JOIN released_attempts r ON r.attempt_id=a.id "
            "WHERE a.kind IN ('collect','sample') AND a.id!=? AND ((a.dataset=? AND a.period=? AND "
            "(a.id>? OR a.scope=?)) OR i.identity_key=?)",
            (attempt_id, dataset, period, attempt_id, row["scope"], identity.key)):
        if old["id"] == linked_original:
            original = old
            continue
        if (old["id"] > attempt_id or old["finished_at"] is None or old["released"] is not None
                or (old["dataset"], old["period"], old["scope"], old["outcome"], old["http_status"],
                    old["business_status"], old["identity_key"], old["identity_json"]) != (
                        dataset, period, row["scope"], "not_sent", None, None, identity.key, row["identity_json"])):
            raise ValueError("review_incomplete_identity_mismatch")
        earlier[old["id"]] = old
    if earlier:
        _period_requests(ledger, instance, earlier, attempt_id)
    interrupted_retry = attempt_id == INTERRUPTED_LIST_RETRY[0]
    checkpoint = None
    if interrupted_retry:
        checkpoint = list_retry.authorized_target(ledger.db, attempt_id)
        if ((attempt_id, dataset, period, row["scope"]) != INTERRUPTED_LIST_RETRY
                or (prior["approval"] if prior is not None else approval) != PAGE_VIEW_APPROVAL
                or automatic or held or guard_failure or linked_original is not None or fleet_check is not None
                or checkpoint is None or checkpoint["retry_attempt"] is not None or checkpoint["failure"] != "failed"
                or ledger._table_exists("jilin_day_recollection_attempts") and ledger.db.execute(
                    "SELECT 1 FROM jilin_day_recollection_attempts WHERE attempt_id=?", (attempt_id,)).fetchone()):
            raise ValueError("review_interrupted_list_retry_not_eligible")
    target, stop_at = _reviewed_request(ledger, instance, row, spec, paired_retry=linked_original is not None,
                                        guard_failure=guard_failure, checkpoint=checkpoint, interrupted_retry=interrupted_retry)
    pair = {}
    if interrupted_retry:
        matches = [(line, event["at"]) for line, event in _jsonl(state.root / "events.jsonl", missing_ok=True)
                   if (event.get("phase"), event.get("reason"), event.get("active")) == (
                       "block_ignored", "internal_error", UNKNOWN_REQUEST)
                   and 0 < _event_moment(event).timestamp() - row["finished_at"] <= 10
                   and abs((_event_moment(event) - stop_at).total_seconds()) < 2]
        if len(matches) != 1:
            raise ValueError(REQUEST_EVIDENCE_MISMATCH)
        counts = (list_timeout_counts(ledger, instance, target) if prior is None else
                  json.loads(prior["entry_json"])["timeout_counts"])
        if prior is None and list_timeout_threshold_reached(counts):
            raise ValueError("review_list_timeout_threshold")
        pair = {"interrupted_retry": {"internal_error_line": matches[0][0], "internal_error_at": matches[0][1]},
                "timeout_counts": counts}
    if guard_failure:
        counts = (list_timeout_counts(ledger, instance, target) if prior is None else
                  json.loads(prior["entry_json"])["timeout_counts"])
        if prior is None and counts["guard_last_hour"] != 1 and not explicit_guard_review:
            raise ValueError("review_guard_timeout_repeated")
        pair = {"block_reason": GUARD_UNKNOWN, "timeout_counts": counts}
        if explicit_guard_review:
            pair["explicit_guard_timeout_review"] = True
        if cooldown := guard_timeout_cooldown(target, counts):
            pair["guard_timeout_cooldown"] = cooldown
    if linked_original is not None:
        if original is None:
            raise ValueError("review_incomplete_identity_mismatch")
        checkpoint = list_retry.authorized_target(ledger.db, linked_original)
        original_target, _ = _reviewed_request(ledger, instance, original, spec, checkpoint=checkpoint)
        if (original_target["run"] != target["run"] or original_target["sequence"] >= target["sequence"]
                or original_target["response_line"] >= target["request_line"]):
            raise ValueError(REQUEST_EVIDENCE_MISMATCH)
        _incomplete_no_original(ledger, instance, original, scope, page)
        counts = (list_timeout_counts(ledger, instance, target) if prior is None else
                  json.loads(prior["entry_json"])["timeout_counts"])
        if prior is None and fleet_check is None and list_timeout_threshold_reached(counts):
            raise ValueError("review_list_timeout_threshold")
        pair = {"linked_retry_original": original_target, "timeout_counts": counts}
    if fleet_check is not None:
        counts = pair.get("timeout_counts") or list_timeout_counts(ledger, instance, target)
        pair.update(timeout_counts=counts, timeout_cooldown=validate_cooldown(ledger, target, counts, fleet_check, approval))
    elif prior is not None:
        previous = json.loads(prior["entry_json"])
        if "timeout_cooldown" in previous:
            pair.update(timeout_counts=previous["timeout_counts"], timeout_cooldown=previous["timeout_cooldown"])
    if automatic:
        _active_timeout_hold(state, row, target, stop_at, approval)
    _only_reviewable_unknown(ledger, state, row, target, stop_at,
                             approved_first_page=automatic or guard_failure or interrupted_retry or fleet_check is not None
                             or "timeout_cooldown" in pair,
                             linked_original=linked_original)
    _incomplete_no_original(ledger, instance, row, scope, page)
    prefix, total = _period_prefix(ledger, instance, province.id, account, spec, period, scope, page,
                                  include_identities=True)
    cursor, cursor_sha256 = _state_snapshot(state, "page_cursor")
    block, block_sha256 = _state_snapshot(state, "block")
    if held:
        hold = held_incomplete(ledger.db, state, approval, verify_events=True)
        if cursor is not None or (target["run"], target["sequence"], attempt_id) != HELD_INCOMPLETE:
            raise ValueError("review_held_incomplete_state_mismatch")
        cursor, cursor_sha256 = _state_snapshot(state, HELD_CURSOR)
        block, block_sha256 = hold["block"], hold["block_sha256"]
    matched = cursor and (cursor.get("dataset"), cursor.get("period"), cursor.get("scope")) == (dataset, period, scope)
    common = {"attempt": attempt_id, "dataset": dataset, "period": period, "scope": scope, "attempt_scope": row["scope"],
              "identity_key": identity.key, "reason": INCOMPLETE_ISOLATION, "category": "unknown", "no_original": True,
              "next_page": page, "page_size": sizes[0], "reported_total": total, "saved_pages": prefix,
              "incomplete_target": target, "reviewed_attempt": _attempt_facts(row), **pair}
    if prior is None:
        if (block is None or (block.get("reason"), block.get("category"), block.get("keepalive_allowed"),
                             block.get("http_status"), block.get("business_status"), block.get("dataset")) !=
                (block_reason, "unknown", False, None, None, None)
                or abs((_event_moment(block) - stop_at).total_seconds()) >= 2):
            raise ValueError("review_incomplete_block_mismatch")
        saved = [{key: item[key] for key in ("page", "sha256", "records")} for item in prefix]
        if (not matched or (cursor.get("page"), cursor.get("page_size"), cursor.get("pages"),
                           cursor.get("records"), cursor.get("reported_total"), cursor.get("new_items")) !=
                (page, sizes[0], saved, sum(item["records"] for item in saved), total, 0)
                or "jilin_day_recollect" in cursor):
            raise ValueError("review_incomplete_cursor_mismatch")
        return {**common, **({"held_cursor": HELD_CURSOR} if held else {}),
                "decision": ISOLATE_INCOMPLETE, "block_sha256": block_sha256, "cursor_sha256": cursor_sha256,
                "block_canonical_sha256": hashlib.sha256(canonical(block)).hexdigest()}
    if block is not None or matched:
        raise ValueError("review_incomplete_ack_and_cursor_required")
    if (not prior["approval"].strip() or (prior["run"], prior["sequence"]) != (target["run"], target["sequence"])):
        raise ValueError("review_attempt_receipt_mismatch")
    previous = json.loads(prior["entry_json"])
    if (not isinstance(previous, dict) or previous.get("decision") != ISOLATE_INCOMPLETE
            or any(previous.get(key) != value for key, value in common.items())):
        raise ValueError("review_attempt_receipt_mismatch")
    event = {"phase": UNKNOWN_REVIEW_PHASE, "approval": prior["approval"], **previous}
    matches = [item for _, item in _jsonl(state.root / "events.jsonl", missing_ok=True)
               if item.get("phase") == UNKNOWN_REVIEW_PHASE and item.get("attempt") == attempt_id]
    if matches != [event]:
        raise ValueError("review_attempt_event_mismatch")
    if _day_recollect_receipt(ledger, attempt_id) is not None:
        raise ValueError("review_period_recollect_already_authorized")
    from .production_jilin_recollect import request_fingerprint
    return {**common, "decision": DAY_RECOLLECT, "target_not_sent": False, "attempt_reason": block_reason,
            "request_fingerprint": request_fingerprint(spec)}


def _active_timeout_hold(state, attempt, target, stop_at, approval, *, proof=False):
    block = state.blocked()
    hold = (state.read("dataset_holds") or {}).get(attempt["dataset"], {})
    pattern = r"jlproof_[0-9a-f]{32}\.p[0-9]{4,5}" if proof else r"p[0-9]{4,5}"
    if (approval != PAGE_VIEW_APPROVAL or not block or not re.fullmatch(pattern, attempt["scope"])
            or (target["method"], target["path"]) != ("POST", LIST_QUERY)
            or (hold.get("status"), hold.get("reason"), hold.get("attempt_id"), hold.get("period"),
                hold.get("approval"), hold.get("block")) != (
                    "paused", LIST_TIMEOUT_HOLD, attempt["id"], attempt["period"], approval, block)
            or (block.get("reason"), block.get("category"), block.get("keepalive_allowed"), block.get("http_status"),
                block.get("business_status")) != (UNKNOWN_REQUEST, "unknown", False, None, None)
            or abs((_event_moment(block) - stop_at).total_seconds()) >= 2):
        raise ValueError("review_list_timeout_hold_mismatch")


def list_timeout_counts(ledger, instance, target, *, pending_retry=False, as_of=None):
    from . import production_jilin_list_retry as list_retry

    target = dict(target)
    end = target["ended_at"] if as_of is None else as_of
    day = datetime.fromtimestamp(end, CHINA).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    hour = end - 3600
    rows = ledger.db.execute(
        "SELECT r.run,r.sequence,r.ended_at,r.http_status,r.attempt_id,r.reason FROM production_requests r "
        "JOIN attempts a ON a.id=r.attempt_id "
        "WHERE r.ended_at BETWEEN ? AND ? AND (r.method,r.path,r.outcome,r.charged)=(?,?,'unknown',1) "
        "AND r.reason IN (?,?) AND (r.http_status=200 OR r.http_status IS NULL) "
        "AND (a.kind,a.outcome,a.reason)=('collect','unknown',r.reason)",
        (min(hour, day), end, "POST", LIST_QUERY, UNKNOWN_REQUEST, GUARD_UNKNOWN),
    ).fetchall()
    candidates = {(row["run"], row["sequence"]): row for row in rows}
    outcomes, guard_moments = {}, {}
    guard_candidates = {row["attempt_id"]: row["run"] for row in rows if row["reason"] == GUARD_UNKNOWN}
    for _, event in _jsonl(instance / "evidence/production_requests.jsonl"):
        if event.get("event") == "jilin_browser_guard_failure":
            owner, run = event.get("official_attempt_id"), event.get("run")
            if owner in guard_candidates and guard_candidates[owner] == run:
                guard_moments.setdefault(owner, []).append(_event_moment(event).timestamp())
        key = (event.get("run"), event.get("sequence"))
        if event.get("event") != "business_response" or key not in candidates:
            continue
        if key in outcomes or event.get("outcome") != "unknown" or event.get("response_complete") is not False:
            raise ValueError("review_list_timeout_history_mismatch")
        failure = event.get("failure")
        qualified = failure == "deadline" or _before_headers_failed(candidates[key]["http_status"], event)
        candidate = candidates[key]
        if candidate["reason"] == GUARD_UNKNOWN:
            outcomes[key] = "guard_deadline" if candidate["http_status"] == 200 and guard_response_deadline(event) else None
        else:
            outcomes[key] = failure if qualified and event.get("source") == "request_handler" else None
    if outcomes.keys() != candidates.keys() or not outcomes.get((target["run"], target["sequence"])):
        raise ValueError("review_list_timeout_history_mismatch")
    qualified = {key: failure for key, failure in outcomes.items() if failure}
    by_attempt = {}
    for key in qualified:
        by_attempt.setdefault(candidates[key]["attempt_id"], []).append(key)
    rescues_today = 0
    paired_failures = {}
    for attempt, keys in by_attempt.items():
        if len(keys) != 1:
            continue
        key, = keys
        link = list_retry.authorized_target(ledger.db, attempt)
        if link is None or (link["run"], link["sequence"]) != key or link["retry_attempt"] is None:
            continue
        retry = link["retry_attempt"]
        if list_retry.recorded(ledger.db, attempt) is not None:
            finished, = ledger.db.execute("SELECT finished_at FROM attempts WHERE id=?", (retry,)).fetchone()
            if finished <= end:
                rescues_today += finished >= day
                qualified.pop(key)
        elif len(by_attempt.get(retry, ())) == 1 and list_retry.predecessor(ledger.db, retry) == attempt:
            retry_key, = by_attempt[retry]
            paired_failures[retry_key] = qualified.pop(key)
    settled = [(candidates[key]["ended_at"], failure == "failed" or paired_failures.get(key) == "failed")
               for key, failure in qualified.items()
               if not pending_retry or key != (target["run"], target["sequence"])]
    counts = {"last_hour": sum(when > hour for when, _ in settled), "today": sum(when >= day for when, _ in settled),
              "failed_today": sum(when >= day and failed for when, failed in settled), "rescued_today": rescues_today}
    guard_keys = [key for key, failure in qualified.items() if failure == "guard_deadline"]
    if guard_keys:
        guard_at = target.get("guard_failure", {}).get("at")
        guard_end = _event_moment({"at": guard_at}).timestamp() if guard_at is not None else end
        counts["guard_last_hour"] = sum(any(guard_end - 3600 < moment <= guard_end for moment in
                                            guard_moments.get(candidates[key]["attempt_id"], [candidates[key]["ended_at"]]))
                                        for key in guard_keys)
    if ledger.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='jilin_unknown_attempt_reviews'").fetchone():
        receipts = ledger.db.execute("SELECT entry_json FROM jilin_unknown_attempt_reviews r JOIN attempts a ON a.id=r.attempt_id "
                                     "WHERE r.approval=? AND a.finished_at>=? AND a.finished_at<? "
                                     "AND instr(r.entry_json, 'timeout_cooldown')>0", (PAGE_VIEW_APPROVAL, day, end))
        for receipt in receipts:
            entry = json.loads(receipt[0])
            policy = entry.get("timeout_cooldown", {})
            if (guard_cooldown := entry.get("guard_timeout_cooldown")) and guard_cooldown.get("ready_at") is not None:
                if guard_cooldown["ready_at"] <= end:
                    policy = guard_cooldown
            if policy.get("tier") == "daily" and policy.get("day_limit") == EXTENDED_DAY_LIMIT:
                counts["day_limit"] = EXTENDED_DAY_LIMIT
                break
    return counts


def list_timeout_threshold_reached(counts):
    return counts["last_hour"] >= 3 or counts["today"] >= counts.get("day_limit", BASE_DAY_LIMIT)


def validate_recollection_timeout(ledger, instance, province, state, attempt, approval, *, require_hold=True):
    from . import production_jilin_recollect as recollect

    mismatch = "review_recollection_timeout_mismatch"
    handoff = ensure_receipt(ledger, province)
    if ledger.unsettled() or pending_requests(ledger):
        raise ValueError("production_unsettled_requires_review")
    row = ledger.db.execute("SELECT a.*,i.identity_key,i.identity_json FROM attempts a JOIN attempt_identities i "
                            "ON i.attempt_id=a.id WHERE a.id=? AND a.id=(SELECT MAX(id) FROM attempts) "
                            "AND a.id NOT IN (SELECT attempt_id FROM released_attempts)", (attempt,)).fetchone()
    if (approval != PAGE_VIEW_APPROVAL or row is None or row["dataset"] not in handoff["scope"]
            or row["finished_at"] is None or (row["kind"], row["outcome"], row["reason"], row["http_status"],
                row["business_status"]) != ("collect", "unknown", UNKNOWN_REQUEST, None, None)
            or not re.fullmatch(r"p[0-9]{4,5}", row["scope"])):
        raise ValueError(mismatch)
    dataset, period, page = row["dataset"], row["period"], int(row["scope"][1:])
    spec = validate_scope(province, [dataset])[dataset]
    plan = recollect.plan_for(ledger, dataset, period, "")
    task = ledger.task(dataset, period, "")
    sizes = ledger.page_sizes(dataset, period)
    pagination = spec.request.get("pagination", {})
    if (plan is None or plan["finished_at"] is not None or not plan["approval"].strip() or not task
            or (task["status"], task["reason"], task["artifact_sha256"]) != ("pending", recollect.PURPOSE, None)
            or (spec.request["method"], spec.request["path"]) != ("POST", LIST_QUERY)
            or spec.period["kind"] != "day" or spec.period.get("daily") or spec.scopes or spec.documents is not None
            or spec.response.get("kind", "json") != "json" or not pagination.get("total") or paging.first_page(pagination) != 1
            or not 1 <= page <= pagination.get("max_pages", 500) or len(sizes) != 1
            or row["scope"] != collection_page_scope("", page) or not rechecks.has_period_matcher(spec)):
        raise ValueError(mismatch)
    source, size = plan["source_attempt_id"], sizes[0]
    spec = Engine._sized(spec, size)
    entry = json.loads(plan["entry_json"])
    identity = task_identity(province.id, handoff["account_alias"], spec, period, "", page=page)
    prefix = entry["saved_pages"]
    original = recollect.baseline_page(entry, recollect.reopen_evidence(ledger, plan), page)
    previous = original["sha256"] if original else None
    failed = recollect.page_attempt(ledger, source, page, raw=True)
    if (source >= attempt or (entry.get("attempt"), entry.get("dataset"), entry.get("period"), entry.get("scope"),
                entry.get("decision"), entry.get("page_size"), entry.get("request_fingerprint")) !=
            (source, dataset, period, "", DAY_RECOLLECT, size, request_fingerprint(spec))
            or [item["page"] for item in prefix] != list(range(1, entry["next_page"]))
            or (original and original["identity_key"] != identity.key)
            or (row["identity_key"], row["identity_json"]) != (identity.key, canonical(identity.document()).decode())
            or failed is None or (failed["attempt_id"], failed["identity_key"], failed["previous_sha256"], failed["received_sha256"],
                failed["comparison"], failed["records"], failed["reported_total"]) != (attempt, identity.key, previous, None, None, None, None)
            or ledger.legacy_states(identity.key) not in ([], ["saved"] if original else [])):
        raise ValueError(mismatch)
    reopened = reopened_page_attempts(ledger, plan, identity, row["scope"])
    historical = [old for old in ledger.db.execute(
        "SELECT a.*,i.identity_key,i.identity_json FROM attempts a LEFT JOIN attempt_identities i ON i.attempt_id=a.id "
        "WHERE a.id!=? AND a.kind IN ('collect','sample') AND a.outcome!='not_sent' "
        "AND ((a.dataset,a.period,a.scope)=(?,?,?) OR i.identity_key=?)",
        (attempt, dataset, period, row["scope"], identity.key)) if old["id"] not in reopened]
    if (len(historical) > int(original is not None) or any(old["id"] >= source or old["finished_at"] is None
            or (old["kind"], old["dataset"], old["period"], old["scope"], old["outcome"], old["http_status"],
                old["identity_key"], old["identity_json"]) != ("collect", dataset, period, row["scope"], "success", 200,
                                                               identity.key, row["identity_json"])
            or ledger.db.execute("SELECT 1 FROM released_attempts WHERE attempt_id=?", (old["id"],)).fetchone()
            for old in historical) or original and page <= len(prefix) and not historical
            and ledger.legacy_states(identity.key) != ["saved"]):
        raise ValueError(mismatch)
    if not original and page == entry["next_page"] and any(entry.get(key) is not None for key in (
            "quarantined_member_page", "incomplete_target", "quarantined_zero_total")):
        raise ValueError(mismatch)
    target, stop_at = _reviewed_request(ledger, instance, row, spec, first_page=page == 1)
    block, block_sha = _state_snapshot(state, "block")
    if (target["http_status"] is not None or block is None
            or (block.get("reason"), block.get("category"), block.get("keepalive_allowed"), block.get("http_status"),
                block.get("business_status")) != (UNKNOWN_REQUEST, "unknown", False, None, None)
            or abs((_event_moment(block) - stop_at).total_seconds()) >= 2):
        raise ValueError(mismatch)
    if require_hold:
        _active_timeout_hold(state, row, target, stop_at, approval)
    _only_reviewable_unknown(ledger, state, row, target, stop_at, approved_first_page=True)
    _incomplete_no_original(ledger, instance, row, "", page, retained_sha=previous)

    compared = recollect._compared(ledger, source)
    if [item["page"] for item in compared] != list(range(1, page)):
        raise ValueError(mismatch)
    retained = [{"page": item["page"], "sha256": item["received_sha256"], "records": item["records"]} for item in compared]
    cursor, cursor_sha = _state_snapshot(state, "page_cursor")
    total = compared[0]["reported_total"] if compared else None
    if ((cursor is None and page != 1) or (cursor is not None and
            (cursor.get("dataset"), cursor.get("period"), cursor.get("scope"), cursor.get("page"), cursor.get("page_size"),
             cursor.get("pages"), cursor.get("records"), cursor.get("reported_total"), cursor.get("jilin_day_recollect"),
             cursor.get("new_items")) != (dataset, period, "", page, size, retained, size * (page - 1), total, source, 0))
            or compared and (type(total) is not int or total <= size * (page - 1))):
        raise ValueError(mismatch)
    expected = {item["page"]: item["sha256"] for item in retained}
    if original:
        expected[page] = previous
    originals = {}
    for _, record in _jsonl(instance / "original/manifest.jsonl", missing_ok=not expected):
        number = record.get("page")
        if ((record.get("dataset"), record.get("period")) == (dataset, period)
                and type(number) is int and number in expected and record.get("sha256") == expected[number]):
            if number in originals:
                raise ValueError(mismatch)
            originals[number] = record
    if originals.keys() != expected.keys():
        raise ValueError(mismatch)
    for number, record in originals.items():
        retained_identity = task_identity(province.id, handoff["account_alias"], spec, period, "", page=number)
        raw = _verify_original(instance / "original", record, retained_identity, collection_page_scope("", number),
                               digest=expected[number])
        if number == page:
            if historical:
                entries = _response_manifest_entries(instance, historical)
                if _formal_page(ledger, instance, identity, period, "", response_entries=entries, attempt=historical[0])[0] != raw:
                    raise ValueError(mismatch)
            continue
        compared_row = compared[number - 1]
        settled = recollect.page_attempt(ledger, source, number)
        snapshot = {"page": number, "reported_total": total}
        count, done = collection_page_result(Result(None, Response(200, "application/json", raw)), spec.request["pagination"], snapshot)
        if (settled is None or (settled["attempt_id"], settled["identity_key"], settled["identity_json"], settled["outcome"],
                settled["http_status"]) != (compared_row["attempt_id"], retained_identity.key,
                canonical(retained_identity.document()).decode(), "success", 200) or settled["finished_at"] is None
                or done or (count, record.get("records"), compared_row["records"], compared_row["reported_total"]) !=
                (size, size, size, total)):
            raise ValueError(mismatch)
    counts = list_timeout_counts(ledger, instance, target)
    if list_timeout_threshold_reached(counts):
        raise ValueError("review_list_timeout_threshold")
    return {"attempt": attempt, "dataset": dataset, "period": period, "scope": "", "attempt_scope": row["scope"],
            "decision": RECOLLECT_PAGE_TIMEOUT, "reason": INCOMPLETE_ISOLATION, "no_original": True,
            "identity_key": identity.key, "next_page": page, "page_size": size, "recollection_source_attempt_id": source,
            "previous_sha256": previous, "previous_attempt": historical[0]["id"] if historical else None,
            "verified_prefix_pages": len(compared), "plan_sha256": hashlib.sha256(plan["entry_json"].encode()).hexdigest(),
            "cursor_sha256": cursor_sha, "block_sha256": block_sha,
            "block_canonical_sha256": hashlib.sha256(canonical(block)).hexdigest(),
            "incomplete_target": target, "reviewed_attempt": _attempt_facts(row), "automatic_timeout": True,
            "timeout_counts": counts}


def validate_recollection_isolation(ledger, instance, province, state, attempt, approval, *, fleet=None):
    from . import production_jilin_recollect as recollect

    mismatch = "review_recollection_isolation_mismatch"
    handoff = ensure_receipt(ledger, province)
    if ledger.unsettled() or pending_requests(ledger):
        raise ValueError("production_unsettled_requires_review")
    if approval != PAGE_VIEW_APPROVAL or not ledger._table_exists("jilin_day_recollection_attempts"):
        raise ValueError(mismatch)
    row = ledger.db.execute(
        "SELECT a.*,i.identity_key,i.identity_json,r.source_attempt_id,r.page,r.previous_sha256 "
        "FROM attempts a JOIN attempt_identities i ON i.attempt_id=a.id "
        "JOIN jilin_day_recollection_attempts r ON r.attempt_id=a.id AND r.identity_key=i.identity_key "
        "WHERE a.id=? AND a.id=(SELECT MAX(id) FROM attempts) AND a.kind='collect' "
        "AND a.finished_at>=a.started_at AND a.http_status IS NULL AND a.business_status IS NULL "
        "AND r.received_sha256 IS NULL AND r.records IS NULL AND r.reported_total IS NULL AND r.comparison IS NULL "
        "AND a.id NOT IN (SELECT attempt_id FROM released_attempts)", (attempt,),
    ).fetchone()
    if row is None or row["dataset"] not in handoff["scope"]:
        raise ValueError(mismatch)
    dataset, period, page, source = (row[key] for key in ("dataset", "period", "page", "source_attempt_id"))
    plan = _day_recollect_receipt(ledger, source)
    if (plan is None or not 0 < source < attempt or not plan["approval"].strip()
            or (plan["dataset"], plan["period"], plan["scope"]) != (dataset, period, "")):
        raise ValueError(mismatch)
    task = ledger.task(dataset, period, "")
    prior = _companion_receipt(ledger, attempt)
    expected_task = ("failed", RECOLLECTION_ISOLATION, None) if prior else ("pending", recollect.PURPOSE, None)
    if (task is None or (task["status"], task["reason"], task["artifact_sha256"]) != expected_task
            or (plan["status"], plan["finished_at"] is not None) != (("isolated", True) if prior else ("pending", False))):
        raise ValueError(mismatch)
    entry = json.loads(plan["entry_json"])
    prefix, size = entry["saved_pages"], entry["page_size"]
    spec = validate_scope(province, [dataset])[dataset]
    pagination = spec.request.get("pagination")
    if (not pagination or paging.first_page(pagination) != 1 or type(size) is not int or size < 1
            or spec.period["kind"] != "day" or spec.scopes or spec.documents is not None
            or not 1 <= page <= pagination.get("max_pages", 500) or row["scope"] != collection_page_scope("", page)):
        raise ValueError(mismatch)
    spec = Engine._sized(spec, size)
    identity = task_identity(province.id, handoff["account_alias"], spec, period, "", page=page)
    previous = recollect.baseline_page(entry, recollect.reopen_evidence(ledger, plan), page)
    if ((entry.get("attempt"), entry.get("dataset"), entry.get("period"), entry.get("scope"),
         entry.get("decision"), entry.get("request_fingerprint")) != (source, dataset, period, "", DAY_RECOLLECT, request_fingerprint(spec))
            or (row["identity_key"], row["identity_json"]) != (identity.key, canonical(identity.document()).decode())
            or previous is not None and previous["identity_key"] != identity.key
            or row["previous_sha256"] != (previous["sha256"] if previous else None)):
        raise ValueError(mismatch)
    compared = recollect._compared(ledger, source)
    retained = [{"page": item["page"], "sha256": item["received_sha256"], "records": item["records"]} for item in compared]
    cursor, cursor_sha = _state_snapshot(state, "page_cursor")
    if ([item["page"] for item in compared] != list(range(1, page))
            or cursor is None and page != 1 and prior is None
            or cursor is not None and (cursor.get("dataset"), cursor.get("period"), cursor.get("scope"), cursor.get("page"),
                                       cursor.get("jilin_day_recollect"), cursor.get("pages"), cursor.get("page_size")) !=
                (dataset, period, "", page, source, retained, size)):
        raise ValueError(mismatch)

    block, block_sha = _state_snapshot(state, "block")
    reason, outcome = row["reason"], row["outcome"]
    reviewed_5030 = ((attempt, dataset, period, page, source) == REVIEWED_RECOLLECTION_5030
                     and (reason, outcome) == (RATE_LIMIT_REQUEST, "failed"))
    category = {AUTH_REQUEST: "auth", UNKNOWN_REQUEST: "unknown", **dict.fromkeys(PAGE_PERIOD_REVIEW_REASONS, "local")}.get(reason)
    if reviewed_5030:
        category = "rate_limit"
    if (category is None or block is None or (block.get("reason"), block.get("category"), block.get("keepalive_allowed"))
            != (reason, category, False) or block.get("dataset") not in (None, dataset)
            or block.get("http_status") not in (None, 200)):
        raise ValueError(mismatch)
    if reviewed_5030:
        target, stop_at = _reviewed_request(ledger, instance, row, spec, rate_limit=True, reviewed_5030=True)
        if abs((_event_moment(block) - stop_at).total_seconds()) >= 2:
            raise ValueError(mismatch)
        ready_at = max(stop_at + timedelta(minutes=30), stop_at.astimezone(CHINA).replace(
            second=0, microsecond=0) + timedelta(minutes=31)).timestamp()
        current = datetime.now(CHINA).timestamp()
        if current < ready_at:
            raise ValueError("review_rate_limit_cooldown_active")
        ensure_no_cooldown_requests(ledger.db, target["ended_at"])
        if (not fleet or not ready_at <= fleet["started_at"] <= fleet["checked_at"] <= current + 1
                or current - fleet["checked_at"] > 5 * 60):
            raise ValueError("review_timeout_cooldown_not_logged_in")
        evidence = {"target": target, "cooldown_until": ready_at, "fleet": fleet}
    elif (reason, outcome) in ((AUTH_REQUEST, "failed"), (UNKNOWN_REQUEST, "unknown")):
        target, stop_at = _reviewed_request(ledger, instance, row, spec, auth=reason == AUTH_REQUEST, first_page=page == 1)
        if abs((_event_moment(block) - stop_at).total_seconds()) >= 2:
            raise ValueError(mismatch)
        _only_reviewable_unknown(ledger, state, row, target, stop_at, approved_first_page=True)
        if reason == UNKNOWN_REQUEST and list_timeout_threshold_reached(list_timeout_counts(ledger, instance, target)):
            raise ValueError("review_list_timeout_threshold")
        evidence = {"target" if reason == AUTH_REQUEST else "incomplete_target": target}
    elif reason in PAGE_PERIOD_REVIEW_REASONS and outcome == "not_sent":
        if (abs(_event_moment(block).timestamp() - row["finished_at"]) >= 2
                or not _jilin_page_requests_unsent(ledger, attempt, spec.request["path"])):
            raise ValueError(mismatch)
        evidence = _period_requests(ledger, instance, {attempt: row}, attempt)
    else:
        raise ValueError(mismatch)
    _incomplete_no_original(ledger, instance, row, "", page, retained_sha=row["previous_sha256"])
    proof = {"attempt": attempt, "dataset": dataset, "period": period, "scope": "", "attempt_scope": row["scope"],
             "decision": ISOLATE_RECOLLECTION, "reason": RECOLLECTION_ISOLATION, "block_reason": reason,
             "block_sha256": block_sha, "cursor_sha256": cursor_sha, "no_original": True,
             "identity_key": identity.key, "next_page": page, "page_size": size,
             "recollection_source_attempt_id": source, "previous_sha256": row["previous_sha256"],
             "plan_sha256": hashlib.sha256(plan["entry_json"].encode()).hexdigest(),
             "verified_prefix_pages": len(compared), "reviewed_attempt": _attempt_facts(row), **evidence}
    if prior:
        saved = json.loads(prior["entry_json"])
        if prior["approval"] != approval or any(saved.get(key) != value for key, value in proof.items()
                if key != "cursor_sha256" or cursor is not None):
            raise ValueError(mismatch)
        return saved
    return proof


def _isolate_recollection_plan(path, instance, province, state, attempt, approval, record, *, fleet=None):
    with _unchanged_ledger(path) as ledger:
        entry = validate_recollection_isolation(ledger, instance, province, state, attempt, approval, fleet=fleet)
    with closing(Ledger(path)) as ledger, ledger.db:
        ledger.db.execute("BEGIN IMMEDIATE")
        if validate_recollection_isolation(ledger, instance, province, state, attempt, approval, fleet=fleet) != entry:
            raise ValueError("review_attempt_changed")
        if _companion_receipt(ledger, attempt) is None:
            record()
            entry["at"] = now_iso()
            ledger.db.execute(REVIEW_RECEIPTS)
            ledger.db.execute("INSERT INTO jilin_attempt_reviews VALUES(?,?,?)", (attempt, canonical(entry).decode(), approval))
            target = entry.get("incomplete_target")
            if target is not None and _incomplete_receipt(ledger, attempt) is None:
                ledger.db.execute(UNKNOWN_REVIEW_RECEIPTS)
                ledger.db.execute("INSERT INTO jilin_unknown_attempt_reviews VALUES(?,?,?,?,?)",
                                  (attempt, target["run"], target["sequence"], canonical(entry).decode(), approval))
            ledger.db.execute("UPDATE jilin_day_recollections SET status='isolated',finished_at=? WHERE source_attempt_id=?",
                              (ledger.clock(), entry["recollection_source_attempt_id"]))
            ledger.settle_task(entry["dataset"], entry["period"], "failed", reason=RECOLLECTION_ISOLATION)
    cursor, digest = _state_snapshot(state, "page_cursor")
    if cursor is not None:
        if digest != entry["cursor_sha256"]:
            raise ValueError("review_attempt_changed")
        state.remove("page_cursor")
    phase = "recollection_plan_isolated"
    event = {"phase": phase, "approval": approval, **entry}
    for _, old in _jsonl(state.root / "events.jsonl", missing_ok=True):
        if old.get("phase") == phase and old.get("attempt") == attempt:
            if old != event:
                raise ValueError("review_attempt_event_mismatch")
            break
    else:
        state.event(phase, approval=approval, **entry)
    return {"reviewed": entry, "task_status": "failed"}


def _review_list_timeout(path, instance, province, state, attempt, approval, record):
    from .production_jilin_recollect import authorize

    with _unchanged_ledger(path) as ledger:
        scope = ledger.db.execute("SELECT scope FROM attempts WHERE id=?", (attempt,)).fetchone()
        recollection = ledger._table_exists("jilin_day_recollection_attempts") and ledger.db.execute(
            "SELECT 1 FROM jilin_day_recollection_attempts WHERE attempt_id=?", (attempt,)).fetchone()
        if recollection and _incomplete_receipt(ledger, attempt) is None:
            validated = validate_recollection_timeout(ledger, instance, province, state, attempt, approval)
    if recollection:
        with closing(Ledger(path)) as ledger, ledger.db:
            ledger.db.execute("BEGIN IMMEDIATE")
            prior = _incomplete_receipt(ledger, attempt)
            if prior is None:
                entry = validate_recollection_timeout(ledger, instance, province, state, attempt, approval)
                if entry != validated:
                    raise ValueError("review_attempt_changed")
                target = entry["incomplete_target"]
                record()
                ledger.db.execute(UNKNOWN_REVIEW_RECEIPTS)
                ledger.db.execute("INSERT INTO jilin_unknown_attempt_reviews VALUES(?,?,?,?,?)",
                                  (attempt, target["run"], target["sequence"], canonical(entry).decode(), approval))
            else:
                entry = json.loads(prior["entry_json"])
                if (prior["approval"] != approval or entry.get("decision") != RECOLLECT_PAGE_TIMEOUT
                        or _state_snapshot(state, "block")[1] != entry["block_sha256"]
                        or _state_snapshot(state, "page_cursor")[1] != entry["cursor_sha256"]):
                    raise ValueError("review_list_timeout_receipt_mismatch")
        for _, event in _jsonl(state.root / "events.jsonl", missing_ok=True):
            if event.get("phase") == "recollection_list_timeout_reviewed" and event.get("attempt") == attempt:
                if {key: value for key, value in event.items() if key != "at"} != {
                        "phase": "recollection_list_timeout_reviewed", "approval": approval, **entry}:
                    raise ValueError("review_attempt_event_mismatch")
                break
        else:
            state.event("recollection_list_timeout_reviewed", approval=approval, **entry)
        return {"reviewed": entry, "task_status": "pending"}
    if scope is not None and re.fullmatch(r"jlproof_[0-9a-f]{32}\.p[0-9]{4,5}", scope["scope"]):
        return _restart_filter_proof_unknown(path, instance, province, state, attempt, approval, record, automatic=True)
    with closing(Ledger(path)) as ledger, ledger.db:
        ledger.db.execute("BEGIN IMMEDIATE")
        row = ledger.db.execute("SELECT scope FROM attempts WHERE id=? AND id=(SELECT MAX(id) FROM attempts)", (attempt,)).fetchone()
        if row is None or not re.fullmatch(r"p[0-9]{4,5}", row["scope"]):
            raise ValueError("review_list_timeout_attempt_not_eligible")
        first_page = row["scope"] == "p0001"
        prior = _incomplete_receipt(ledger, attempt)
        if prior is None:
            if first_page:
                entry = _validate_first_page(ledger, instance, province, state, attempt, approval, automatic=True)
            else:
                entry = _validate_incomplete(ledger, instance, province, state, attempt, approval=approval, automatic=True)
            counts = list_timeout_counts(ledger, instance, entry["incomplete_target"])
            if list_timeout_threshold_reached(counts):
                raise ValueError("review_list_timeout_threshold")
            entry.update(automatic_timeout=True, timeout_counts=counts)
            target = entry["incomplete_target"]
            record()
            ledger.db.execute(UNKNOWN_REVIEW_RECEIPTS)
            ledger.db.execute("INSERT INTO jilin_unknown_attempt_reviews VALUES(?,?,?,?,?)",
                              (attempt, target["run"], target["sequence"], canonical(entry).decode(), approval))
            if not first_page:
                ledger.settle_task(entry["dataset"], entry["period"], "failed", reason=INCOMPLETE_ISOLATION)
            spec = Engine._sized(validate_scope(province, [entry["dataset"]])[entry["dataset"]], entry["page_size"])
            authorize(ledger, {**entry, "decision": DAY_RECOLLECT, "target_not_sent": False,
                               "request_fingerprint": request_fingerprint(spec)}, approval)
        else:
            entry = json.loads(prior["entry_json"])
            plan = _day_recollect_receipt(ledger, attempt)
            if (approval != prior["approval"] or entry.get("automatic_timeout") is not True or plan is None
                    or plan["approval"] != approval or plan["status"] != "pending"
                    or (state.blocked() or {}).get("reason") != UNKNOWN_REQUEST):
                raise ValueError("review_list_timeout_receipt_mismatch")
    cursor, digest = _state_snapshot(state, "page_cursor")
    if cursor is not None:
        if first_page or digest != entry["cursor_sha256"]:
            raise ValueError("review_incomplete_cursor_mismatch")
        state.remove("page_cursor")
    state.event("list_timeout_reviewed", approval=approval, attempt=attempt, dataset=entry["dataset"],
                period=entry["period"], timeout_counts=entry["timeout_counts"], no_original=True)
    return {"reviewed": entry, "task_status": "pending"}


def _review_incomplete(path, province, state, attempt, approval, record, *, fleet_check=None):
    with _unchanged_ledger(path) as ledger:
        ensure_receipt(ledger, province)
        receipt = _incomplete_receipt(ledger, attempt)
        if receipt is None:
            entry = _validate_incomplete(ledger, path.parent, province, state, attempt, approval=approval, fleet_check=fleet_check)
        else:
            entry = json.loads(receipt["entry_json"])
            if (not isinstance(entry, dict) or receipt["approval"] != approval or entry.get("attempt") != attempt
                    or (entry.get("decision"), entry.get("reason")) != (ISOLATE_INCOMPLETE, INCOMPLETE_ISOLATION)
                    or ("timeout_cooldown" in entry) != (fleet_check is not None)):
                raise ValueError("review_attempt_receipt_mismatch")
            task = ledger.task(entry["dataset"], entry["period"], entry["scope"])
            if not task or (task["status"], task["reason"]) != ("failed", INCOMPLETE_ISOLATION):
                raise ValueError("review_period_task_status_mismatch")
    if receipt is None:
        with closing(Ledger(path)) as ledger, ledger.db:
            ledger.db.execute("BEGIN IMMEDIATE")
            if (_incomplete_receipt(ledger, attempt) is not None
                    or _validate_incomplete(ledger, path.parent, province, state, attempt, approval=approval,
                                            fleet_check=fleet_check) != entry):
                raise ValueError("review_attempt_changed")
            record()
            entry["at"] = now_iso()
            ledger.settle_task(entry["dataset"], entry["period"], "failed", scope=entry["scope"], reason=entry["reason"])
            ledger.db.execute(UNKNOWN_REVIEW_RECEIPTS)
            target = entry["incomplete_target"]
            ledger.db.execute("INSERT INTO jilin_unknown_attempt_reviews VALUES(?,?,?,?,?)",
                              (attempt, target["run"], target["sequence"], canonical(entry).decode(), approval))
    else:
        for _, event in _jsonl(state.root / "events.jsonl", missing_ok=True):
            if event.get("phase") == UNKNOWN_REVIEW_PHASE and event.get("attempt") == attempt:
                if event != {"phase": UNKNOWN_REVIEW_PHASE, "approval": approval, **entry}:
                    raise ValueError("review_attempt_event_mismatch")
                raise ValueError("review_attempt_already_reviewed")
    cursor_name = entry.get("held_cursor", "page_cursor")
    if cursor_name != "page_cursor" and (attempt, cursor_name) != (HELD_INCOMPLETE[2], HELD_CURSOR):
        raise ValueError("review_attempt_receipt_mismatch")
    cursor, digest = _state_snapshot(state, cursor_name)
    if cursor is not None:
        if digest != entry["cursor_sha256"]:
            raise ValueError("review_incomplete_cursor_mismatch")
        state.remove(cursor_name)
    state.event(UNKNOWN_REVIEW_PHASE, approval=approval, **entry)
    return {"reviewed": entry, "task_status": "failed"}


def _validate_zero_total(ledger, instance, province, state, attempt_id, *, recollect=False):
    handoff = ensure_receipt(ledger, province)
    if state.blocked() or ledger.unsettled() or pending_requests(ledger):
        raise ValueError("review_zero_total_unsettled")
    row = ledger.db.execute("SELECT a.*,i.identity_key,i.identity_json FROM attempts a "
                            "JOIN attempt_identities i ON i.attempt_id=a.id WHERE a.id=?", (attempt_id,)).fetchone()
    if (row is None or row["dataset"] not in handoff["scope"] or not row["period"]
            or (row["kind"], row["outcome"], row["reason"], row["http_status"], row["business_status"])
            != ("collect", "failed", ZERO_TOTAL_FAILURE, 200, None) or row["finished_at"] is None
            or row["finished_at"] < row["started_at"] or not re.fullmatch(r"p[0-9]{4,5}", row["scope"])
            or ledger.db.execute("SELECT 1 FROM attempts WHERE (dataset,period)=(?,?) AND id>?",
                                 (row["dataset"], row["period"], attempt_id)).fetchone()):
        raise ValueError("review_zero_total_attempt_not_eligible")
    dataset, period, page = row["dataset"], row["period"], int(row["scope"][1:])
    spec = validate_scope(province, [dataset])[dataset]
    contract = spec.source.get("decoder_contract", {})
    pagination = spec.request.get("pagination", {})
    sizes = ledger.page_sizes(dataset, period)
    if (spec.period["kind"] != "day" or spec.scopes or spec.documents is not None or len(sizes) != 1
            or contract.get("shape") != "mybatis_page" or not rechecks.has_period_matcher(spec)
            or paging.first_page(pagination) != 1 or not 1 < page <= pagination.get("max_pages", 500)
            or row["scope"] != collection_page_scope("", page)):
        raise ValueError("review_zero_total_spec_not_supported")
    spec = Engine._sized(spec, sizes[0])
    identity = task_identity(province.id, handoff["account_alias"], spec, period, "", page=page)
    task = ledger.task(dataset, period, "")
    if (identity.operation != "query" or identity.file_key or identity.key != row["identity_key"]
            or canonical(identity.document()).decode() != row["identity_json"] or task is None
            or (task["status"], task["reason"], task["artifact_sha256"]) !=
            (("failed", ZERO_TOTAL_ISOLATED, None) if recollect else ("pending", None, None))
            or any(record.get("scope") == f"attempt_{attempt_id}" for _, record in
                   _jsonl(instance / "responses/manifest.jsonl", missing_ok=True))
            or ledger.db.execute("SELECT 1 FROM production_sample_pages WHERE identity_key=?", (identity.key,)).fetchone()):
        raise ValueError("review_zero_total_identity_mismatch")
    raw, digest = _original(instance, province.id, row)
    payload = json.loads(raw)
    data = payload.get("data") if isinstance(payload, dict) else None
    business = payload.get(contract.get("status_field", "status")) if isinstance(payload, dict) else None
    if (not isinstance(data, dict) or type(business) not in (str, int) or business not in contract["success_statuses"]
            or payload.get("success") is False or data.get("records") != []
            or any(type(data.get(key)) is not int or data[key] != expected for key, expected in
                   {"current": page, "size": sizes[0], "total": 0, "pages": 0}.items())):
        raise ValueError("review_zero_total_payload_mismatch")
    targets = ledger.db.execute("SELECT * FROM production_requests WHERE attempt_id=? AND charged=1", (attempt_id,)).fetchall()
    if (len(targets) != 1 or targets[0]["path"] != spec.request["path"] or spec.request["method"].upper() != "POST"
            or targets[0]["ended_at"] is None or not row["started_at"] <= targets[0]["started_at"]
            <= targets[0]["ended_at"] <= row["finished_at"]):
        raise ValueError("review_zero_total_request_mismatch")
    target, = targets
    events = [event for _, event in _jsonl(instance / "evidence/production_requests.jsonl")
              if event.get("official_attempt_id") == attempt_id and event.get("run") == target["run"]
              and event.get("sequence") == target["sequence"] and event.get("event") == "business_response"]
    if (len(events) != 1 or events[0].get("source") != "request_handler"
            or any(events[0].get(key) is not True for key in
                                ("headers_received", "finish_confirmed", "response_complete"))
            or (events[0].get("http_status"), str(events[0].get("business_status"))) != (200, str(business))):
        raise ValueError("review_zero_total_response_incomplete")
    prefix, total = _period_prefix(ledger, instance, province.id, handoff["account_alias"], spec, period, "", page,
                                  include_identities=True)
    entry = {"attempt": attempt_id, "dataset": dataset, "period": period, "scope": "", "attempt_scope": row["scope"],
             "identity_key": identity.key, "reason": ZERO_TOTAL_ISOLATED, "attempt_reason": ZERO_TOTAL_FAILURE,
             "category": "site_data", "target_not_sent": False, "next_page": page, "page_size": sizes[0],
             "reported_total": total, "saved_pages": prefix, "request_fingerprint": request_fingerprint(spec),
             "quarantined_zero_total": {**_target_facts(target), "sha256": digest, "total": 0, "records": 0}}
    _prove_zero_total_target(ledger, entry, identity.key)
    if recollect:
        prior = _companion_receipt(ledger, attempt_id)
        stored = json.loads(prior["entry_json"]) if prior else {}
        cursor = state.read("page_cursor") or {}
        if (period >= today().isoformat() or prior is None or not prior["approval"].strip()
                or (cursor.get("dataset"), cursor.get("period"), cursor.get("scope")) == (dataset, period, "")
                or stored.get("decision") != ISOLATE_INCOMPLETE
                or any(stored.get(key) != value for key, value in entry.items())):
            raise ValueError("review_zero_total_isolation_or_closed_day_required")
        return {**entry, "decision": DAY_RECOLLECT}
    return {**entry, "decision": ISOLATE_INCOMPLETE}


def isolate_zero_total(ledger, instance, province, state, attempt_id, approval, *, record, active_cursor=None):
    if not approval.strip() or state.control().get("stop_all") and active_cursor is not None:
        raise ValueError("review_zero_total_isolation_not_authorized")
    entry = _validate_zero_total(ledger, instance, province, state, attempt_id)
    cursor = state.read("page_cursor") or {}
    matched = (cursor.get("dataset"), cursor.get("period"), cursor.get("scope")) == (
        entry["dataset"], entry["period"], entry["scope"])
    if active_cursor is None:
        _require_hold(state, {**entry, "reason": ZERO_TOTAL_FAILURE})
    elif not matched or cursor != active_cursor:
        raise ValueError("review_zero_total_cursor_mismatch")
    if matched and (cursor.get("page"), cursor.get("page_size"), cursor.get("reported_total"), cursor.get("pages")) != (
            entry["next_page"], entry["page_size"], entry["reported_total"],
            [{key: page[key] for key in ("page", "sha256", "records")} for page in entry["saved_pages"]]):
        raise ValueError("review_zero_total_cursor_mismatch")
    with ledger.db:
        ledger.db.execute("BEGIN IMMEDIATE")
        if _companion_receipt(ledger, attempt_id) or state.blocked() or pending_requests(ledger):
            raise ValueError("review_attempt_changed")
        record()
        ledger.db.execute(REVIEW_RECEIPTS)
        entry["at"] = now_iso()
        ledger.settle_task(entry["dataset"], entry["period"], "failed", reason=ZERO_TOTAL_ISOLATED)
        ledger.db.execute("INSERT INTO jilin_attempt_reviews VALUES (?,?,?)",
                          (attempt_id, canonical(entry).decode(), approval))
    if matched:
        state.remove("page_cursor")
    state.event(UNKNOWN_REVIEW_PHASE, approval=approval, **entry)
    end = entry["quarantined_zero_total"]["ended_at"]
    same_day, last_hour = ledger.db.execute(
        "SELECT COUNT(CASE WHEN (a.dataset,a.period)=(?,?) THEN 1 END),"
        "COUNT(CASE WHEN p.ended_at BETWEEN ? AND ? THEN 1 END) "
        "FROM jilin_attempt_reviews r JOIN attempts a ON a.id=r.attempt_id "
        "JOIN production_requests p ON p.attempt_id=a.id AND p.charged=1 WHERE a.reason=?",
        (entry["dataset"], entry["period"], end - 3600, end, ZERO_TOTAL_FAILURE),
    ).fetchone()
    if same_day >= 2 or last_hour > 3:
        state.event("jilin_continuation_zero_total_alert", dataset=entry["dataset"], period=entry["period"],
                    attempt=attempt_id, same_day=same_day, last_hour=last_hour)
    return {"reviewed": entry, "task_status": "failed"}


def _validate_period(ledger, instance, province, state, attempt_id, decision):
    from .production_jilin_recollect import MEMBER_RECOLLECTIONS, PUBLICATION_RESIZE_ATTEMPT
    if decision == DAY_RECOLLECT and attempt_id == PUBLICATION_RESIZE_ATTEMPT:
        return _validate_publication_resize(ledger, instance, province, state, attempt_id)
    if decision == DAY_RECOLLECT and attempt_id in MEMBER_RECOLLECTIONS:
        return _validate_member_recollection(ledger, instance, province, state, attempt_id)
    if decision == DAY_RECOLLECT and (prior := _incomplete_receipt(ledger, attempt_id)) is not None:
        return _validate_incomplete(ledger, instance, province, state, attempt_id, prior=prior)
    handoff = ensure_receipt(ledger, province)
    if ledger.unsettled() or pending_requests(ledger):
        raise ValueError("production_unsettled_requires_review")
    row = ledger.db.execute(
        "SELECT a.*,i.identity_key,i.identity_json FROM attempts a JOIN attempt_identities i ON i.attempt_id=a.id "
        "WHERE a.id=?", (attempt_id,)).fetchone()
    if decision == DAY_RECOLLECT and row is not None and row["reason"] == ZERO_TOTAL_FAILURE:
        return _validate_zero_total(ledger, instance, province, state, attempt_id, recollect=True)
    if (row is None or row["finished_at"] is None or not row["dataset"] or not row["period"] or
            (row["kind"], row["outcome"], row["http_status"], row["business_status"]) !=
            ("collect", "not_sent", None, None) or row["reason"] not in PAGE_PERIOD_REVIEW_REASONS):
        raise ValueError("review_period_attempt_not_eligible")
    dataset, period = row["dataset"], row["period"]
    attempt_reason = row["reason"]
    isolation_reason = PAGE_PERIOD_REVIEW_REASONS[attempt_reason]
    if dataset not in handoff["scope"]:
        raise ValueError("dataset_outside_handoff_scope")
    spec = validate_scope(province, [dataset])[dataset]
    pagination = spec.request.get("pagination")
    scope, _, suffix = row["scope"].rpartition(".")
    if (not pagination or spec.response.get("kind", "json") != "json" or
            not re.fullmatch(r"p[0-9]{4,5}", suffix)):
        raise ValueError("review_period_attempt_not_eligible")
    page = int(suffix[1:])
    first = paging.first_page(pagination)
    if not first < page < first + pagination.get("max_pages", 500) or row["scope"] != collection_page_scope(scope, page):
        raise ValueError("review_period_attempt_not_eligible")
    recollect_day = decision == DAY_RECOLLECT
    if recollect_day:
        if (spec.period["kind"] != "day" or spec.documents is not None or first != 1 or not pagination.get("total")
                or scope or spec.scopes):
            raise ValueError("review_period_recollect_day_not_supported")
        if not rechecks.has_period_matcher(spec):
            raise ValueError("review_period_recollect_matcher_required")
        cursor = state.read("page_cursor") or {}
        if (cursor.get("dataset"), cursor.get("period"), cursor.get("scope")) == (dataset, period, scope):
            raise ValueError("review_period_recollect_cursor_active")
        if ledger._table_exists("jilin_day_recollections") and ledger.db.execute(
                "SELECT 1 FROM jilin_day_recollections WHERE dataset=? AND period=? AND scope=?",
                (dataset, period, scope)).fetchone():
            raise ValueError("review_period_recollect_already_authorized")
    sizes = ledger.page_sizes(dataset, period)
    if len(sizes) != 1:
        raise ValueError("review_period_page_size_unproven")
    spec = Engine._sized(spec, sizes[0])
    account = handoff["account_alias"]
    identity = task_identity(province.id, account, spec, period, scope, page=page)
    if (identity.key != row["identity_key"] or canonical(identity.document()).decode() != row["identity_json"]
            or ledger.consumed_identity(identity.key)
            or (recollect_day and (identity.operation != "query" or identity.file_key))):
        raise ValueError("review_period_identity_mismatch")
    task = ledger.task(dataset, period, scope)
    if (not task or task["artifact_sha256"] is not None or
            (decision == "isolated" and task["status"] != "pending") or
            (decision in ("resume-period", DAY_RECOLLECT) and
             (task["status"], task["reason"]) != ("failed", isolation_reason))):
        raise ValueError("review_period_task_status_mismatch")
    if decision == "isolated":
        hold = (state.read("dataset_holds") or {}).get(dataset) or {}
        if (hold.get("status"), hold.get("reason"), hold.get("until")) != ("paused", "unsent:" + attempt_reason, None):
            raise ValueError("review_period_hold_mismatch")

    attempted = ledger.db.execute(
        "SELECT a.*,i.identity_key,i.identity_json,r.attempt_id AS released FROM attempts a "
        "LEFT JOIN attempt_identities i ON i.attempt_id=a.id LEFT JOIN released_attempts r ON r.attempt_id=a.id "
        "WHERE a.kind IN ('collect','sample') AND ((a.dataset=? AND a.period=? AND "
        "(a.scope=? OR a.scope GLOB ?)) OR i.identity_key=?) ORDER BY a.id",
        (dataset, period, scope, (scope + "." if scope else "") + "p[0-9]*", identity.key)).fetchall()
    if not attempted or attempted[-1]["id"] != attempt_id:
        raise ValueError("review_period_attempt_not_latest")
    same_page = {}
    rate_limit_predecessor = None
    for old in attempted:
        if old["scope"] != row["scope"] and old["identity_key"] != identity.key:
            continue
        if (recollect_day and old["id"] < attempt_id and old["reason"] == RATE_LIMIT_REQUEST
                and old["released"] is not None and rate_limit_predecessor is None):
            _reviewed_rate_limit_predecessor(ledger, instance, old, row, spec, page, scope)
            rate_limit_predecessor = old["id"]
            continue
        if (old["finished_at"] is None or old["released"] is not None or
                (old["dataset"], old["period"], old["scope"], old["outcome"], old["http_status"], old["business_status"],
                 old["identity_key"], old["identity_json"]) != (dataset, period, row["scope"], "not_sent", None, None,
                                                               identity.key, row["identity_json"])):
            raise ValueError("review_period_prior_send_unproven")
        same_page[old["id"]] = old
    proof = _period_requests(ledger, instance, same_page, attempt_id)
    prefix, total = _period_prefix(ledger, instance, province.id, account, spec, period, scope, page,
                                  include_identities=recollect_day)
    if recollect_day:
        from .production_jilin_recollect import request_fingerprint
        proof["request_fingerprint"] = request_fingerprint(spec)
        if rate_limit_predecessor is not None:
            proof["reviewed_rate_limit_predecessor"] = rate_limit_predecessor
    return {"attempt": attempt_id, "dataset": dataset, "period": period, "scope": scope, "attempt_scope": row["scope"],
            "identity_key": identity.key, "decision": decision, "reason": isolation_reason, "category": "local",
            "attempt_reason": attempt_reason,
            "next_page": page, "page_size": sizes[0], "reported_total": total, "saved_pages": prefix, **proof}


def _validate_member_recollection(ledger, instance, province, state, attempt):
    from .adapters import jilin
    from .production import _decode
    from .production_jilin_recollect import (MEMBER_PAGE_MISMATCH, MEMBER_RECOLLECTIONS, _prove_member_target,
                                            member_snapshot, request_fingerprint)
    dataset = MEMBER_RECOLLECTIONS[attempt]
    handoff = ensure_receipt(ledger, province)
    spec = validate_scope(province, [dataset])[dataset]
    hold = (state.read("dataset_holds") or {}).get(dataset) or {}
    row = ledger.db.execute(
        "SELECT a.*,i.identity_key,i.identity_json FROM attempts a JOIN attempt_identities i ON i.attempt_id=a.id "
        "WHERE a.id=?", (attempt,)).fetchone()
    if (dataset not in handoff["scope"] or not member_snapshot(spec) or spec.request["path"] != JILIN_MEMBER_LIST_PATH
            or ledger.unsettled() or pending_requests(ledger) or (state.read("page_cursor") or {}).get("dataset") == dataset
            or (hold.get("status"), hold.get("reason"), hold.get("until")) != ("quarantined", MEMBER_PAGE_MISMATCH, None)
            or row is None or (row["dataset"], row["scope"], row["kind"]) != (dataset, "p0002", "collect")
            or _day_recollect_receipt(ledger, attempt) is not None):
        raise ValueError("review_member_recollection_not_eligible")
    period = row["period"]
    identity = task_identity(province.id, handoff["account_alias"], spec, period, page=2)
    if (row["identity_key"], row["identity_json"]) != (identity.key, canonical(identity.document()).decode()):
        raise ValueError("review_period_identity_mismatch")
    prefix, total = _period_prefix(ledger, instance, province.id, handoff["account_alias"], spec, period, "", 2,
                                  include_identities=True)
    raw, record = _quarantined_page(instance, dataset, period, attempt, MEMBER_PAGE_MISMATCH)
    parsed = _decode(jilin, spec, period, 2, raw)
    count, done = collection_page_result(Result(None, Response(200, "application/json", raw)),
                                         spec.request["pagination"], {"page": 2, "reported_total": total})
    if (done or count != 20 or len(parsed.rows) != count or parsed.pagination["reported_pages"] != total // 2
            or parsed.pagination["reported_pages"] == parsed.pagination["expected_pages"]):
        raise ValueError("review_member_quarantine_mismatch")
    target = _quarantined_request(ledger, attempt, spec.request["path"], record["sha256"])
    entry = {"attempt": attempt, "dataset": dataset, "period": period, "scope": "", "attempt_scope": "p0002",
             "identity_key": identity.key, "decision": DAY_RECOLLECT, "reason": MEMBER_PAGE_MISMATCH,
             "next_page": 2, "page_size": 20, "reported_total": total, "saved_pages": prefix,
             "target_not_sent": False, "request_fingerprint": request_fingerprint(spec),
             "quarantined_member_page": {**target, "records": count}}
    _prove_member_target(ledger, entry, identity.key)
    return entry


def _quarantined_page(instance, dataset, period, attempt, reason):
    root = instance / "quarantine"
    matches = [record for _, record in _jsonl(root / "manifest.jsonl") if record.get("scope") == f"attempt_{attempt}"]
    if len(matches) != 1:
        raise ValueError("review_period_quarantine_missing")
    record = matches[0]
    digest = record.get("sha256")
    if (not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest)
            or (record.get("dataset"), record.get("period"), record.get("reason")) != (dataset, period, reason)):
        raise ValueError("review_period_quarantine_mismatch")
    path = root / dataset / period / f"attempt_{attempt}" / f"{digest}.bin"
    if path.resolve() != path or (root / record["path"]) != path or not path.is_file():
        raise ValueError("review_period_quarantine_mismatch")
    raw = path.read_bytes()
    if len(raw) != record.get("size") or hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("review_period_quarantine_mismatch")
    return raw, record


def _quarantined_request(ledger, attempt, path, digest):
    requests = ledger.db.execute("SELECT run,sequence,ended_at FROM production_requests WHERE attempt_id=?",
                                 (attempt,)).fetchall()
    if len(requests) != 1:
        raise ValueError(REQUEST_EVIDENCE_MISMATCH)
    return {**dict(requests[0]), "path": path, "sha256": digest}


def _validate_publication_resize(ledger, instance, province, state, attempt):
    from .production import _has_snapshot_leaf
    from .production_jilin_recollect import (PUBLICATION_MISMATCH, PUBLICATION_RESIZE_DATASET,
                                            PUBLICATION_RESIZE_SIZE, _prove_publication_resize, request_fingerprint)
    dataset, period = PUBLICATION_RESIZE_DATASET, "2026-11-23"
    handoff = ensure_receipt(ledger, province)
    spec = validate_scope(province, [dataset])[dataset]
    hold = (state.read("dataset_holds") or {}).get(dataset) or {}
    if (dataset not in handoff["scope"] or not _has_snapshot_leaf(spec) or spec.request["pagination"]["page_size"] != 1000
            or ledger.unsettled() or pending_requests(ledger) or (state.read("page_cursor") or {}).get("dataset") == dataset
            or (hold.get("status"), hold.get("reason"), hold.get("until")) != ("quarantined", PUBLICATION_MISMATCH, None)
            or _day_recollect_receipt(ledger, attempt) is not None):
        raise ValueError("review_publication_resize_not_eligible")
    account = handoff["account_alias"]
    first = task_identity(province.id, account, spec, period, page=1)
    second = task_identity(province.id, account, Engine._sized(spec, 20), period, page=2)
    resized = Engine._sized(spec, PUBLICATION_RESIZE_SIZE)
    resize_identity = task_identity(province.id, account, resized, period, page=1)
    first_page = _formal_page(ledger, instance, first, period, "")
    if (first_page is None or first_page[1] != "saved" or first_page[2]["source_attempt_id"] != 28126
            or first_page[2]["sha256"] != "3f26d7371059f6681aef0f97d0731a01cb26d41a7970bde8cd9551b16ad058b9"
            or ledger.consumed_identity(resize_identity.key)):
        raise ValueError("review_publication_resize_original_mismatch")
    originals = [record for _, record in _jsonl(instance / "original/manifest.jsonl")
                 if (record.get("dataset"), record.get("period")) == (dataset, period)]
    if (len(originals) != 1 or originals[0].get("records") != 20
            or _verify_original(instance / "original", originals[0], first, "p0001") != first_page[0]):
        raise ValueError("review_publication_resize_original_mismatch")
    _, quarantine = _quarantined_page(instance, dataset, period, attempt, PUBLICATION_MISMATCH)
    if (quarantine["sha256"] != "3d2148312e8f6d13679225adedb9fe412f66a24abff3a06d7bb94af2cb11b25c"
            or (quarantine.get("page_number"), quarantine.get("identity_key")) != (2, second.key)):
        raise ValueError("review_publication_resize_original_mismatch")
    target = _quarantined_request(ledger, attempt, spec.request["path"], quarantine["sha256"])
    entry = {"attempt": attempt, "dataset": dataset, "period": period, "scope": "", "attempt_scope": "p0002",
             "identity_key": second.key, "decision": DAY_RECOLLECT, "reason": "isolated:" + PUBLICATION_MISMATCH,
             "next_page": 2, "page_size": PUBLICATION_RESIZE_SIZE, "reported_total": 34,
             "saved_pages": [{"page": 1, "sha256": originals[0]["sha256"], "identity_key": first.key, "records": 20}],
             "target_not_sent": False, "request_fingerprint": request_fingerprint(resized),
             "quarantined_publication_page": target, "native_page_size": PUBLICATION_RESIZE_SIZE,
             "resize_identity_key": resize_identity.key}
    _prove_publication_resize(ledger, entry)
    return entry


def _validate_publication_native_review(ledger, instance, province, state, attempt):
    from .production import _has_snapshot_leaf, _jilin_page_requests_unsent
    from .production_jilin_recollect import (PUBLICATION_MISMATCH, PUBLICATION_NATIVE_SIZE, PUBLICATION_RESIZE_ATTEMPT,
                                            PUBLICATION_RESIZE_SIZE, _prove_publication_resize, request_fingerprint)

    handoff = ensure_receipt(ledger, province)
    dataset, period, scope = "JL450", "2026-11-23", ""
    reason = "jilin_menu_leaf_not_loaded"
    spec = validate_scope(province, [dataset])[dataset]
    hold = (state.read("dataset_holds") or {}).get(dataset, {})
    plan = _day_recollect_receipt(ledger, PUBLICATION_RESIZE_ATTEMPT)
    trial = ledger.db.execute(
        "SELECT a.id,r.identity_key FROM attempts a JOIN jilin_day_recollection_attempts r ON r.attempt_id=a.id "
        "JOIN attempt_identities i ON i.attempt_id=a.id AND i.identity_key=r.identity_key "
        "WHERE a.id=? AND a.kind='collect' AND a.dataset=? AND a.period=? AND a.scope='p0001' "
        "AND a.outcome='not_sent' AND a.reason=? AND a.http_status IS NULL AND a.business_status IS NULL "
        "AND a.finished_at>=a.started_at AND r.source_attempt_id=? AND r.page=1 AND r.comparison IS NULL "
        "AND r.received_sha256 IS NULL AND r.previous_sha256 IS NULL "
        "AND NOT EXISTS (SELECT 1 FROM jilin_day_recollection_attempts WHERE source_attempt_id=? AND attempt_id<>a.id) "
        "AND NOT EXISTS (SELECT 1 FROM attempts WHERE dataset=a.dataset AND kind='collect' AND id>a.id)",
        (attempt, dataset, period, reason, PUBLICATION_RESIZE_ATTEMPT, PUBLICATION_RESIZE_ATTEMPT),
    ).fetchone()
    task = ledger.task(dataset, period, scope)
    if (dataset not in handoff["scope"] or not _has_snapshot_leaf(spec)
            or spec.request["pagination"]["page_size"] != PUBLICATION_NATIVE_SIZE
            or ledger.unsettled() or pending_requests(ledger) or (state.read("page_cursor") or {}).get("dataset") == dataset
            or (hold.get("status"), hold.get("reason"), hold.get("until")) != ("paused", reason, None)
            or plan is None or (plan["dataset"], plan["period"], plan["scope"], plan["status"]) != (dataset, period, scope, "isolated")
            or plan["finished_at"] is None or trial is None or not _jilin_page_requests_unsent(ledger, attempt, spec.request["path"])
            or task is None or (task["status"], task["reason"], task["artifact_sha256"]) != ("failed", "isolated:" + reason, None)):
        raise ValueError("review_publication_native_not_eligible")
    previous = json.loads(plan["entry_json"])
    _prove_publication_resize(ledger, previous)
    if previous["native_page_size"] != PUBLICATION_RESIZE_SIZE or previous["resize_identity_key"] != trial["identity_key"]:
        raise ValueError("review_publication_native_already_authorized")
    identity = task_identity(province.id, handoff["account_alias"], spec, period, page=1)
    first_page = _formal_page(ledger, instance, identity, period, scope)
    original, = previous["saved_pages"]
    originals = [row for _, row in _jsonl(instance / "original/manifest.jsonl")
                 if (row.get("dataset"), row.get("period")) == (dataset, period)]
    _, quarantine = _quarantined_page(instance, dataset, period, PUBLICATION_RESIZE_ATTEMPT, PUBLICATION_MISMATCH)
    if (first_page is None or first_page[1] != "saved" or first_page[2]["source_attempt_id"] != 28126
            or (original["identity_key"], original["sha256"]) != (identity.key, first_page[2]["sha256"])
            or len(originals) != 1 or _verify_original(instance / "original", originals[0], identity, "p0001") != first_page[0]
            or quarantine["sha256"] != previous["quarantined_publication_page"]["sha256"]
            or any((instance / name / dataset / period / f"attempt_{attempt}").exists() for name in ("responses", "quarantine"))):
        raise ValueError("review_publication_resize_original_mismatch")
    updated = {**previous, "native_size_review_attempt": attempt, "native_page_size": PUBLICATION_NATIVE_SIZE,
               "page_size": PUBLICATION_NATIVE_SIZE, "resize_identity_key": identity.key,
               "request_fingerprint": request_fingerprint(spec)}
    _prove_publication_resize(ledger, updated)
    return {"attempt": attempt, "dataset": dataset, "period": period, "scope": scope, "decision": DAY_RECOLLECT,
            "target_not_sent": True, "native_page_size": PUBLICATION_NATIVE_SIZE, "source_attempt_id": PUBLICATION_RESIZE_ATTEMPT,
            "previous_authorization": {"entry": previous, "approval": plan["approval"], "finished_at": plan["finished_at"]},
            "request_fingerprint": updated["request_fingerprint"], "plan": updated}


def _validate_reply13_recollection(ledger, instance, province, state, attempt):
    from .adapters import jilin
    from .production import _decode, _jilin_page_requests_unsent
    from .production_jilin_recollect import (MEMBER_ONE_PAGE_REVIEWS, PUBLICATION_NATIVE_REVIEW,
                                            PUBLICATION_RESIZE_ATTEMPT, _prove_member_target,
                                            _prove_publication_resize, menu_retry_unsent, request_fingerprint)

    publication = attempt == 36472
    source = PUBLICATION_RESIZE_ATTEMPT if publication else MEMBER_ONE_PAGE_REVIEWS[attempt]
    plan = _day_recollect_receipt(ledger, source)
    if plan is None or (plan["period"], plan["scope"]) != ("2026-11-23", "") or plan["finished_at"] is None:
        raise ValueError("review_reply13_recollection_not_eligible")
    dataset, period, scope = (plan[key] for key in ("dataset", "period", "scope"))
    handoff = ensure_receipt(ledger, province)
    spec = validate_scope(province, [dataset])[dataset]
    old_entry = json.loads(plan["entry_json"])
    latest = ledger.db.execute(
        "SELECT a.*,i.identity_key FROM attempts a JOIN attempt_identities i ON a.id=i.attempt_id "
        "WHERE a.dataset=? AND a.kind='collect' ORDER BY a.id DESC LIMIT 1", (dataset,),
    ).fetchone()
    task = ledger.task(dataset, period, scope)
    hold = (state.read("dataset_holds") or {}).get(dataset)
    if (dataset != {36038: "JL594", 36047: "JL595", 36472: "JL450"}[attempt]
            or dataset not in handoff["scope"] or ledger.unsettled() or pending_requests(ledger)
            or state.blocked() or (state.read("page_cursor") or {}).get("dataset") == dataset or latest is None
            or (latest["id"], latest["period"]) != (attempt, period) or task is None
            or latest["finished_at"] is None or old_entry.get("member_one_page_review") is not None):
        raise ValueError("review_reply13_recollection_not_eligible")
    observations = []
    if attempt in (36038, 36472):
        reason = "jilin_menu_leaf_not_loaded" if publication else "jilin_report_view_not_ready"
        if (plan["status"] != "isolated" or not hold or (hold["reason"], hold.get("until")) != (reason, None)
                or (task["status"], task["reason"], task["artifact_sha256"]) != ("failed", "isolated:" + reason, None)
                or (latest["outcome"], latest["reason"], latest["http_status"], latest["business_status"])
                != ("not_sent", reason, None, None)
                or not _jilin_page_requests_unsent(ledger, attempt, spec.request["path"])
                or not menu_retry_unsent(ledger, instance, latest, plan)):
            raise ValueError("review_reply13_menu_evidence_mismatch")
        if not publication:
            facts = [record for _, record in _jsonl(instance / "evidence/production_requests.jsonl")
                     if record.get("official_attempt_id") == attempt
                     and record.get("event") == "jilin_report_readiness_pending"]
            if len(facts) != 1 or facts[0].get("reason") != "menu_selection_pending":
                raise ValueError("review_reply13_menu_evidence_mismatch")
    else:
        if (plan["status"] != "completed" or hold or (task["status"], task["reason"]) != ("saved", "pages=9,records=166")
                or latest["outcome"] != "success" or latest["http_status"] != 200):
            raise ValueError("review_reply13_previous_member_mismatch")
        observations = ledger.db.execute(
            "SELECT page,attempt_id,records,reported_total,received_sha256 FROM jilin_day_recollection_attempts "
            "WHERE source_attempt_id=? AND comparison IS NOT NULL ORDER BY page", (source,),
        ).fetchall()
        if ([row["attempt_id"] for row in observations] != list(range(36039, 36048))
                or [row["records"] for row in observations] != [20] * 8 + [6]
                or any(row["reported_total"] != 166 for row in observations)):
            raise ValueError("review_reply13_previous_member_mismatch")

    if publication:
        prior = _companion_receipt(ledger, PUBLICATION_NATIVE_REVIEW)
        original_review = json.loads(prior["entry_json"]) if prior else {}
        if original_review.get("plan") != old_entry:
            raise ValueError("review_reply13_publication_review_mismatch")
        updated = original_review["previous_authorization"]["entry"]
        _prove_publication_resize(ledger, old_entry)
        _prove_publication_resize(ledger, updated)
        if updated["request_fingerprint"] != request_fingerprint(spec.with_page_size(updated["page_size"])):
            raise ValueError("review_reply13_publication_review_mismatch")
    else:
        if attempt == 36038:
            _prove_member_target(ledger, old_entry, old_entry["identity_key"])
        raw, target = _quarantined_page(instance, dataset, period, source, old_entry["reason"])
        quarantine = _decode(jilin, spec, period, 2, raw)
        if (target["sha256"] != old_entry["quarantined_member_page"]["sha256"]
                or len(quarantine.rows) != 20):
            raise ValueError("review_reply13_previous_member_mismatch")
        if old_entry["request_fingerprint"] != request_fingerprint(spec):
            raise ValueError("review_reply13_previous_member_mismatch")
        updated = {**old_entry, "member_one_page_review": attempt}

    old_rows = []
    if not publication:
        pages = [{"page": row["page"], "sha256": row["received_sha256"], "records": row["records"]}
                 for row in observations] if observations else old_entry["saved_pages"]
        wanted = {(row["page"], row["sha256"]) for row in pages}
        originals = {(row.get("page"), row.get("sha256")): row for _, row in _jsonl(instance / "original/manifest.jsonl")
                     if (row.get("dataset"), row.get("period")) == (dataset, period)
                     and (row.get("page"), row.get("sha256")) in wanted}
        for row in pages:
            page, digest = row["page"], row["sha256"]
            identity = task_identity(province.id, handoff["account_alias"], spec, period, page=page)
            raw = _verify_original(instance / "original", originals.get((page, digest), {}), identity,
                                   collection_page_scope(scope, page), digest=digest)
            parsed = _decode(jilin, spec, period, page, raw)
            if len(parsed.rows) != row["records"] or parsed.pagination["reported_total"] != old_entry["reported_total"]:
                raise ValueError("review_reply13_previous_member_mismatch")
            old_rows.extend(canonical(item) for item in parsed.rows)

    return {"attempt": attempt, "dataset": dataset, "period": period, "scope": scope, "decision": DAY_RECOLLECT,
            "source_attempt_id": source, "previous_status": task["status"],
            "previous_artifact_sha256": task["artifact_sha256"],
            "previous_authorization": {"entry": old_entry, "approval": plan["approval"], "finished_at": plan["finished_at"]},
            "old_records": len(old_rows), "old_unique_records": len(set(old_rows)),
            "request_fingerprint": updated["request_fingerprint"], "plan": updated}


def _validate_completed_publication(ledger, instance, province, state, attempt):
    from .production_jilin_recollect import (PUBLICATION_NATIVE_REVIEW, PUBLICATION_NATIVE_SIZE,
                                            PUBLICATION_RESIZE_ATTEMPT, _prove_publication_resize, request_fingerprint)

    dataset, period, scope = "JL450", "2026-11-23", ""
    source = PUBLICATION_RESIZE_ATTEMPT
    ensure_receipt(ledger, province)
    spec = validate_scope(province, [dataset])[dataset]
    plan = _day_recollect_receipt(ledger, source)
    native = _companion_receipt(ledger, PUBLICATION_NATIVE_REVIEW)
    if plan is None or native is None or state.blocked() or ledger.unsettled() or pending_requests(ledger):
        raise ValueError("review_completed_publication_not_eligible")
    previous = json.loads(plan["entry_json"])
    updated = json.loads(native["entry_json"])["plan"]
    _prove_publication_resize(ledger, previous)
    _prove_publication_resize(ledger, updated)
    task = ledger.task(dataset, period, scope)
    hold = (state.read("dataset_holds") or {}).get(dataset)
    proof = ledger.db.execute(
        "SELECT a.id,a.outcome,a.http_status,r.page,r.records,r.reported_total,r.received_sha256 "
        "FROM jilin_day_recollection_attempts r JOIN attempts a ON a.id=r.attempt_id "
        "WHERE r.source_attempt_id=? AND a.dataset=? AND a.period=? AND a.scope='p0001' AND a.kind='collect' "
        "AND a.finished_at>=a.started_at AND r.comparison IS NOT NULL ORDER BY a.id DESC LIMIT 1",
        (source, dataset, period),
    ).fetchone()
    if (hold or task is None or (task["status"], task["reason"]) != ("saved", "pages=1,records=14")
            or proof is None or tuple(proof) != (attempt, "success", 200, 1, 14, 14, task["artifact_sha256"])
            or (plan["dataset"], plan["period"], plan["scope"], plan["status"], previous["native_page_size"])
            != (dataset, period, scope, "completed", 50) or plan["finished_at"] is None
            or spec.request["pagination"]["page_size"] != PUBLICATION_NATIVE_SIZE
            or updated["request_fingerprint"] != request_fingerprint(spec)):
        raise ValueError("review_completed_publication_not_eligible")
    originals = {row["sha256"]: row for _, row in _jsonl(instance / "original/manifest.jsonl")
                 if (row.get("dataset"), row.get("period"), row.get("scope")) == (dataset, period, "p0001")}
    digest = task["artifact_sha256"]
    latest = originals.get(digest, {})
    if latest.get("recollection_attempt_id") != attempt:
        raise ValueError("review_completed_publication_original_mismatch")
    handoff = ledger.handoff()
    for original_sha in (digest, updated["saved_pages"][0]["sha256"]):
        identity = task_identity(province.id, handoff["account_alias"], spec, period, page=1)
        _verify_original(instance / "original", originals.get(original_sha, {}), identity, "p0001", digest=original_sha)
    updated["completed_publication_review"] = attempt
    return {"attempt": attempt, "dataset": dataset, "period": period, "scope": scope, "decision": DAY_RECOLLECT,
            "source_attempt_id": source, "previous_status": task["status"], "previous_artifact_sha256": digest,
            "previous_authorization": {"entry": previous, "approval": plan["approval"], "finished_at": plan["finished_at"]},
            "native_page_size": PUBLICATION_NATIVE_SIZE, "request_fingerprint": updated["request_fingerprint"],
            "plan": updated}


def _review_period(path, province, state, attempt, decision, approval, record):
    from .production_jilin_recollect import (MEMBER_ONE_PAGE_REVIEWS, PUBLICATION_COMPLETED_REVIEW,
                                            PUBLICATION_NATIVE_REVIEW, PURPOSE, SECURITY_RESIZE_SOURCE)

    instance = path.parent
    isolating = decision == "isolated"
    recollecting = decision == DAY_RECOLLECT
    native_publication = recollecting and attempt == PUBLICATION_NATIVE_REVIEW
    completed_publication = recollecting and attempt == PUBLICATION_COMPLETED_REVIEW
    companion_recollection = recollecting and (attempt in MEMBER_ONE_PAGE_REVIEWS or attempt == 36472)
    phase = {"isolated": "attempt_reviewed", "resume-period": "period_review_resumed",
             DAY_RECOLLECT: "period_recollect_authorized"}[decision]

    def receipt_entry(ledger):
        if native_publication or companion_recollection or completed_publication:
            receipt = _companion_receipt(ledger, attempt)
            return (json.loads(receipt["entry_json"]), receipt["approval"]) if receipt else (None, None)
        if recollecting:
            receipt = _day_recollect_receipt(ledger, attempt)
            if receipt is None:
                return None, None
            preserved = json.loads(receipt["entry_json"])
            coordinates = {key: receipt[key] for key in ("dataset", "period", "scope")}
            if (not isinstance(preserved, dict) or preserved.get("attempt") != attempt or
                    any(preserved.get(key) != value for key, value in coordinates.items())):
                raise ValueError("review_attempt_receipt_mismatch")
            return preserved, receipt["approval"]
        receipt = _companion_receipt(ledger, attempt)
        if receipt is None:
            return None, None
        preserved = json.loads(receipt["entry_json"])
        if isolating and preserved.get("decision") == "isolated":
            return {key: value for key, value in preserved.items() if key != "resume"}, receipt["approval"]
        if not isolating and preserved.get("resume") is not None:
            return preserved["resume"]["entry"], preserved["resume"]["approval"]
        return None, None

    def validate(ledger):
        if native_publication:
            return _validate_publication_native_review(ledger, instance, province, state, attempt)
        if completed_publication:
            return _validate_completed_publication(ledger, instance, province, state, attempt)
        if companion_recollection:
            return _validate_reply13_recollection(ledger, instance, province, state, attempt)
        if recollecting and attempt == SECURITY_RESIZE_SOURCE:
            from .production_jilin_snapshot_review import validate_security_resize

            return validate_security_resize(ledger, instance, province, state)
        return _validate_period(ledger, instance, province, state, attempt, decision)

    with _unchanged_ledger(path) as ledger:
        ensure_receipt(ledger, province)
        entry, receipt_approval = receipt_entry(ledger)
        if entry is None:
            entry = validate(ledger)

    if receipt_approval is not None:
        if (entry["decision"], receipt_approval) != (decision, approval):
            raise ValueError("review_attempt_receipt_mismatch")
        for _, event in _jsonl(state.root / "events.jsonl", missing_ok=True):
            if event.get("phase") == phase and event.get("attempt") == attempt:
                if event != {"phase": phase, "approval": approval, **entry}:
                    raise ValueError("review_attempt_event_mismatch")
                raise ValueError("review_attempt_already_reviewed")
    else:
        with closing(Ledger(path)) as ledger, ledger.db:
            ledger.db.execute("BEGIN IMMEDIATE")
            if receipt_entry(ledger)[0] is not None or validate(ledger) != entry:
                raise ValueError("review_attempt_changed")
            dataset, period, scope = entry["dataset"], entry["period"], entry["scope"]
            record()
            entry["at"] = now_iso()
            if native_publication or companion_recollection or completed_publication:
                ledger.db.execute(REVIEW_RECEIPTS)
                ledger.db.execute("INSERT INTO jilin_attempt_reviews VALUES (?,?,?)",
                                  (attempt, canonical(entry).decode(), approval))
                ledger.db.execute("UPDATE jilin_day_recollections SET entry_json=?,status='pending',finished_at=NULL "
                                  "WHERE source_attempt_id=?", (canonical(entry["plan"]).decode(), entry["source_attempt_id"]))
                ledger.db.execute("UPDATE tasks SET status='pending',artifact_sha256=NULL,reason=?,updated_at=? "
                                  "WHERE dataset=? AND period=? AND scope=?",
                                  (PURPOSE, ledger.clock(), dataset, period, scope))
            elif recollecting:
                from .production_jilin_recollect import authorize
                authorize(ledger, entry, approval)
            elif isolating:
                ledger.db.execute(REVIEW_RECEIPTS)
                ledger.settle_task(dataset, period, "failed", scope=scope, reason=entry["reason"])
                ledger.db.execute("INSERT INTO jilin_attempt_reviews VALUES (?,?,?)",
                                  (attempt, json.dumps(entry, ensure_ascii=False), approval))
            else:
                previous = _companion_receipt(ledger, attempt)
                ledger.db.execute(REVIEW_RECEIPTS)
                ledger.db.execute("UPDATE tasks SET status='pending',reason=NULL,updated_at=? "
                                  "WHERE dataset=? AND period=? AND scope=?", (ledger.clock(), dataset, period, scope))
                # Auto-isolated periods have no earlier offline review receipt.
                saved = json.loads(previous["entry_json"]) if previous else {}
                saved["resume"] = {"entry": entry, "approval": approval}
                if previous:
                    ledger.db.execute("UPDATE jilin_attempt_reviews SET entry_json=? WHERE attempt_id=?",
                                      (json.dumps(saved, ensure_ascii=False), attempt))
                else:
                    ledger.db.execute("INSERT INTO jilin_attempt_reviews VALUES (?,?,?)",
                                      (attempt, json.dumps(saved, ensure_ascii=False), approval))

    if isolating:
        cursor = state.read("page_cursor") or {}
        if (cursor.get("dataset"), cursor.get("period"), cursor.get("scope")) == (
                entry["dataset"], entry["period"], entry["scope"]):
            state.remove("page_cursor")
    elif not recollecting:
        state.clear_unsent_streaks((entry["dataset"],))
    state.event(phase, approval=approval, **entry)
    return {"reviewed": entry, "task_status": "failed" if isolating else "pending"}


def _review_disposition(path, province, state, attempt, decision, approval, record, *, fleet_check_log=None):
    instance = path.parent

    def validate(ledger):
        if decision == RECOLLECT_AFTER_RELOGIN:
            return _validate_auth_retry(ledger, instance, province, state, attempt,
                                        relogin=_relogin_check_receipt(fleet_check_log)
                                        if fleet_check_log is not None else None)
        if decision == RESUME_RATE_LIMIT_PAGE:
            return _validate_rate_limit_retry(ledger, instance, province, state, attempt)
        if decision == RELEASE_UNSENT_MEMBER:
            return _validate_unsent_member(ledger, instance, province, state, attempt)
        if decision == RELEASE_UNSENT_MONTH:
            return _validate_unsent_month(ledger, instance, province, state, attempt)
        return _validate_companion(ledger, instance, province, state, attempt, decision)

    releasing = decision in ("recollect", RECOLLECT_AFTER_RELOGIN, RESUME_RATE_LIMIT_PAGE,
                             RELEASE_UNSENT_MEMBER, RELEASE_UNSENT_MONTH)
    with _unchanged_ledger(path) as ledger:
        ensure_receipt(ledger, province)
        receipt = _companion_receipt(ledger, attempt)
        entry = json.loads(receipt["entry_json"]) if receipt else validate(ledger)
    if receipt:
        if (entry["decision"], receipt["approval"]) != (decision, approval):
            raise ValueError("review_attempt_receipt_mismatch")
        for _, event in _jsonl(state.root / "events.jsonl", missing_ok=True):
            if event.get("phase") == "attempt_reviewed" and event.get("attempt") == attempt:
                if event != {"phase": "attempt_reviewed", "approval": approval, **entry}:
                    raise ValueError("review_attempt_event_mismatch")
                raise ValueError("review_attempt_already_reviewed")
    else:
        with closing(Ledger(path)) as ledger, ledger.db:
            ledger.db.execute("BEGIN IMMEDIATE")
            if _companion_receipt(ledger, attempt) or validate(ledger) != entry:
                raise ValueError("review_attempt_changed")
            record()
            entry["at"] = now_iso()
            if releasing:
                ledger.db.execute("INSERT INTO released_attempts VALUES (?,?,?)", (attempt, approval, ledger.clock()))
            else:
                ledger.settle_task(entry["dataset"], entry["period"], "failed", scope=entry["scope"], reason=entry["reason"])
            ledger.db.execute(REVIEW_RECEIPTS)
            ledger.db.execute("INSERT INTO jilin_attempt_reviews VALUES (?,?,?)",
                              (attempt, json.dumps(entry, ensure_ascii=False), approval))
    # A retry with the same decision and approval can finish the event after a committed review.
    state.event("attempt_reviewed", approval=approval, **entry)
    return {"reviewed": entry, "task_status": "pending" if releasing else "failed"}


def review_attempt(province, attempt, *, decision, approval, record, fleet_check_log=None):
    from .production_jilin_empty_recheck import RESTART
    from .production_jilin_reopen import RESUME_SERVICE_FAILED

    if province.id != "jilin" or decision not in (
            "isolated", "recollect", "resume-period", DAY_RECOLLECT, ISOLATE_INCOMPLETE, ISOLATE_RECOLLECTION, REOPEN,
            RESUME_SERVICE_FAILED, RESTART,
            RECOLLECT_AFTER_RELOGIN, RESUME_RATE_LIMIT_PAGE, RELEASE_UNSENT_MEMBER, RELEASE_UNSENT_MONTH, "restore-recollection",
            FIRST_PAGE_DECISION, PROOF_UNKNOWN_DECISION, RESUME_REFUNDED_PROOF, LIST_TIMEOUT_DECISION, COOLDOWN_DECISION):
        raise ValueError("production_review_isolated_only")
    if not approval.strip():
        raise ValueError("approval_required")
    if decision == RESUME_RATE_LIMIT_PAGE and approval != PAGE_VIEW_APPROVAL:
        raise ValueError("review_rate_limit_approval_required")
    if not 0 < attempt < 2**63:
        raise ValueError("review_attempt_id_invalid")
    if fleet_check_log is not None and decision not in (COOLDOWN_DECISION, RECOLLECT_AFTER_RELOGIN) and not (
            decision == ISOLATE_RECOLLECTION and attempt == REVIEWED_RECOLLECTION_5030[0]):
        raise ValueError("review_timeout_cooldown_fleet_receipt_invalid")
    instance = province.instance().resolve()
    path = instance / "ledger.sqlite3"
    if not path.is_file() or path.is_symlink():
        raise ValueError("production_handoff_required")
    validate_ledger_path(path)
    with province_owner(province.id, create=False), _stopped_worker(instance):
        state = StateStore(instance / "state")
        province = copy(province)
        province.extra_scopes = state.read("discovered_options", {}) or {}
        if decision == FIRST_PAGE_DECISION:
            return _review_first_page(path, instance, province, state, attempt, approval, record)
        if decision == PROOF_UNKNOWN_DECISION:
            return _restart_filter_proof_unknown(path, instance, province, state, attempt, approval, record)
        if decision == RESUME_REFUNDED_PROOF:
            return _resume_refunded_filter_page(path, instance, province, state, attempt, approval, record)
        if decision == LIST_TIMEOUT_DECISION:
            if attempt == INTERRUPTED_LIST_RETRY[0] or (state.blocked() or {}).get("reason") == GUARD_UNKNOWN:
                return _review_incomplete(path, province, state, attempt, approval, record)
            return _review_list_timeout(path, instance, province, state, attempt, approval, record)
        if decision == ISOLATE_RECOLLECTION:
            fleet = fleet_check_receipt(fleet_check_log) if fleet_check_log is not None else None
            return _isolate_recollection_plan(path, instance, province, state, attempt, approval, record, fleet=fleet)
        if decision in (REOPEN, RESUME_SERVICE_FAILED):
            from .production_jilin_reopen import reopen_recollection_plan

            if decision == RESUME_SERVICE_FAILED:
                if attempt != REVIEWED_RECOLLECTION_5030[0]:
                    raise ValueError("review_recollection_reopen_mismatch")
                return reopen_recollection_plan(path, instance, province, state, REVIEWED_RECOLLECTION_5030[-1],
                                               approval, record, service_failed=True)
            return reopen_recollection_plan(path, instance, province, state, attempt, approval, record)
        if decision == RESTART:
            from .production_jilin_empty_review import restart_empty_recheck

            return restart_empty_recheck(path, instance, province, state, attempt, approval, record)
        if decision == COOLDOWN_DECISION:
            return _review_incomplete(path, province, state, attempt, approval, record,
                                      fleet_check=fleet_check_receipt(fleet_check_log))
        if decision == ISOLATE_INCOMPLETE:
            with _unchanged_ledger(path) as ledger:
                row = ledger.db.execute("SELECT reason FROM attempts WHERE id=?", (attempt,)).fetchone()
            if row is not None and row["reason"] == ZERO_TOTAL_FAILURE:
                with closing(Ledger(path)) as ledger:
                    return isolate_zero_total(ledger, instance, province, state, attempt, approval, record=record)
            return _review_incomplete(path, province, state, attempt, approval, record)
        if decision in (RECOLLECT_AFTER_RELOGIN, RESUME_RATE_LIMIT_PAGE, RELEASE_UNSENT_MEMBER, RELEASE_UNSENT_MONTH):
            return _review_disposition(path, province, state, attempt, decision, approval, record,
                                        fleet_check_log=fleet_check_log)
        if decision == "restore-recollection":
            from .production_jilin_snapshot_review import restore_publication

            return restore_publication(path, province, state, attempt, approval, record)
        with _unchanged_ledger(path) as ledger:
            row = ledger.db.execute("SELECT reason FROM attempts WHERE id=?", (attempt,)).fetchone()
            page_period = decision in ("resume-period", DAY_RECOLLECT) or (
                decision == "isolated" and row is not None and row["reason"] in PAGE_PERIOD_REVIEW_REASONS)
            companion = decision == "recollect" or (row is not None and row["reason"] == TICKET_FAILURE)
            if not companion and not page_period:
                entry = _validate(ledger, province, state, attempt)
        if page_period:
            return _review_period(path, province, state, attempt, decision, approval, record)
        if companion:
            return _review_disposition(path, province, state, attempt, decision, approval, record)
        with closing(Ledger(path)) as ledger, ledger.db:
            ledger.db.execute("BEGIN IMMEDIATE")
            if _validate(ledger, province, state, attempt) != entry:
                raise ValueError("review_attempt_changed")
            record()
            task = ledger.task(entry["dataset"], entry["period"], entry["scope"])
            # Retry safely if task settlement succeeded before the block was cleared.
            if task["status"] == "pending":
                ledger.settle_task(entry["dataset"], entry["period"], "failed", scope=entry["scope"], reason=entry["reason"])
        entry["at"] = now_iso()
        isolated = state.read("isolated_items", []) or []
        previous = next((item for item in reversed(isolated) if item.get("attempt") == attempt), None)
        if previous is None:
            state.write("isolated_items", isolated[-999:] + [entry])
        else:
            entry["at"] = previous["at"]
        state.event("attempt_reviewed", approval=approval, **entry)
        state.clear_block(REVIEWABLE_REASON)
        return {"reviewed": entry, "block_cleared": REVIEWABLE_REASON}
