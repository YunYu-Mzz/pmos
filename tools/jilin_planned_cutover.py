#!/usr/bin/env python3
"""Switch the Jilin production release on its host at a settled period boundary.

Use the production Python and retain stdout as a JSONL receipt. The default
wait has no time limit and never interrupts an unfinished pagination cursor.
The source repository on the execution host must expose the current Jilin
branch refs. Use --verify-only to check a sampling release without a cutover.
"""
from __future__ import annotations

import argparse
from contextlib import closing, contextmanager
from datetime import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time


UNIT = "pmos-jilin.service"
RECOLLECT_REASON = "jilin_day_recollect"
UNSENT_REVIEW_REASONS = {"jilin_page_period_requires_review", "production_target_not_sent"}
UNKNOWN_REQUEST = "observation_unknown_request"
UNKNOWN_DECISION = "isolate-incomplete-day"
FIRST_PAGE_DECISION = "recollect-first-page-unknown"
PROOF_UNKNOWN_DECISION = "restart-filter-proof-unknown"
UNKNOWN_ISOLATION = "isolated:jilin_incomplete_page_response"
UNKNOWN_GUARD = "unknown_request_or_attempt"
REVIEWED_PAGE_VIEW = ("19ba1ec02dd74fa4ba7b7009c78bd544", 215, 44524)
PAGE_VIEW_APPROVAL = "你直接监督codex一直到吉林稳定运行起来"
RECOLLECT_ISOLATION = "isolated:jilin_page_period_requires_review"
COMPANION_RECOLLECTIONS = {
    16562: ("JL282", "success", None, "saved", "pages=75,records=749"),
    36038: ("JL594", "not_sent", "jilin_report_view_not_ready", "failed", "isolated:jilin_report_view_not_ready"),
    36047: ("JL595", "success", None, "saved", "pages=9,records=166"),
    36472: ("JL450", "not_sent", "jilin_menu_leaf_not_loaded", "failed", "isolated:jilin_menu_leaf_not_loaded"),
    36736: ("JL450", "success", None, "saved", "pages=1,records=14"),
}
NATIVE_EMPTY_ATTEMPTS = {36473: "JL227", 36741: "JL307"}
NATIVE_PAGINATION_MISMATCH = "jilin_request_response_pagination_mismatch"
PUBLICATION_UNSENT = 36958


def review_task_status(attempt, reason):
    if attempt in COMPANION_RECOLLECTIONS:
        return COMPANION_RECOLLECTIONS[attempt][3], reason
    return ("failed", reason) if reason else ("pending", None)
UNIT_FIELDS = ("ActiveState", "SubState", "MainPID", "Result", "ExecMainStartTimestampMonotonic")


class CutoverError(RuntimeError):
    pass


def require(condition, reason):
    if not condition:
        raise CutoverError(reason)


def json_file(path, fallback=None):
    try:
        value = json.loads(path.read_bytes())
    except FileNotFoundError:
        return fallback
    require(isinstance(value, dict), "invalid_state_or_metadata")
    return value


def identity(cursor):
    return None if cursor is None else tuple(cursor[key] for key in ("dataset", "period", "scope"))


def last_page(cursor):
    if cursor is None or not cursor["pages"] or "reported_total" not in cursor:
        return None
    first, size, total = cursor["pages"][0]["page"], cursor["page_size"], cursor.get("reported_total")
    require(type(first) is int and first in (0, 1) and type(size) is int and size > 0
            and type(total) is int and total >= 0, "invalid_pagination_cursor")
    return first + max(1, (total + size - 1) // size) - 1


def active_last_page(cursor, attempts):
    last = last_page(cursor)
    if last is None or len(attempts) != 1 or cursor["page"] != last:
        return False
    dataset, period, scope = identity(cursor)
    attempt_scope = (scope + "." if scope else "") + f"p{last:04d}"
    return attempts[0] == ("collect", dataset, period, attempt_scope)


def collecting(control):
    return control.get("collect") is True and not control.get("paused") and not control.get("stop_all")


def worker(unit):
    return unit["MainPID"], unit["ExecMainStartTimestampMonotonic"]


def fields_match(value, fields):
    return isinstance(value, dict) and all(key in value and value[key] == field for key, field in fields.items())


def is_sha256(value):
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) is not None


def canonical_sha256(value):
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def has_table(db, name):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def receipt_json(raw):
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        raise CutoverError(UNKNOWN_GUARD) from None
    require(isinstance(value, dict), UNKNOWN_GUARD)
    return value


def reviewed_page_view(db, events):
    run, sequence, attempt = REVIEWED_PAGE_VIEW
    facts = db.execute(
        "SELECT a.kind,a.dataset,a.period,a.scope,a.outcome,a.reason,r.method,r.path,r.charged,r.outcome,"
        "r.http_status,r.reason,r.ended_at,a.finished_at FROM production_requests r "
        "JOIN attempts a ON a.id=r.attempt_id WHERE (r.run,r.sequence,r.attempt_id)=(?,?,?)",
        (run, sequence, attempt),
    ).fetchone()
    if facts is None:
        return set()
    require(tuple(facts[:12]) == ("collect", "JL245", "2026-11-26", "p0001", "not_sent", UNKNOWN_REQUEST,
                                "POST", "/px-gateway/GatewayConfig/recordPageViews", 1, "unknown", 200,
                                UNKNOWN_REQUEST), UNKNOWN_GUARD)
    require(facts[12] is not None and facts[13] is not None and facts[12] <= facts[13], UNKNOWN_GUARD)
    require(db.execute("SELECT count(*) FROM production_requests WHERE attempt_id=? AND charged=1",
                       (attempt,)).fetchone()[0] == 1, UNKNOWN_GUARD)
    matched = set()
    with events.open(encoding="utf-8") as stream:
        for line in stream:
            if not line.endswith("\n"):
                break
            entry = receipt_json(line)
            if entry.get("approval") != PAGE_VIEW_APPROVAL:
                continue
            if (entry.get("at"), entry.get("phase"), entry.get("reason")) == (
                    "2026-11-26T00:42:55+08:00", "block_acknowledged", UNKNOWN_REQUEST):
                matched.add("ack")
            if (entry.get("at"), entry.get("phase"), entry.get("dataset"), entry.get("reason")) == (
                    "2026-11-26T00:42:56+08:00", "dataset_released", "JL245", "unsent:" + UNKNOWN_REQUEST):
                matched.add("release")
            if matched == {"ack", "release"}:
                break
    require(matched == {"ack", "release"}, UNKNOWN_GUARD)
    return {REVIEWED_PAGE_VIEW}


def reviewed_unknown(db, attempt):
    """Read the exact official isolation receipt; never rewrite an unknown fact."""
    from pmos.production_jilin_list_retry import authorized_target
    from pmos.production_jilin_review import RECOLLECTION_ISOLATION
    from pmos.production_jilin_unknown_evidence import (EXPLICIT_GUARD_TIMEOUT_REVIEW, GUARD_UNKNOWN,
                                                        INTERRUPTED_LIST_RETRY, LIST_QUERY)

    require(has_table(db, "jilin_unknown_attempt_reviews"), UNKNOWN_GUARD)
    row = db.execute(
        "SELECT r.run,r.sequence,r.entry_json,r.approval,a.kind,a.dataset,a.period,a.scope,a.outcome,"
        "a.http_status,a.business_status,a.reason,a.started_at,a.finished_at,i.identity_key,i.identity_json,"
        "p.method,p.path,p.http_status,p.outcome,p.reason,p.charged,p.started_at,p.ended_at "
        "FROM jilin_unknown_attempt_reviews r JOIN attempts a ON a.id=r.attempt_id "
        "JOIN attempt_identities i ON i.attempt_id=a.id JOIN production_requests p "
        "ON (p.run,p.sequence,p.attempt_id)=(r.run,r.sequence,r.attempt_id) "
        "WHERE r.attempt_id=? AND NOT EXISTS(SELECT 1 FROM released_attempts WHERE attempt_id=r.attempt_id)",
        (attempt,)).fetchone()
    require(row is not None, UNKNOWN_GUARD)
    (run, seq, raw, approval, kind, dataset, period, attempt_scope, outcome, http, business, reason,
     start, end, id_key, id_raw, method, path, wire_http, wire_outcome, wire_reason, charged, wire_start, wire_end) = row
    require(kind == "collect" and (outcome, http, business) == ("unknown", None, None)
            and reason in (UNKNOWN_REQUEST, GUARD_UNKNOWN)
            and (wire_outcome, wire_reason, charged) == ("unknown", reason, 1)
            and wire_end is not None and end is not None and start <= wire_start <= wire_end <= end
            and isinstance(approval, str) and approval.strip() and is_sha256(id_key)
            and isinstance(attempt_scope, str) and isinstance(dataset, str) and isinstance(period, str)
            and isinstance(method, str) and isinstance(path, str) and path.startswith("/"), UNKNOWN_GUARD)
    entry = receipt_json(raw)
    document = receipt_json(id_raw)
    if reason == GUARD_UNKNOWN:
        evidence = entry.get("incomplete_target") or {}
        counts = entry.get("timeout_counts") or {}
        explicit_review = (entry.get("explicit_guard_timeout_review") is True
                           and (attempt, dataset, period, attempt_scope) == EXPLICIT_GUARD_TIMEOUT_REVIEW)
        require(approval == PAGE_VIEW_APPROVAL and entry.get("decision") == UNKNOWN_DECISION
                and entry.get("block_reason") == GUARD_UNKNOWN and (method, path, wire_http) == ("POST", LIST_QUERY, 200)
                and evidence.get("failure") == "deadline" and fields_match(evidence.get("guard_failure"), {
                    "method": "Fetch.continueRequest"})
                and (counts.get("guard_last_hour") == 1 or explicit_review),
                UNKNOWN_GUARD)
    if entry.get("decision") == "isolate-recollection-plan":
        source, page, size = (entry.get(name) for name in ("recollection_source_attempt_id", "next_page", "page_size"))
        key = dataset, period, ""
        require(approval == PAGE_VIEW_APPROVAL and type(source) is int and 0 < source < attempt
                and type(page) is int and page >= 1 and type(size) is int and size > 0 and attempt_scope == f"p{page:04d}"
                and hash_valid_recollection_identity(document, id_raw, id_key, dataset, period, page, size)
                and fields_match(entry, {"attempt": attempt, "dataset": dataset, "period": period, "scope": "",
                                         "attempt_scope": attempt_scope, "identity_key": id_key, "no_original": True,
                                         "block_reason": UNKNOWN_REQUEST, "reason": RECOLLECTION_ISOLATION})
                and fields_match(entry.get("reviewed_attempt"), {"outcome": outcome, "http_status": http,
                                 "business_status": business, "reason": reason, "started_at": start, "finished_at": end})
                and fields_match(entry.get("incomplete_target"), {"run": run, "sequence": seq, "attempt": attempt,
                                "identity_key": id_key, "method": method, "path": path, "http_status": wire_http,
                                "outcome": wire_outcome, "reason": wire_reason, "charged": charged, "started_at": wire_start,
                                "ended_at": wire_end, "response_complete": False}), UNKNOWN_GUARD)
        plan = db.execute("SELECT entry_json,finished_at,status FROM jilin_day_recollections WHERE source_attempt_id=? AND "
                          "(dataset,period,scope)=(?,?,?)", (source, *key)).fetchone()
        reservation = db.execute("SELECT source_attempt_id,page,identity_key,previous_sha256,received_sha256,comparison "
                                 "FROM jilin_day_recollection_attempts WHERE attempt_id=?", (attempt,)).fetchone()
        task = db.execute("SELECT status,reason,artifact_sha256 FROM tasks WHERE (dataset,period,scope)=(?,?,?)", key).fetchone()
        rereview = None
        if has_table(db, "jilin_day_recollection_reopens"):
            rereview = db.execute("SELECT entry_json,approval FROM jilin_day_recollection_reopens "
                                  "WHERE (source_attempt_id,isolated_attempt_id)=(?,?)", (source, attempt)).fetchone()
        later = (rereview and rereview[1] == PAGE_VIEW_APPROVAL
                 and fields_match(receipt_json(rereview[0]), {"attempt": source, "isolated_attempt": attempt,
                                  "decision": "reopen-isolated-plan", "next_page": 1, "plan_sha256": entry.get("plan_sha256")}))
        require(plan is not None and hashlib.sha256(plan[0].encode()).hexdigest() == entry.get("plan_sha256")
                and reservation == (source, page, id_key, entry.get("previous_sha256"), None, None)
                and ((plan[1] is not None and plan[2] == "isolated" and task == ("failed", RECOLLECTION_ISOLATION, None))
                     or (later and task is not None and ((plan[1:] == (None, "pending") and task == ("pending", RECOLLECT_REASON, None))
                         or (plan[1] is not None and plan[2] == "completed" and task[0] in ("saved", "empty"))
                         or (plan[1] is not None and plan[2] == "isolated" and task[0] == "failed")))), UNKNOWN_GUARD)
        return key, not bool(later), (run, seq, attempt), entry, approval
    if entry.get("decision") == "resume-recollection-list-page":
        from pmos.production_jilin_recollect import retry_receipt
        from pmos.production_jilin_review import list_timeout_threshold_reached

        source, page, size = (entry.get(key) for key in ("recollection_source_attempt_id", "next_page", "page_size"))
        key = dataset, period, ""
        require(type(source) is int and 0 < source < attempt and type(page) is int and page >= 1
                and type(size) is int and size > 0 and attempt_scope == f"p{page:04d}"
                and (page == 1 or is_sha256(entry.get("cursor_sha256")))
                and all(is_sha256(entry.get(key)) for key in ("block_sha256", "block_canonical_sha256", "plan_sha256"))
                and hash_valid_recollection_identity(document, id_raw, id_key, dataset, period, page, size), UNKNOWN_GUARD)
        counts = entry.get("timeout_counts") or {}
        require(all(type(counts.get(name)) is int and counts[name] >= 0
                    for name in ("last_hour", "today", "failed_today")) and counts["last_hour"] >= 1
                and counts["today"] >= 1 and not list_timeout_threshold_reached(counts)
                and fields_match(entry.get("reviewed_attempt"), {"outcome": outcome, "http_status": http,
                             "business_status": business, "reason": reason, "started_at": start, "finished_at": end}),
                UNKNOWN_GUARD)
        lookup = db.cursor()
        lookup.row_factory = sqlite3.Row
        plan = lookup.execute("SELECT * FROM jilin_day_recollections WHERE source_attempt_id=? AND "
                              "(dataset,period,scope)=(?,?,?)", (source, *key)).fetchone()
        reservation = lookup.execute("SELECT r.*,a.outcome,a.http_status FROM jilin_day_recollection_attempts r "
                                     "JOIN attempts a ON a.id=r.attempt_id WHERE r.attempt_id=?", (attempt,)).fetchone()
        task = db.execute("SELECT status,reason,artifact_sha256 FROM tasks WHERE (dataset,period,scope)=(?,?,?)", key).fetchone()
        require(plan is not None and reservation is not None and task is not None
                and reservation["identity_key"] == id_key
                and ((plan["status"] == "pending" and plan["finished_at"] is None and task == ("pending", RECOLLECT_REASON, None))
                     or (plan["status"] == "completed" and plan["finished_at"] is not None and task[0] in ("saved", "empty"))
                     or (plan["status"] == "isolated" and plan["finished_at"] is not None and task[0] == "failed"))
                and retry_receipt(db, plan, reservation, attempt_scope) == entry, UNKNOWN_GUARD)
        return key, False, (run, seq, attempt), entry, approval
    if entry.get("decision") == PROOF_UNKNOWN_DECISION:
        from pmos.production_jilin_filter_coverage import proof_scope
        from pmos.production_jilin_unknown_evidence import LIST_QUERY, PROOF_UNKNOWN, PROOF_UNKNOWN_SCOPE

        target = entry.get("incomplete_target")
        counts = entry.get("timeout_counts") or {}
        page_match = re.fullmatch(r"(jlproof_[0-9a-f]{32})\.p([0-9]{4,5})", attempt_scope)
        budget, saved = entry.get("max_queries"), entry.get("verified_prefix_pages")
        require(page_match and approval == PAGE_VIEW_APPROVAL and (method, path) == ("POST", LIST_QUERY)
                and type(budget) is int and 2 <= budget <= 1000 and type(saved) is int and 0 <= saved < budget
                and fields_match(entry, {"attempt": attempt, "dataset": dataset, "period": period,
                                         "scope": attempt_scope, "identity_key": id_key, "reason": UNKNOWN_ISOLATION,
                                         "no_original": True})
                and fields_match(entry.get("reviewed_attempt"), {"outcome": outcome, "http_status": http,
                                                                  "business_status": business, "reason": reason,
                                                                  "started_at": start, "finished_at": end})
                and fields_match(document, {"province": "jilin", "dataset": dataset, "operation": "query",
                                            "page": int(page_match[2]), "period": {"kind": "day", "label": period}})
                and hashlib.sha256(id_raw.encode("utf-8")).hexdigest() == id_key
                and all(is_sha256(entry.get(field)) for field in ("proof_id", "replacement_proof_id", "verified_prefix_sha256"))
                and (entry["proof_id"] == entry["replacement_proof_id"]) == (entry.get("resume_page") is True)
                and fields_match(target, {"run": run, "sequence": seq, "attempt": attempt, "identity_key": id_key,
                                          "method": method, "path": path, "http_status": wire_http, "outcome": wire_outcome,
                                          "reason": wire_reason, "charged": charged, "started_at": wire_start, "ended_at": wire_end,
                                          "response_complete": False}), UNKNOWN_GUARD)
        dimensions = dict(document.get("dimensions") or {})
        size = dimensions.pop("_page_size", None)
        retry_after = dimensions.pop("_jilin_filter_retry_after", None)
        require(type(size) is int and size > 0 and dimensions.pop("_jilin_filter_proof", None) == entry["proof_id"]
                and proof_scope(entry["proof_id"], dimensions) == page_match[1], UNKNOWN_GUARD)
        response_stage = (target.get("stage"), target.get("headers_received"), target.get("finish_confirmed"))
        if entry.get("automatic_timeout") is True:
            from pmos.production_jilin_timeout_cooldown import BASE_DAY_LIMIT, EXTENDED_DAY_LIMIT

            day_limit = counts.get("day_limit", BASE_DAY_LIMIT)
            require(day_limit in (BASE_DAY_LIMIT, EXTENDED_DAY_LIMIT), UNKNOWN_GUARD)
            require(all(type(counts.get(name)) is int and 1 <= counts[name] < limit
                        for name, limit in (("last_hour", 3), ("today", day_limit)))
                    and (entry.get("resume_page") is not True or saved > 0 and entry.get("next_page") == int(page_match[2]))
                    and (retry_after is None or type(retry_after) is int and 0 < retry_after < attempt)
                    and (wire_http is None and response_stage == ("response", False, False)
                         or wire_http == 200 and response_stage in (("finish", True, False), ("body", True, True))), UNKNOWN_GUARD)
        else:
            require(retry_after is None and entry.get("resume_page") is not True
                    and (run, seq, attempt) == PROOF_UNKNOWN and (dataset, period, attempt_scope) == (
                    "JL254", "2026-11-26", PROOF_UNKNOWN_SCOPE) and size == 200 and budget == 512 and saved == 134
                    and wire_http == 200 and response_stage == ("finish", True, False), UNKNOWN_GUARD)
        return (dataset, period, attempt_scope), False, (run, seq, attempt), entry, approval
    scope, _, suffix = attempt_scope.rpartition(".")
    require(re.fullmatch(r"p[0-9]{4,5}", suffix) and not scope, UNKNOWN_GUARD)
    page = int(suffix[1:])
    first_page = page == 1 and entry.get("decision") == FIRST_PAGE_DECISION
    size, saved = entry.get("page_size"), entry.get("saved_pages")
    require(type(size) is int and size > 0 and (page >= 2 or first_page) and suffix == f"p{page:04d}"
            and isinstance(saved, list) and len(saved) == page - 1 and all(
                isinstance(item, dict) and type(item.get("page")) is int and item["page"] == number
                and is_sha256(item.get("identity_key")) and is_sha256(item.get("sha256"))
                and type(item.get("records")) is int and 0 < item["records"] <= size
                for number, item in enumerate(saved, 1)), UNKNOWN_GUARD)
    require(fields_match(document, {"province": "jilin", "dataset": dataset, "operation": "query", "page": page,
                                     "period": {"kind": "day", "label": period}})
            and fields_match(document.get("dimensions"), {"_page_size": size})
            and hashlib.sha256(id_raw.encode("utf-8")).hexdigest() == id_key, UNKNOWN_GUARD)
    require(fields_match(entry, {"attempt": attempt, "dataset": dataset, "period": period, "scope": scope,
                                 "attempt_scope": attempt_scope, "identity_key": id_key,
                                 "decision": FIRST_PAGE_DECISION if first_page else UNKNOWN_DECISION,
                                 "reason": UNKNOWN_ISOLATION, "next_page": page})
            and entry.get("no_original") is True
            and ((first_page and entry.get("target_not_sent") is False and method == "POST"
                  and (wire_http is None or entry.get("automatic_timeout") is True and wire_http == 200)
                  and path == "/px-spottrade-sn-out/spottradeGeneral/queryList")
                 or (not first_page and all(is_sha256(entry.get(field)) for field in
                                             ("block_sha256", "block_canonical_sha256", "cursor_sha256"))))
            and fields_match(entry.get("reviewed_attempt"), {"outcome": outcome, "http_status": http,
                             "business_status": business, "reason": reason, "started_at": start, "finished_at": end}),
            UNKNOWN_GUARD)
    target = entry.get("incomplete_target")
    require(fields_match(target, {"run": run, "sequence": seq, "attempt": attempt, "identity_key": id_key,
                                  "method": method, "path": path, "http_status": wire_http, "outcome": wire_outcome,
                                  "reason": wire_reason, "charged": charged, "started_at": wire_start,
                                  "ended_at": wire_end})
            and target.get("response_complete") is False
            and ((wire_http is None and target.get("stage") == "response"
                  and target.get("headers_received") is False and target.get("finish_confirmed") is False)
                 or (wire_http == 200 and target.get("headers_received") is True
                     and ((target.get("stage") == "finish" and target.get("finish_confirmed") is False)
                          or (target.get("stage") == "body" and target.get("finish_confirmed") is True))))
            and all(type(target.get(field)) is int for field in ("request_line", "stop_line", "response_line")), UNKNOWN_GUARD)
    if attempt == INTERRUPTED_LIST_RETRY[0] or "interrupted_retry" in entry:
        checkpoint = authorized_target(db, attempt)
        require((attempt, dataset, period, attempt_scope) == INTERRUPTED_LIST_RETRY
                and approval == PAGE_VIEW_APPROVAL and entry["decision"] == UNKNOWN_DECISION
                and (method, path, wire_http, reason) == ("POST", LIST_QUERY, None, UNKNOWN_REQUEST)
                and checkpoint is not None and (checkpoint["run"], checkpoint["sequence"], checkpoint["retry_attempt"],
                    checkpoint["failure"]) == (run, seq, None, "failed")
                and fields_match(target, {"failure": "failed", "retry_reason": "page_timeout_aborted",
                                          "net_error_code": "net::ERR_ABORTED"})
                and isinstance(entry.get("interrupted_retry"), dict)
                and 0 < target["request_line"] < target["response_line"] < target["stop_line"], UNKNOWN_GUARD)
    else:
        require(0 < target["request_line"] < target["stop_line"] < target["response_line"], UNKNOWN_GUARD)
    key = dataset, period, scope
    task = db.execute("SELECT status,reason,artifact_sha256 FROM tasks WHERE (dataset,period,scope)=(?,?,?)", key).fetchone()
    isolated = not first_page and task == ("failed", UNKNOWN_ISOLATION, None)
    if not isolated:
        require(task is not None and has_table(db, "jilin_day_recollections"), UNKNOWN_GUARD)
        plan = db.execute("SELECT status,finished_at,entry_json,approval FROM jilin_day_recollections "
                          "WHERE source_attempt_id=? AND (dataset,period,scope)=(?,?,?)", (attempt, *key)).fetchone()
        require(plan is not None and isinstance(plan[3], str) and plan[3].strip(), UNKNOWN_GUARD)
        recollection = receipt_json(plan[2])
        require(fields_match(recollection, {"attempt": attempt, "dataset": dataset, "period": period, "scope": scope,
                                            "decision": "recollect-day", "identity_key": id_key, "incomplete_target": target,
                                            "saved_pages": saved, "page_size": size, "next_page": page,
                                            "reason": UNKNOWN_ISOLATION})
                and ((plan[:2] == ("pending", None) and task == ("pending", RECOLLECT_REASON, None))
                     or (plan[0] == "completed" and plan[1] is not None and task[0] in ("saved", "empty"))
                     or (plan[0] == "isolated" and plan[1] is not None and (
                         task == ("failed", RECOLLECT_ISOLATION, None)
                         or task == ("failed", RECOLLECTION_ISOLATION, None)
                         and verified_5030_isolation(db, attempt, key, plan[2])))),
                UNKNOWN_GUARD)
    return key, isolated, (run, seq, attempt), entry, approval


def verified_5030_isolation(db, source, key, plan_json):
    from pmos.production_jilin_review import RATE_LIMIT_REQUEST, RECOLLECTION_ISOLATION, REVIEWED_RECOLLECTION_5030
    from pmos.production_jilin_unknown_evidence import LIST_QUERY

    attempt, dataset, period, page, reviewed_source = REVIEWED_RECOLLECTION_5030
    if source != reviewed_source or key != (dataset, period, "") or not has_table(db, "jilin_attempt_reviews"):
        return False
    row = db.execute(
        "SELECT r.entry_json,r.approval,a.outcome,a.reason,a.http_status,a.business_status,a.started_at,a.finished_at,"
        "i.identity_key,i.identity_json,p.source_attempt_id,p.page,p.previous_sha256,p.received_sha256,p.comparison "
        "FROM jilin_attempt_reviews r JOIN attempts a ON a.id=r.attempt_id "
        "JOIN attempt_identities i ON i.attempt_id=a.id "
        "JOIN jilin_day_recollection_attempts p ON p.attempt_id=a.id AND p.identity_key=i.identity_key "
        "WHERE r.attempt_id=? AND (a.kind,a.dataset,a.period,a.scope)=('collect',?,?,?) "
        "AND a.id NOT IN (SELECT attempt_id FROM released_attempts)", (attempt, dataset, period, f"p{page:04d}"),
    ).fetchone()
    if row is None:
        return False
    (raw, approval, outcome, reason, http, business, started, finished, identity_key, identity_json,
     linked_source, linked_page, previous_sha, received_sha, comparison) = row
    if ((approval, outcome, reason, http, business, linked_source, linked_page, received_sha, comparison) !=
            (PAGE_VIEW_APPROVAL, "failed", RATE_LIMIT_REQUEST, None, None, source, page, None, None)
            or finished is None or finished < started):
        return False
    receipt = receipt_json(raw)
    target = receipt.get("target") or {}
    wire = db.execute(
        "SELECT method,path,charged,outcome,http_status,reason,started_at,ended_at FROM production_requests "
        "WHERE (attempt_id,run,sequence)=(?,?,?)", (attempt, target.get("run"), target.get("sequence")),
    ).fetchone()
    size = receipt.get("page_size")
    return (wire is not None and type(size) is int and size > 0
            and hash_valid_recollection_identity(receipt_json(identity_json), identity_json, identity_key, dataset, period, page, size)
            and fields_match(receipt, {"attempt": attempt, "decision": "isolate-recollection-plan",
                "dataset": dataset, "period": period, "scope": "", "attempt_scope": f"p{page:04d}",
                "recollection_source_attempt_id": source, "next_page": page, "verified_prefix_pages": page - 1,
                "identity_key": identity_key, "no_original": True, "block_reason": RATE_LIMIT_REQUEST,
                "reason": RECOLLECTION_ISOLATION, "previous_sha256": previous_sha,
                "plan_sha256": hashlib.sha256(plan_json.encode()).hexdigest()})
            and fields_match(receipt.get("reviewed_attempt"), {"outcome": outcome, "reason": reason, "http_status": http,
                "business_status": business, "started_at": started, "finished_at": finished})
            and fields_match(target, {"method": "POST", "path": LIST_QUERY, "charged": 1, "outcome": "stopped",
                "http_status": 200, "reason": RATE_LIMIT_REQUEST, "business_status": "5030", "response_complete": True})
            and wire == ("POST", LIST_QUERY, 1, "stopped", 200, RATE_LIMIT_REQUEST,
                         target.get("started_at"), target.get("ended_at"))
            and wire[7] is not None and started <= wire[6] <= wire[7] <= finished)


def hash_valid_recollection_identity(document, raw, digest, dataset, period, page, size):
    return (fields_match(document, {"province": "jilin", "dataset": dataset, "operation": "query", "page": page,
                                    "period": {"kind": "day", "label": period}, "dimensions": {"_page_size": size}})
            and hashlib.sha256(raw.encode("utf-8")).hexdigest() == digest)


class Host:
    def __init__(self, releases, data, approval, *, source_repo=None):
        self.link = releases / "jilin-current"
        self.data = data
        self.instance = data / "jilin"
        self.approval = approval
        self.source_repo = source_repo
        self.held_review = None
        self.held_first_page = None
        self.held_proof = None

    @contextmanager
    def lock(self):
        descriptor = os.open(self.instance / ".jilin-planned-cutover.lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise CutoverError("another_cutover_is_running") from None
            yield
        finally:
            os.close(descriptor)

    def current(self):
        require(self.link.is_symlink(), "current_release_is_not_a_symlink")
        return self.link.resolve(strict=True)

    def state(self, name, fallback=None):
        return json_file(self.instance / "state" / f"{name}.json", fallback)

    def raw_state_sha256(self, name):
        path = self.instance / "state" / f"{name}.json"
        require(path.is_file() and path.resolve() == path, "invalid_recovery_state_file")
        return hashlib.sha256(path.read_bytes()).hexdigest()

    @contextmanager
    def stopped_instance(self):
        path = self.instance / "state" / ".worker.lock"
        require(path.is_file() and path.resolve() == path, "worker_stop_evidence_missing")
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        try:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise CutoverError("instance_worker_still_owned") from None
            yield
        finally:
            os.close(descriptor)

    def systemctl(self, *arguments, allow_failure=False):
        result = subprocess.run(["systemctl", "--user", *arguments, UNIT], check=False, timeout=30,
                                text=True, capture_output=True, env={**os.environ, "LC_ALL": "C"})
        if not allow_failure:
            require(result.returncode == 0, f"systemctl_{arguments[0]}_failed")
        return result

    def unit(self):
        values = dict(line.split("=", 1) for line in self.systemctl(
            "show", *[f"--property={field}" for field in UNIT_FIELDS]).stdout.splitlines())
        require(set(values) == set(UNIT_FIELDS), "incomplete_service_state")
        require(values["MainPID"].isdigit(), "invalid_service_pid")
        return values

    def cwd(self, pid):
        return Path("/proc", pid, "cwd").resolve(strict=True)

    def command(self, release, *arguments):
        argv = [sys.executable, "-E", "-B", "-m", "pmos", "jilin", *arguments]
        if arguments[0] != "check":
            argv += ["--approval", self.approval]
        result = subprocess.run(argv, cwd=release, timeout=40, check=False, text=True, capture_output=True,
                                env={**os.environ, "PMOS_DATA": str(self.data)})
        if result.returncode != 0:
            reason = re.fullmatch(r"error: ([a-z][a-z0-9_]{0,100})", result.stderr.strip())
            suffix = f":{reason[1]}" if reason else ""
            raise CutoverError(f"pmos_{arguments[0]}_failed{suffix}")
        value = json.loads(result.stdout)
        require(isinstance(value, dict), "invalid_pmos_receipt")
        return value

    @contextmanager
    def ledger(self):
        path = self.instance / "ledger.sqlite3"
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=3)) as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            yield db

    def queue(self):
        from pmos.production_jilin_list_retry import resolved

        with self.ledger() as db:
            attempts = db.execute("SELECT kind,dataset,period,scope FROM attempts WHERE outcome='pending'").fetchall()
            request_pending = db.execute("SELECT 1 FROM production_requests WHERE outcome='pending' LIMIT 1").fetchone()
            unknown = set()
            for attempt, in db.execute("SELECT id FROM attempts WHERE outcome='unknown'"):
                in_place = resolved(db, attempt)
                if in_place is not None:
                    unknown.add(in_place)
                    continue
                has_receipt = has_table(db, "jilin_unknown_attempt_reviews") and db.execute(
                    "SELECT 1 FROM jilin_unknown_attempt_reviews WHERE attempt_id=?", (attempt,)).fetchone()
                if attempt == self.held_review and not has_receipt:
                    unknown.add(self.verify_held_review(db, attempt))
                elif attempt == self.held_first_page and not has_receipt:
                    unknown.add(self.verify_held_first_page(db, attempt))
                elif attempt == self.held_proof and not has_receipt:
                    unknown.add(self.verify_held_proof(db, attempt))
                else:
                    unknown.add(reviewed_unknown(db, attempt)[2])
            unknown.update(reviewed_page_view(db, self.instance / "state" / "events.jsonl"))
            require(unknown == set(db.execute("SELECT run,sequence,attempt_id FROM production_requests "
                                             "WHERE outcome='unknown'")), UNKNOWN_GUARD)
            retry = db.execute("SELECT 1 FROM production_retry LIMIT 1").fetchone()
        require(not retry, "site_backoff_active")
        return attempts, bool(request_pending)

    def verify_held_review(self, db, attempt, *, verify_events=False):
        from pmos.production_jilin_unknown_evidence import HELD_INCOMPLETE, held_incomplete
        from pmos.state import StateStore

        require(attempt == HELD_INCOMPLETE[2], "held_incomplete_attempt_not_approved")
        try:
            held_incomplete(db, StateStore(self.instance / "state"), self.approval, verify_events=verify_events)
        except ValueError as error:
            raise CutoverError(str(error)) from None
        return HELD_INCOMPLETE

    def verify_held_first_page(self, db, attempt, *, verify_events=False):
        from pmos.production_jilin_unknown_evidence import HELD_FIRST_PAGE, held_first_page
        from pmos.state import StateStore

        try:
            target, _ = held_first_page(db, StateStore(self.instance / "state"), self.approval, attempt,
                                        verify_events=verify_events)
        except ValueError as error:
            raise CutoverError(str(error)) from None
        require(target == HELD_FIRST_PAGE, "held_first_page_attempt_not_approved")
        return target

    def verify_held_proof(self, db, attempt, *, verify_events=False):
        from pmos.production_jilin_unknown_evidence import PROOF_UNKNOWN, held_proof_unknown
        from pmos.state import StateStore

        require(attempt == PROOF_UNKNOWN[2], "held_proof_attempt_not_approved")
        try:
            return held_proof_unknown(db, StateStore(self.instance / "state"), self.approval, verify_events=verify_events)
        except ValueError as error:
            raise CutoverError(str(error)) from None

    def settle_status(self, key):
        with self.ledger() as db:
            row = db.execute("SELECT status,reason FROM tasks WHERE dataset=? AND period=? AND scope=?", key).fetchone()
        return row

    def counts(self):
        with self.ledger() as db:
            result = {
                "tasks": dict(db.execute("SELECT status,COUNT(*) FROM tasks GROUP BY status")),
                "datasets": db.execute("SELECT COUNT(DISTINCT dataset) FROM tasks").fetchone()[0],
                "attempts": db.execute("SELECT COUNT(*) FROM attempts").fetchone()[0],
                "request_rows": db.execute("SELECT COUNT(*) FROM production_requests").fetchone()[0],
                "charged": db.execute("SELECT used FROM production_budget").fetchone()[0],
            }
        return result

    def review_period(self, attempt):
        with self.ledger() as db:
            if attempt == PUBLICATION_UNSENT:
                row = db.execute("SELECT dataset,period,scope,outcome,reason FROM attempts WHERE id=? AND kind='collect' "
                                 "AND finished_at>=started_at AND http_status IS NULL", (attempt,)).fetchone()
                require(row == ("JL450", "2026-11-23", "p0001", "not_sent", "jilin_category_missing"),
                        "publication_restore_attempt_mismatch")
                return ("JL450", "2026-11-23", ""), "isolated:jilin_category_missing"
            if attempt in COMPANION_RECOLLECTIONS:
                dataset, outcome, reason, _, task_reason = COMPANION_RECOLLECTIONS[attempt]
                row = db.execute("SELECT dataset,period,outcome,reason FROM attempts WHERE id=? AND kind='collect' "
                                 "AND finished_at>=started_at", (attempt,)).fetchone()
                require(row == (dataset, "2026-11-23", outcome, reason), "reply13_attempt_mismatch")
                return (dataset, "2026-11-23", ""), task_reason
            if attempt == 28127 and db.execute(
                "SELECT 1 FROM attempts WHERE id=? AND kind='collect' AND dataset='JL450' AND period='2026-11-23' "
                "AND scope='p0002' AND outcome='failed' AND http_status=200 AND finished_at>=started_at "
                "AND reason='jilin_comprehensive_leaf_render_mismatch'", (attempt,),
            ).fetchone():
                return ("JL450", "2026-11-23", ""), "isolated:jilin_comprehensive_leaf_render_mismatch"
            if attempt == 36037 and db.execute(
                "SELECT 1 FROM attempts WHERE id=? AND kind='collect' AND dataset='JL450' AND period='2026-11-23' "
                "AND scope='p0001' AND outcome='not_sent' AND finished_at>=started_at "
                "AND http_status IS NULL AND business_status IS NULL AND reason='jilin_menu_leaf_not_loaded'", (attempt,),
            ).fetchone():
                return ("JL450", "2026-11-23", ""), "isolated:jilin_menu_leaf_not_loaded"
            member = db.execute("SELECT dataset,period FROM attempts WHERE id=? AND kind='collect' AND scope='p0002' "
                                "AND outcome='failed' AND finished_at>=started_at AND http_status=200 "
                                "AND reason='jilin_reported_page_count_mismatch'", (attempt,)).fetchone()
            if member and {35205: "JL594", 35207: "JL595"}.get(attempt) == member[0]:
                return (*member, ""), None
            row = db.execute("SELECT dataset,period,scope,reason FROM attempts WHERE id=? AND kind='collect' "
                             "AND outcome='not_sent' AND finished_at>=started_at "
                             "AND http_status IS NULL AND business_status IS NULL", (attempt,)).fetchone()
            if row is None and db.execute("SELECT 1 FROM attempts WHERE id=? AND outcome='unknown'", (attempt,)).fetchone():
                key, isolated, _, _, _ = reviewed_unknown(db, attempt)
                require(isolated, "review_period_is_not_isolated")
                return key, UNKNOWN_ISOLATION
        require(row is not None and row[3] in UNSENT_REVIEW_REASONS, "recollect_attempt_is_not_a_proven_unsent_collect")
        dataset, period, scope, reason = row
        prefix, _, page = scope.rpartition(".")
        require(re.fullmatch(r"p[0-9]{4,5}", page) and int(page[1:]) >= 2, "recollect_attempt_is_not_a_continuation")
        return (dataset, period, prefix), "isolated:" + reason

    def recovery_review(self, attempt):
        with self.ledger() as db:
            _, isolated, _, entry, approval = reviewed_unknown(db, attempt)
        require(isolated and approval == self.approval, "recovery_approval_or_isolation_mismatch")
        # Isolation writes its event after committing the ledger receipt and
        # removing the reviewed cursor. A crash in that window is not approval
        # to start; the official isolation command can finish the receipt.
        path = self.instance / "state" / "events.jsonl"
        require(path.is_file() and path.resolve() == path, "recovery_isolation_event_missing")
        events = []
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                event = receipt_json(line)
                if event.get("phase") == "period_incomplete_isolated" and event.get("attempt") == attempt:
                    events.append(event)
        require(events == [{"phase": "period_incomplete_isolated", "approval": approval, **entry}],
                "recovery_isolation_event_mismatch")
        return entry

    def switch(self, old, new):
        require(self.current() == old, "current_release_changed")
        with tempfile.TemporaryDirectory(dir=self.link.parent, prefix=".jilin-current-") as directory:
            temporary = Path(directory) / "link"
            temporary.symlink_to(new)
            os.replace(temporary, self.link)
        require(self.current() == new, "symlink_readback_failed")

    @staticmethod
    def emit(event, **fields):
        print(json.dumps({"at": datetime.now().astimezone().isoformat(timespec="milliseconds"),
                          "event": event, **fields}, ensure_ascii=False), flush=True)


def verify_release(release, commit, root):
    require(release.is_absolute() and release.parent == root and release.name.startswith("jilin-")
            and release.resolve(strict=True) == release, "invalid_new_release_path")
    manifest = release / "SHA256SUMS"
    metadata = json_file(release / "RELEASE.json")
    require(metadata and metadata.get("province") == "jilin" and metadata.get("commit") == commit,
            "release_metadata_mismatch")
    checksums = manifest.read_bytes()
    sums_digest = hashlib.sha256(checksums).hexdigest()
    require(sums_digest == metadata.get("sums_sha256"), "release_manifest_mismatch")
    paths = set()
    for line in checksums.decode("utf-8").splitlines():
        match = re.fullmatch(r"([0-9a-f]{64}) [ *](.+)", line)
        require(match is not None, "invalid_release_checksum_row")
        digest, name = match.groups()
        path = release / name
        require(path.is_relative_to(release) and path not in paths and path.resolve(strict=True) == path
                and stat.S_ISREG(path.stat().st_mode), "invalid_release_checksum_path")
        with path.open("rb") as stream:
            require(hashlib.file_digest(stream, "sha256").hexdigest() == digest, "release_file_checksum_mismatch")
        paths.add(path)
    require(paths and len(paths) == metadata.get("file_count"), "release_manifest_file_count_mismatch")
    return len(paths), sums_digest


def verify_source_branch(release, commit, repository, *, expected_mode=None):
    require(repository is not None and repository.is_dir(), "source_git_repository_required")
    profile = json_file(release / "provinces/jilin/province.json")
    configured_release = (profile or {}).get("release")
    mode = configured_release.get("mode") if isinstance(configured_release, dict) else None
    branches = {"production": "province/jilin-adapt", "sampling": "province/jilin-sampling"}
    require(mode in branches and (expected_mode is None or mode == expected_mode), "unexpected_release_mode")
    branch = branches[mode]
    environment = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    try:
        observed = subprocess.run(["git", "-C", str(repository), "rev-parse", "--verify", f"refs/heads/{branch}^{{commit}}"],
                                  check=False, capture_output=True, text=True, timeout=10, env=environment)
    except (OSError, subprocess.TimeoutExpired):
        raise CutoverError("source_git_lookup_failed") from None
    require(observed.returncode == 0 and observed.stdout.strip() == commit, "release_not_at_source_branch_tip")
    return branch


class Cutover:
    def __init__(self, host, old, new, *, clock=time.monotonic, sleep=time.sleep):
        self.host, self.old, self.new = host, old, new
        self.clock, self.sleep = clock, sleep
        self.paused = None
        self.stopped_control = None
        self.cursor_key = None
        self.phase = "preflight"

    def unblocked(self):
        require(self.host.state("block") is None, "province_block_present")

    def running(self, *, release):
        observed = self.host.unit()
        require((observed["ActiveState"], observed["SubState"], observed["Result"]) == ("active", "running", "success")
                and int(observed["MainPID"]) > 0 and int(observed["ExecMainStartTimestampMonotonic"]) > 0,
                "service_not_running_normally")
        require(self.host.current() == release and self.host.cwd(observed["MainPID"]) == release,
                "service_release_does_not_match")
        return observed

    def release_branch(self, commit):
        return verify_source_branch(self.new, commit, self.host.source_repo, expected_mode="production")

    def same_worker(self):
        unit = self.running(release=self.old)
        require(worker(unit) == self.worker, "worker_changed_while_waiting")

    def cursor(self):
        cursor = self.host.state("page_cursor")
        key = identity(cursor)
        if self.cursor_key is not None and key != self.cursor_key:
            row = self.host.settle_status(self.cursor_key)
            require(row and row[0] in ("saved", "empty"), "pagination_cursor_ended_without_period_settlement")
            self.host.emit("period_finished", period=self.cursor_key, status=row[0])
        self.cursor_key = key
        if key is not None:
            holds = self.host.state("dataset_holds", {})
            require(key[0] not in holds, "current_pagination_dataset_is_held")
        return cursor

    def undo_pause(self):
        if self.paused is None:
            return
        self.same_worker()
        self.unblocked()
        require(self.host.state("control") == self.paused, "pause_control_changed")
        self.host.queue()
        require(collecting(self.host.command(self.old, "resume")), "resume_old_failed")
        self.paused = None
        self.host.emit("old_worker_resumed", pid=self.worker[0])

    def wait_until_pause_ack(self, previous, deadline):
        while self.clock() < deadline:
            self.same_worker()
            self.unblocked()
            require(self.host.state("control") == self.paused, "pause_control_changed")
            attempts, pending_request = self.host.queue()
            status = self.host.state("status", {})
            if (status != previous and str(status.get("pid")) == self.worker[0] and status.get("phase") == "paused"
                    and status.get("updated_at", "") >= self.paused["updated_at"] and not attempts and not pending_request):
                return self.cursor()
            self.sleep(0.25)
        raise CutoverError("pause_ack_timed_out")

    def active_filter_trial(self):
        return next(((name, plan["period"], "") for name, plan in self.host.state("jilin_filter_trials", {}).items()
                     if plan.get("status") == "pending" and any(
                         plan.get(field) for field in ("native", "queries", "dirty", "refresh_inventory"))), None)

    def wait_period_boundary(self, wait_seconds):
        deadline = None if wait_seconds is None else self.clock() + wait_seconds
        next_update = self.clock()
        while deadline is None or self.clock() < deadline:
            self.same_worker()
            self.unblocked()
            require(collecting(self.host.state("control", {})), "collection_control_changed")
            cursor = self.cursor()
            attempts, pending_request = self.host.queue()
            active_trial = self.active_filter_trial()
            if not active_trial and ((cursor is None and not attempts and not pending_request)
                                     or active_last_page(cursor, attempts)):
                previous = self.host.state("status", {})
                self.paused = self.host.command(self.old, "pause")
                require(self.paused.get("paused") is True and not self.paused.get("stop_all"), "pause_not_set")
                self.host.emit("pause_requested", pid=self.worker[0], period=identity(cursor))
                ack_deadline = self.clock() + 360
                if deadline is not None:
                    ack_deadline = min(deadline, ack_deadline)
                paused_cursor = self.wait_until_pause_ack(previous, ack_deadline)
                paused_trial = self.active_filter_trial()
                if paused_cursor is None and paused_trial is None:
                    return
                if paused_trial is not None:
                    self.host.emit("pause_met_prefetched_filter_trial", period=paused_trial)
                else:
                    self.host.emit("pause_met_prefetched_page", period=self.cursor_key)
                self.undo_pause()
            if self.clock() >= next_update:
                self.host.emit("waiting_for_period_end", pid=self.worker[0], period=identity(cursor) or active_trial,
                               next_page=cursor["page"] if cursor else None)
                next_update = self.clock() + 30
            last = last_page(cursor)
            self.sleep(1 if last is not None and cursor["page"] + 1 < last else 0.25)
        raise CutoverError("wait_deadline_reached")

    def require_stopped_clean(self, *, inactive=False):
        observed = self.host.unit()
        require(observed["MainPID"] == "0", "worker_still_running")
        require(observed["Result"] == "success" and (not inactive or observed["ActiveState"] == "inactive"),
                "service_did_not_stop_normally")
        self.unblocked()
        require(self.host.state("control") == self.stopped_control, "stop_all_control_changed")
        attempts, pending = self.host.queue()
        require(not attempts and not pending and self.cursor() is None, "stopped_worker_did_not_settle")

    def drain(self):
        self.same_worker()
        self.unblocked()
        require(self.host.state("control") == self.paused and self.cursor() is None
                and self.active_filter_trial() is None, "pause_boundary_changed")
        self.stopped_control = self.host.command(self.old, "stop-all")
        require(self.stopped_control.get("stop_all") is True, "stop_all_not_set")
        self.paused = None
        self.host.emit("stop_all_requested", pid=self.worker[0])
        deadline = self.clock() + 360
        while self.clock() < deadline and (unit := self.host.unit())["MainPID"] != "0":
            require(worker(unit) == self.worker and unit["Result"] == "success", "worker_changed_while_stopping")
            self.unblocked()
            self.sleep(0.25)
        self.require_stopped_clean()
        # Deactivate any pending systemd auto-restart after the worker exits.
        self.host.systemctl("stop")
        self.require_stopped_clean(inactive=True)

    def review(self, selected, *, reopen=False):
        from pmos.production_jilin_recollect import REOPEN

        before = self.host.counts()
        for attempt, (key, isolation) in selected:
            self.require_stopped_clean(inactive=True)
            member = isolation is None
            companion = COMPANION_RECOLLECTIONS.get(attempt)
            old_task = review_task_status(attempt, isolation)
            old_status = old_task[0]
            require(self.host.settle_status(key) == old_task, "review_period_is_not_isolated")
            if attempt == PUBLICATION_UNSENT:
                receipt = self.host.command(self.new, "review-attempt", str(attempt), "--decision", "restore-recollection")
                entry = receipt.get("reviewed") or {}
                require(fields_match(entry, {"attempt": attempt, "dataset": key[0], "period": key[1], "scope": key[2],
                                             "decision": "restore-recollection", "restored_attempt": 36736})
                        and is_sha256(entry.get("sha256")) and receipt.get("task_status") == "saved"
                        and self.host.settle_status(key) == ("saved", "pages=1,records=14"), "publication_restore_receipt_mismatch")
                after = self.host.counts()
                expected = dict(before["tasks"])
                expected["failed"] -= 1
                if not expected["failed"]:
                    del expected["failed"]
                expected["saved"] = expected.get("saved", 0) + 1
                require(after == {**before, "tasks": expected}, "unexpected_ledger_change_during_review")
                self.host.emit("publication_recollection_restored", result=receipt, counts=after)
                before = after
                continue
            decision = REOPEN if reopen else "recollect-day"
            self.host.emit("reviewing_recollect_day", attempt=attempt, period=key, decision=decision)
            receipt = self.host.command(self.new, "review-attempt", str(attempt), "--decision", decision)
            entry = receipt.get("reviewed") or {}
            require(isinstance(entry, dict) and tuple(entry.get(k) for k in ("dataset", "period", "scope")) == key
                    and entry.get("attempt") == attempt
                    and entry.get("decision") == decision and receipt.get("task_status") == "pending",
                    "review_receipt_does_not_match_period")
            if reopen:
                require(entry.get("next_page") == 1 and is_sha256(entry.get("plan_sha256"))
                        and type(entry.get("isolated_attempt")) is int and entry["isolated_attempt"] > attempt,
                        "reopen_recollection_receipt_mismatch")
            require(self.host.settle_status(key) == ("pending", RECOLLECT_REASON), "review_did_not_return_period_to_pending")
            after = self.host.counts()
            expected = dict(before["tasks"])
            if attempt == 16562:
                require(entry.get("snapshot_resize") is True and entry.get("previous_status") == "saved"
                        and entry.get("page_size") == 200 and len(entry.get("resize_identity_keys", ())) == 4,
                        "snapshot_resize_receipt_mismatch")
                expected["saved"] -= 1
                expected["pending"] = expected.get("pending", 0) + 1
            elif companion:
                require(entry.get("previous_status") == old_status and isinstance(entry.get("plan"), dict)
                        and isinstance(entry.get("previous_authorization"), dict), "reply13_receipt_mismatch")
                expected[old_status] -= 1
                if not expected[old_status]:
                    del expected[old_status]
                expected["pending"] = expected.get("pending", 0) + 1
                if old_status == "failed":
                    reason = companion[2]
                    require(self.host.command(self.new, "release-hold", key[0], "--reason", reason)
                            == {"released": [key[0]], "reason": reason}, "reply13_hold_not_released")
            elif member:
                require(entry.get("target_not_sent") is False and isinstance(entry.get("quarantined_member_page"), dict),
                        "invalid_member_recollection_receipt")
                reason = "jilin_reported_page_count_mismatch"
                require(self.host.command(self.new, "release-hold", key[0], "--reason", reason)
                        == {"released": [key[0]], "reason": reason}, "member_recollection_hold_not_released")
            else:
                expected["failed"] -= 1
                if not expected["failed"]:
                    del expected["failed"]
                expected["pending"] = expected.get("pending", 0) + 1
                if attempt == 28127:
                    reason = "jilin_comprehensive_leaf_render_mismatch"
                    require(entry.get("native_page_size") == 50 and entry.get("target_not_sent") is False,
                            "invalid_publication_resize_receipt")
                    require(self.host.command(self.new, "release-hold", key[0], "--reason", reason)
                            == {"released": [key[0]], "reason": reason}, "publication_resize_hold_not_released")
                if attempt == 36037:
                    reason = "jilin_menu_leaf_not_loaded"
                    require(entry.get("native_page_size") == 1000 and entry.get("target_not_sent") is True
                            and entry.get("source_attempt_id") == 28127, "invalid_publication_native_receipt")
                    require(self.host.command(self.new, "release-hold", key[0], "--reason", reason)
                            == {"released": [key[0]], "reason": reason}, "publication_native_hold_not_released")
            require(after == {**before, "tasks": expected}, "unexpected_ledger_change_during_review")
            self.host.emit("recollect_day_reviewed", attempt=attempt, period=key, result=receipt, counts=after)
            before = after

    def accept_native_empty(self, attempts):
        for attempt in attempts:
            self.require_stopped_clean(inactive=True)
            dataset = NATIVE_EMPTY_ATTEMPTS[attempt]
            key = (dataset, "2026-11-23", "")
            require(self.host.settle_status(key) == ("pending", None), "native_empty_task_changed")
            before = self.host.counts()
            receipt = self.host.command(self.new, "accept-quarantined", str(attempt))
            require(fields_match(receipt, {"attempt": attempt, "dataset": dataset, "period": key[1], "scope": "",
                                          "outcome": "empty"}) and is_sha256(receipt.get("source_sha256"))
                    and self.host.settle_status(key) == ("empty", "verified_empty_listing"),
                    "native_empty_receipt_mismatch")
            require(self.host.command(self.new, "release-hold", dataset, "--reason", NATIVE_PAGINATION_MISMATCH)
                    == {"released": [dataset], "reason": NATIVE_PAGINATION_MISMATCH}, "native_empty_hold_not_released")
            expected = dict(before["tasks"])
            expected["pending"] -= 1
            if not expected["pending"]:
                del expected["pending"]
            expected["empty"] = expected.get("empty", 0) + 1
            require(self.host.counts() == {**before, "tasks": expected}, "unexpected_ledger_change_during_review")
            self.host.emit("native_empty_accepted", result=receipt)

    def recollect_held_incomplete(self, attempt):
        from pmos.production_jilin_unknown_evidence import HELD_CURSOR, HELD_DATASET, HELD_PERIOD, HELD_REASON

        self.require_stopped_clean(inactive=True)
        key = (HELD_DATASET, HELD_PERIOD, "")
        require(self.host.settle_status(key) == ("pending", None), "held_incomplete_task_changed")
        receipt = self.host.command(self.new, "review-attempt", str(attempt), "--decision", UNKNOWN_DECISION)
        entry = self.host.recovery_review(attempt)
        require(receipt == {"reviewed": entry, "task_status": "failed"}
                and fields_match(entry, {"attempt": attempt, "held_cursor": HELD_CURSOR, "dataset": HELD_DATASET,
                                          "period": HELD_PERIOD, "scope": ""})
                and self.host.state(HELD_CURSOR) is None, "held_incomplete_isolation_mismatch")
        self.host.emit("held_incomplete_isolated", attempt=attempt, period=key, result=receipt)
        self.review([(attempt, (key, UNKNOWN_ISOLATION))])
        require(self.host.command(self.new, "release-hold", HELD_DATASET, "--reason", HELD_REASON)
                == {"released": [HELD_DATASET], "reason": HELD_REASON}, "held_incomplete_release_mismatch")
        self.host.emit("held_incomplete_released", attempt=attempt, period=key)
        self.host.held_review = None

    def recollect_held_first_page(self, attempt):
        from pmos.production_jilin_unknown_evidence import FIRST_PAGE_HOLD

        self.require_stopped_clean(inactive=True)
        receipt = self.host.command(self.new, "review-attempt", str(attempt), "--decision", FIRST_PAGE_DECISION)
        with self.host.ledger() as db:
            key, isolated, _, entry, approval = reviewed_unknown(db, attempt)
        require(not isolated and approval == self.host.approval
                and receipt == {"reviewed": entry, "task_status": "pending"}
                and self.host.settle_status(key) == ("pending", RECOLLECT_REASON), "first_page_review_receipt_mismatch")
        self.host.emit("held_first_page_reviewed", attempt=attempt, period=key, result=receipt)
        require(self.host.command(self.new, "release-hold", key[0], "--reason", FIRST_PAGE_HOLD)
                == {"released": [key[0]], "reason": FIRST_PAGE_HOLD}, "held_first_page_release_mismatch")
        self.host.emit("held_first_page_released", attempt=attempt, period=key)
        self.host.held_first_page = None

    def restart_held_proof(self, attempt):
        from pmos.production_jilin_unknown_evidence import PROOF_UNKNOWN_HOLD

        self.require_stopped_clean(inactive=True)
        receipt = self.host.command(self.new, "review-attempt", str(attempt), "--decision", PROOF_UNKNOWN_DECISION)
        with self.host.ledger() as db:
            key, isolated, _, entry, approval = reviewed_unknown(db, attempt)
        plan = self.host.state("jilin_filter_trials", {}).get(key[0], {})
        require(not isolated and approval == self.host.approval and receipt == {"reviewed": entry, "proof_status": "pending"}
                and fields_match(plan, {"status": "pending", "proof_id": entry["replacement_proof_id"], "max_queries": 512,
                                        "queries": {}, "restarted_unknown": attempt}), "proof_unknown_review_receipt_mismatch")
        self.host.emit("filter_proof_unknown_reviewed", attempt=attempt, result=receipt)
        require(self.host.command(self.new, "release-hold", key[0], "--reason", PROOF_UNKNOWN_HOLD)
                == {"released": [key[0]], "reason": PROOF_UNKNOWN_HOLD}, "proof_unknown_hold_not_released")
        self.host.held_proof = None

    def review_unsent_member(self, attempt):
        self.review_unsent(attempt, "release-unsent-member", "unsent_member_reviewed")

    def review_unsent(self, attempt, decision, event):
        self.require_stopped_clean(inactive=True)
        before = self.host.counts()
        receipt = self.host.command(self.new, "review-attempt", str(attempt), "--decision", decision)
        entry = receipt.get("reviewed") or {}
        key = tuple(entry.get(name) for name in ("dataset", "period", "scope"))
        require(decision != "release-unsent-month" or key == ("JL295", "2026-10", ""), "review_month_task_mismatch")
        require(fields_match(entry, {"attempt": attempt, "decision": decision, "page": 1,
                                     "scope": "", "no_original": True, "target_not_sent": True})
                and is_sha256(entry.get("identity_key")) and receipt.get("task_status") == "pending"
                and self.host.settle_status(key) == ("pending", None), "review_receipt_does_not_match_unsent_task")
        after = self.host.counts()
        require(before == after, "unexpected_ledger_change_during_review")
        self.host.emit(event, attempt=attempt, period=key, result=receipt, counts=after)

    def start(self, release):
        reset = self.host.systemctl("reset-failed", allow_failure=True)
        if reset.returncode != 0:
            unit = self.host.unit()
            require("not loaded" in reset.stderr and (unit["MainPID"], unit["ActiveState"], unit["SubState"], unit["Result"])
                    == ("0", "inactive", "dead", "success"), "systemctl_reset_failed_failed")
        self.host.systemctl("start")
        unit = self.running(release=release)
        self.unblocked()
        self.host.queue()
        return unit

    def recover(self, attempt, *, linked_retry_release=None):
        """Start production once an official, exact isolation is durable."""
        self.phase = "recovering_reviewed_unknown"
        require(self.host.current() == self.old, "current_release_changed")
        release = self.old
        if linked_retry_release is not None:
            from pmos.production_jilin_list_retry import predecessor

            require(self.new != self.old, "new_release_already_current")
            files, sums_digest = verify_release(self.new, linked_retry_release, self.host.link.parent)
            branch = self.release_branch(linked_retry_release)
            with self.host.ledger() as db:
                original = predecessor(db, attempt)
                latest = db.execute("SELECT id,finished_at FROM attempts ORDER BY id DESC LIMIT 1").fetchone()
            require(original is not None and latest is not None and latest[0] == attempt and latest[1] is not None
                    and time.time() >= latest[1] + 300, "linked_retry_not_ready_for_recovery")
            unit = self.host.unit()
            if (unit["MainPID"], unit["ActiveState"], unit["SubState"]) == ("0", "activating", "auto-restart"):
                with self.host.stopped_instance():
                    require(self.host.state("block", {}).get("reason") == UNKNOWN_REQUEST
                            and self.host.unit() == unit, "recovery_service_changed")
                    self.host.systemctl("stop")
                unit = self.host.unit()
            require(unit["MainPID"] == "0" and (unit["ActiveState"], unit["SubState"]) in (
                ("inactive", "dead"), ("failed", "failed")), "service_not_stopped_for_reviewed_recovery")
            self.host.command(self.new, "check")
            try:
                entry = self.host.recovery_review(attempt)
            except CutoverError:
                receipt = self.host.command(self.new, "review-attempt", str(attempt), "--decision", UNKNOWN_DECISION)
                entry = self.host.recovery_review(attempt)
                require(receipt == {"reviewed": entry, "task_status": "failed"}, "linked_retry_isolation_mismatch")
            require(fields_match(entry.get("linked_retry_original"), {"attempt": original}), "linked_retry_isolation_mismatch")
            require(self.release_branch(linked_retry_release) == branch, "source_branch_changed_while_waiting")
            self.host.emit("linked_retry_isolated", attempt=attempt, original_attempt=original,
                           checked_files=files, sums_sha256=sums_digest, source_branch=branch)
            release = self.new
        with self.host.stopped_instance():
            unit = self.host.unit()
            require(unit["MainPID"] == "0" and (unit["ActiveState"], unit["SubState"]) in (
                ("inactive", "dead"), ("failed", "failed")), "service_not_stopped_for_reviewed_recovery")
            entry = self.host.recovery_review(attempt)
            require("interrupted_retry" not in entry, "review_interrupted_list_retry_requires_login")
            pending, request_pending = self.host.queue()
            require(not pending and not request_pending and self.host.state("page_cursor") is None,
                    "stopped_worker_did_not_settle")
            block = self.host.state("block")
            protection = block if block is not None else self.host.state("block_history_last")
            require(fields_match(protection, {"reason": UNKNOWN_REQUEST, "category": "unknown"})
                    and protection.get("keepalive_allowed") is False
                    and canonical_sha256(protection) == entry["block_canonical_sha256"], "recovery_block_mismatch")
            require(self.host.current() == self.old and self.host.unit() == unit, "recovery_service_changed")
            if block is not None:
                require(self.host.raw_state_sha256("block") == entry["block_sha256"], "recovery_block_mismatch")
            if release != self.old:
                self.host.switch(self.old, release)
            if block is not None:
                require(self.host.command(release, "ack", UNKNOWN_REQUEST).get("cleared") == block, "recovery_ack_mismatch")
            self.unblocked()
            self.host.raw_state_sha256("block_history_last")  # Require a regular history file; its serialization may differ.
            require(self.host.state("block_history_last") == protection, "recovery_block_mismatch")
            if not collecting(self.host.state("control", {})):
                require(collecting(self.host.command(release, "resume")), "resume_old_failed")
            self.host.emit("reviewed_unknown_recovery_ready", attempt=attempt, period=tuple(entry[k] for k in (
                "dataset", "period", "scope")), block_sha256=entry["block_sha256"], counts=self.host.counts())
        self.phase = "starting_recovered_worker"
        require(self.host.current() == release and self.host.unit() == unit, "recovery_service_changed")
        self.unblocked()
        pending, request_pending = self.host.queue()
        require(not pending and not request_pending and self.host.state("page_cursor") is None,
                "stopped_worker_did_not_settle")
        require(collecting(self.host.state("control", {})), "collection_control_changed")
        observed = self.start(release)
        self.host.emit("reviewed_unknown_recovered", attempt=attempt, release=str(release), unit=UNIT, pid=observed["MainPID"],
                       counts=self.host.counts())

    def run(self, commit, review_attempts, wait_seconds, *, unsent_member=None, unsent_month=None,
            native_empty=(), admit_filters=(), held_incomplete_attempt=None, attachment_binding=None, attachment_probe=None,
            isolate_zero_total_attempt=None, held_first_page_attempt=None, held_proof_attempt=None, refunded_proof_attempt=None,
            restart_unsent_proof=None, resume_service_failure=None, restart_empty_recheck=None):
        self.unblocked()
        require(self.old != self.new, "new_release_already_current")
        require(self.old.parent == self.host.link.parent and self.old.name.startswith("jilin-"), "invalid_old_release_path")
        files, sums_digest = verify_release(self.new, commit, self.host.link.parent)
        branch = self.release_branch(commit)
        require(self.host.command(self.new, "check").get("ok") is True, "release_check_failed")
        self.worker = worker(self.running(release=self.old))
        if held_incomplete_attempt is not None:
            with self.host.ledger() as db:
                self.host.verify_held_review(db, held_incomplete_attempt, verify_events=True)
            self.host.held_review = held_incomplete_attempt
        if held_first_page_attempt is not None:
            with self.host.ledger() as db:
                self.host.verify_held_first_page(db, held_first_page_attempt, verify_events=True)
            self.host.held_first_page = held_first_page_attempt
        if held_proof_attempt is not None:
            with self.host.ledger() as db:
                self.host.verify_held_proof(db, held_proof_attempt, verify_events=True)
            self.host.held_proof = held_proof_attempt
        self.host.queue()
        selected = [(attempt, self.host.review_period(attempt)) for attempt in review_attempts]
        require(len({key for _, (key, _) in selected}) == len(selected), "duplicate_review_period")
        require(all(self.host.settle_status(key) == review_task_status(attempt, reason)
                    for attempt, (key, reason) in selected),
                "review_period_is_not_isolated")
        require(all(self.host.settle_status((NATIVE_EMPTY_ATTEMPTS[attempt], "2026-11-23", "")) == ("pending", None)
                    for attempt in native_empty), "native_empty_task_changed")
        scoped_filters = []
        if admit_filters:
            receipt = self.host.command(self.new, "admit-filter-proof", "--datasets", ",".join(admit_filters))
            datasets = receipt.get("datasets", {})
            require(set(datasets) == set(admit_filters) and all(
                item.get("mode") in ("no_filters", "default_union", "default_covers_options", "option_scopes",
                                     "default_and_options_empty")
                and is_sha256(item.get("sha256")) for item in datasets.values()), "filter_admission_receipt_mismatch")
            scoped_filters = [name for name in admit_filters if datasets[name]["mode"] == "option_scopes"]
            self.host.emit("filter_proofs_admitted", datasets=datasets)
        self.host.emit("preflight", old=str(self.old), new=str(self.new), commit=commit, source_branch=branch, checked_files=files,
                       sums_sha256=sums_digest,
                       pid=self.worker[0], counts=self.host.counts())
        try:
            self.phase = "waiting_for_period_end"
            self.wait_period_boundary(wait_seconds)
            self.phase = "rechecking_new_release"
            require(verify_release(self.new, commit, self.host.link.parent) == (files, sums_digest),
                    "release_changed_while_waiting")
            require(self.release_branch(commit) == branch, "source_branch_changed_while_waiting")
            self.phase = "stopping_old_worker"
            self.drain()
        except (Exception, KeyboardInterrupt):
            # Only release a pause owned by this script while the original
            # unblocked worker and its unchanged control are still present.
            if self.paused is not None:
                try:
                    self.undo_pause()
                except Exception as error:
                    self.host.emit("pause_retained", reason=_failure(error))
            raise

        self.phase = "switching_release"
        self.host.switch(self.old, self.new)
        self.host.emit("release_switched", release=str(self.new), counts=self.host.counts())
        if held_incomplete_attempt is not None:
            self.phase = "reviewing_held_incomplete_day"
            self.recollect_held_incomplete(held_incomplete_attempt)
        if held_proof_attempt is not None:
            self.phase = "reviewing_held_filter_proof"
            self.restart_held_proof(held_proof_attempt)
        if refunded_proof_attempt is not None:
            from pmos.production_jilin_filter_coverage import RESUME_REFUNDED_PROOF

            self.phase = "reviewing_refunded_filter_page"
            self.require_stopped_clean(inactive=True)
            receipt = self.host.command(self.new, "review-attempt", str(refunded_proof_attempt),
                                        "--decision", RESUME_REFUNDED_PROOF)
            entry = receipt.get("reviewed") or {}
            require(receipt.get("proof_status") == "pending" and fields_match(entry, {
                "attempt": refunded_proof_attempt, "decision": RESUME_REFUNDED_PROOF, "no_original": True,
            }) and is_sha256(entry.get("verified_prefix_sha256")), "refunded_filter_page_receipt_mismatch")
            self.host.emit("refunded_filter_page_reviewed", result=receipt)
        restart_error = None
        if restart_unsent_proof is not None:
            self.phase = "restarting_unsent_filter_proof"
            self.require_stopped_clean(inactive=True)
            try:
                receipt = self.host.command(self.new, "schedule-filter-proof", "JL291", "2026-11-26",
                                            "--max-queries", "640", "--replace-unsent-attempt", str(restart_unsent_proof))
                prior = receipt.get("replacement_for") or {}
                require(fields_match(receipt, {"dataset": "JL291", "period": "2026-11-26", "max_queries": 640})
                        and fields_match(prior, {"attempt": restart_unsent_proof, "refund_attempt": 52940,
                                                 "verified_prefix_pages": 85})
                        and is_sha256(receipt.get("proof_id")) and receipt["proof_id"] != prior.get("proof_id"),
                        "unsent_filter_proof_receipt_mismatch")
                self.host.emit("unsent_filter_proof_restarted", result=receipt)
            except CutoverError as error:
                restart_error = error
                self.host.emit("unsent_filter_proof_restart_refused", attempt=restart_unsent_proof, reason=str(error))
        if held_first_page_attempt is not None:
            self.phase = "reviewing_held_first_page"
            self.recollect_held_first_page(held_first_page_attempt)
        if isolate_zero_total_attempt is not None:
            from pmos.production_jilin_recollect import ZERO_TOTAL_FAILURE, ZERO_TOTAL_ISOLATED

            self.phase = "isolating_zero_total_continuation"
            self.require_stopped_clean(inactive=True)
            receipt = self.host.command(self.new, "review-attempt", str(isolate_zero_total_attempt),
                                        "--decision", "isolate-incomplete-day")
            entry = receipt.get("reviewed") or {}
            key = tuple(entry.get(field) for field in ("dataset", "period", "scope"))
            require(fields_match(entry, {"attempt": isolate_zero_total_attempt, "reason": ZERO_TOTAL_ISOLATED,
                                         "target_not_sent": False, "decision": "isolate-incomplete-day"})
                    and is_sha256((entry.get("quarantined_zero_total") or {}).get("sha256"))
                    and self.host.settle_status(key) == ("failed", ZERO_TOTAL_ISOLATED), "zero_total_receipt_mismatch")
            require(self.host.command(self.new, "release-hold", key[0], "--reason", ZERO_TOTAL_FAILURE)
                    == {"released": [key[0]], "reason": ZERO_TOTAL_FAILURE}, "zero_total_hold_not_released")
            self.host.emit("zero_total_day_isolated", attempt=isolate_zero_total_attempt, period=key, result=receipt)
        self.phase = "reviewing_recollect_days"
        self.review(selected)
        if native_empty:
            self.phase = "accepting_native_empty"
            self.accept_native_empty(native_empty)
        if unsent_member is not None:
            self.phase = "reviewing_unsent_member"
            self.review_unsent_member(unsent_member)
        if unsent_month is not None:
            self.phase = "reviewing_unsent_month"
            self.review_unsent(unsent_month, "release-unsent-month", "unsent_month_reviewed")
        if scoped_filters:
            self.phase = "queuing_filter_scope_backfill"
            self.require_stopped_clean(inactive=True)
            result = self.host.command(self.new, "backfill-filter-scopes", "--datasets", ",".join(scoped_filters))
            require(set(result) == set(scoped_filters), "filter_backfill_receipt_mismatch")
            self.host.emit("filter_scope_backfill_queued", datasets=result)
        if attachment_binding:
            self.phase = "queuing_attachment_binding_preflight"
            self.require_stopped_clean(inactive=True)
            source, after_attempt = attachment_binding
            options = (f"--probe-{attachment_probe}",) if attachment_probe else ()
            result = self.host.command(self.new, "schedule-attachment-preflight", "--source-sha256", source,
                                       "--after-attempt", str(after_attempt), *options)
            home_prepare = result.get("home_prepare") is True
            home_search = result.get("home_search_retry") is True
            require(fields_match(result, {"dataset": "JL449", "status": "pending", "source_sha256": source,
                                         "after_attempt": after_attempt,
                                         "max_listing_queries": 0 if home_prepare and not home_search else 1,
                                         "max_downloads": 0})
                    and (not home_prepare or attachment_probe == "home")
                    and result.get("probe_detail", False) == (attachment_probe == "detail")
                    and result.get("probe_home", False) == (attachment_probe == "home"),
                    "attachment_binding_preflight_receipt_mismatch")
            self.host.emit("attachment_binding_preflight_queued", result=result)
        if resume_service_failure is not None:
            self.phase = "resuming_recollection_service_failure"
            self.require_stopped_clean(inactive=True)
            receipt = self.host.command(self.new, "review-attempt", str(resume_service_failure), "--decision",
                                        "resume-recollection-service-unavailable")
            entry = receipt.get("reviewed") or {}
            require(receipt.get("task_status") == "pending" and fields_match(entry, {
                "attempt": resume_service_failure, "recollection_source_attempt_id": 77201, "dataset": "JL254",
                "period": "2026-04-06", "next_page": 79, "verified_prefix_pages": 78, "records_saved": 15600,
                "outcome": "failed", "reason": "site_service_unavailable"}), "recollection_service_failure_receipt_mismatch")
            self.host.emit("recollection_service_failure_resumed", result=receipt)
        if restart_empty_recheck is not None:
            self.phase = "restarting_interrupted_empty_recheck"
            self.require_stopped_clean(inactive=True)
            receipt = self.host.command(self.new, "review-attempt", str(restart_empty_recheck), "--decision",
                                        "restart-interrupted-empty-recheck")
            entry = receipt.get("reviewed") or {}
            require(receipt.get("recheck_status") == "active" and fields_match(entry, {
                "attempt": restart_empty_recheck, "dataset": "JL294", "period": "2026-11-26",
                "previous_recheck": 435, "next_page": 1, "charged": 0}) and len(entry.get("prefix", ())) == 10,
                "empty_recheck_restart_receipt_mismatch")
            released = self.host.command(self.new, "release-hold", "JL294", "--reason", "unsent:jilin_page_period_requires_review")
            require(released.get("released") == ["JL294"], "empty_recheck_hold_release_mismatch")
            self.host.emit("interrupted_empty_recheck_restarted", result=receipt)
        self.phase = "starting_new_worker"
        self.require_stopped_clean(inactive=True)
        require(collecting(self.host.command(self.new, "resume")), "resume_new_failed")
        unit = self.start(self.new)
        started_at = time.time() - (self.clock() - int(unit["ExecMainStartTimestampMonotonic"]) / 10**6)
        self.host.emit("started", release=str(self.new), commit=commit, unit=UNIT, pid=unit["MainPID"], since_epoch=started_at,
                       counts=self.host.counts())
        if restart_error is not None:
            raise restart_error


def _failure(error):
    return str(error) if isinstance(error, CutoverError) else type(error).__name__


def positive(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


def _interrupted(_signal, _frame):
    raise KeyboardInterrupt()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--new-release", type=Path)
    parser.add_argument("--new-commit")
    parser.add_argument("--source-repo", type=Path, help="Git repository with the current Jilin branch refs")
    parser.add_argument("--verify-only", action="store_true", help="verify a production or sampling release and its branch")
    parser.add_argument("--expect-current", type=Path, help="expected current release when the script starts")
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--review-attempt", action="append", default=[], type=positive,
                         help="one approved recollect-day review after the switch, before startup; repeat as needed")
    actions.add_argument("--recover-reviewed-unknown", type=positive, metavar="ATTEMPT",
                         help="acknowledge the exact officially isolated incomplete request and start the same stopped release")
    actions.add_argument("--recover-linked-retry", type=positive, metavar="ATTEMPT",
                         help="isolate a stopped linked retry pair using the verified release, then switch and recover")
    actions.add_argument("--recollect-held-incomplete", choices=[44644], type=int, metavar="ATTEMPT",
                         help="isolate and recollect the acknowledged held day after a settled release switch")
    actions.add_argument("--recollect-held-first-page", choices=[52259], type=int, metavar="ATTEMPT",
                         help="review and recollect the acknowledged held first page after a settled release switch")
    parser.add_argument("--restart-held-filter-proof", choices=[52394], type=int, metavar="ATTEMPT",
                        help="review the acknowledged held filter proof and reserve a fresh bounded proof")
    actions.add_argument("--resume-refunded-filter-proof", type=positive, metavar="ATTEMPT",
                         help="review a refunded filter proof page after the switch and keep its verified prefix")
    actions.add_argument("--restart-unsent-filter-proof", choices=[53227], type=int, metavar="ATTEMPT",
                         help="restart the approved JL291 proof after the cold pager refused the unsent continuation")
    actions.add_argument("--isolate-zero-total", type=positive, metavar="ATTEMPT",
                         help="isolate a proven zero-total continuation and release its exact hold after a switch")
    actions.add_argument("--release-unsent-member", type=positive, metavar="ATTEMPT",
                         help="review one unsent member-list attempt after the switch, before startup")
    actions.add_argument("--release-unsent-month", choices=[42907], type=int, metavar="ATTEMPT",
                         help="review the unsent JL295 month after the switch, before startup")
    parser.add_argument("--accept-native-empty", type=positive, action="append", default=[], metavar="ATTEMPT")
    parser.add_argument("--admit-filter-proof", action="append", default=[], metavar="DATASET")
    parser.add_argument("--resume-recollection-service-failure", choices=[89710], type=int, metavar="ATTEMPT")
    parser.add_argument("--restart-interrupted-empty-recheck", choices=[89155], type=int, metavar="ATTEMPT")
    parser.add_argument("--attachment-source-sha256")
    parser.add_argument("--attachment-binding-after-attempt", type=positive)
    attachment_probe = parser.add_mutually_exclusive_group()
    attachment_probe.add_argument("--attachment-detail-probe", dest="attachment_probe", action="store_const", const="detail")
    attachment_probe.add_argument("--attachment-home-probe", dest="attachment_probe", action="store_const", const="home")
    parser.add_argument("--wait-seconds", type=positive, help="optional limit on waiting for a safe boundary")
    parser.add_argument("--approval", required=True)
    args = parser.parse_args()
    if not args.approval.strip():
        parser.error("--approval must be nonempty")
    if (len(set(args.admit_filter_proof)) != len(args.admit_filter_proof)
            or any(not re.fullmatch(r"JL[0-9]{3}", dataset) for dataset in args.admit_filter_proof)
            or args.recover_reviewed_unknown and args.admit_filter_proof):
        parser.error("invalid filter proof dataset list")
    if (len(set(args.accept_native_empty)) != len(args.accept_native_empty)
            or not set(args.accept_native_empty) <= NATIVE_EMPTY_ATTEMPTS.keys()
            or args.recover_reviewed_unknown and args.accept_native_empty):
        parser.error("invalid native empty acceptance attempts")
    attachment_binding = None
    if args.attachment_source_sha256 is not None or args.attachment_binding_after_attempt is not None:
        if (args.recover_reviewed_unknown or not is_sha256(args.attachment_source_sha256)
                or args.attachment_binding_after_attempt is None):
            parser.error("an attachment binding preflight requires its source SHA and prior attempt at a release switch")
        attachment_binding = args.attachment_source_sha256, args.attachment_binding_after_attempt
    if args.attachment_probe and attachment_binding is None:
        parser.error("an attachment probe requires its source SHA and prior attempt")
    if args.verify_only and any((args.expect_current, args.wait_seconds, args.review_attempt, args.recover_reviewed_unknown,
                                 args.recover_linked_retry,
                                 args.recollect_held_incomplete, args.recollect_held_first_page, args.isolate_zero_total,
                                 args.release_unsent_member, args.release_unsent_month,
                                 args.accept_native_empty, args.admit_filter_proof, attachment_binding,
                                 args.restart_held_filter_proof, args.resume_refunded_filter_proof, args.restart_unsent_filter_proof,
                                 args.resume_recollection_service_failure, args.restart_interrupted_empty_recheck)):
        parser.error("--verify-only cannot be combined with a cutover or recovery action")
    if args.recover_reviewed_unknown:
        if args.expect_current is None or any(value is not None for value in (
                args.new_release, args.new_commit, args.wait_seconds, args.source_repo, args.restart_held_filter_proof)) or args.verify_only:
            parser.error("--recover-reviewed-unknown requires --expect-current and cannot be combined with a release switch")
    elif (args.new_release is None or args.new_commit is None
          or args.source_repo is None or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", args.new_commit)):
        parser.error("a release check or switch requires --new-release, --new-commit and --source-repo")
    if args.recover_linked_retry and (args.expect_current is None or any((args.wait_seconds, args.accept_native_empty,
            args.admit_filter_proof, attachment_binding, args.restart_held_filter_proof))):
        parser.error("--recover-linked-retry requires --expect-current and cannot be combined with other work")
    if (args.recover_reviewed_unknown or args.recover_linked_retry) and (
            args.resume_recollection_service_failure or args.restart_interrupted_empty_recheck):
        parser.error("recollection and empty recheck reviews require a planned cutover")
    os.umask(0o077)
    signal.signal(signal.SIGTERM, _interrupted)
    signal.signal(signal.SIGHUP, _interrupted)
    host = Host(Path.home() / "pmos-releases", Path.home() / "pmos-data" / "jilin-prod", args.approval,
                source_repo=args.source_repo)
    cutover = None
    try:
        if args.verify_only:
            files, sums_digest = verify_release(args.new_release, args.new_commit, host.link.parent)
            branch = verify_source_branch(args.new_release, args.new_commit, host.source_repo)
            host.emit("release_verified", commit=args.new_commit, source_branch=branch,
                      checked_files=files, sums_sha256=sums_digest)
            return 0
        with host.lock():
            old = host.current()
            require(args.expect_current is None or old == args.expect_current, "unexpected_current_release")
            cutover = Cutover(host, old, args.new_release)
            if args.recover_reviewed_unknown:
                cutover.recover(args.recover_reviewed_unknown)
            elif args.recover_linked_retry:
                cutover.recover(args.recover_linked_retry, linked_retry_release=args.new_commit)
            else:
                cutover.run(args.new_commit, args.review_attempt, args.wait_seconds, unsent_member=args.release_unsent_member,
                            unsent_month=args.release_unsent_month, native_empty=args.accept_native_empty,
                            admit_filters=args.admit_filter_proof, attachment_binding=attachment_binding,
                            attachment_probe=args.attachment_probe,
                            held_incomplete_attempt=args.recollect_held_incomplete,
                            isolate_zero_total_attempt=args.isolate_zero_total,
                            held_first_page_attempt=args.recollect_held_first_page,
                            held_proof_attempt=args.restart_held_filter_proof,
                            refunded_proof_attempt=args.resume_refunded_filter_proof,
                            restart_unsent_proof=args.restart_unsent_filter_proof,
                            resume_service_failure=args.resume_recollection_service_failure,
                            restart_empty_recheck=args.restart_interrupted_empty_recheck)
    except (Exception, KeyboardInterrupt) as error:
        fields = {"phase": cutover.phase if cutover else "preflight", "reason": _failure(error)}
        for name, read in (("release", lambda: str(host.current())), ("unit", host.unit),
                           ("control", lambda: host.state("control"))):
            try:
                fields[name] = read()
            except Exception:
                pass
        host.emit("cutover_stopped", **fields)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
