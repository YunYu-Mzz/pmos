"""One approved collection of an isolated Jilin day, retaining both versions."""

import hashlib
import json
import re
from sqlite3 import Row

from .contracts import canonical, period_matches
from .engine import collection_page_scope, settle_collection_task, store_collection_result
from .faults import Fault
from .production_jilin_unknown_evidence import (FIRST_PAGE_DECISION, GUARD_UNKNOWN, LIST_QUERY, PAGE_VIEW_APPROVAL,
                                                RECOLLECT_PAGE_TIMEOUT, UNKNOWN_REQUEST)
from .spec import scope_key


PURPOSE = "jilin_day_recollect"
REOPEN = "reopen-isolated-plan"
REFUSED = "jilin_day_recollect_not_authorized"
EVIDENCE = "jilin_day_recollect_evidence_mismatch"
INCOMPLETE_ISOLATED = "isolated:jilin_incomplete_page_response"
ZERO_TOTAL_FAILURE = "jilin_page_row_count_mismatch"
ZERO_TOTAL_ISOLATED = "isolated:jilin_continuation_zero_total"
MEMBER_PAGE_MISMATCH = "jilin_reported_page_count_mismatch"
MEMBER_RECOLLECTIONS = {35205: "JL594", 35207: "JL595"}
MEMBER_ONE_PAGE_REVIEWS = {36038: 35205, 36047: 35207}
PUBLICATION_RESIZE_ATTEMPT = 28127
PUBLICATION_RESIZE_DATASET = "JL450"
PUBLICATION_RESIZE_SIZE = 50
PUBLICATION_MISMATCH = "jilin_comprehensive_leaf_render_mismatch"
PUBLICATION_NATIVE_REVIEW = 36037
PUBLICATION_NATIVE_SIZE = 1000
PUBLICATION_COMPLETED_REVIEW = 36736
SECURITY_RESIZE_SOURCE = 16562
SECURITY_RESIZE_SIZE = 200
SECURITY_RESIZE_TASK = ("JL282", "2026-11-23", "")
MENU_RETRY_DATASETS = frozenset({"JL450", "JL594"})
REFUNDED_NETWORK_FAILURES = ("empty_response", "connection_closed", "connection_refused", "connection_reset")
LARGE_DATASETS = frozenset({"JL253", "JL254", "JL255", "JL262", "JL287", "JL291", "JL292", "JL293", "JL294",
                            "JL296", "JL297"})

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS jilin_day_recollections(
        source_attempt_id INTEGER PRIMARY KEY REFERENCES attempts(id),
        dataset TEXT NOT NULL, period TEXT NOT NULL, scope TEXT NOT NULL,
        entry_json TEXT NOT NULL, approval TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('pending','completed','isolated')),
        finished_at REAL, UNIQUE(dataset,period,scope))""",
    """CREATE TABLE IF NOT EXISTS jilin_day_recollection_attempts(
        attempt_id INTEGER PRIMARY KEY REFERENCES attempts(id),
        source_attempt_id INTEGER NOT NULL REFERENCES jilin_day_recollections(source_attempt_id),
        page INTEGER NOT NULL CHECK(page>=1), identity_key TEXT NOT NULL,
        previous_sha256 TEXT, received_sha256 TEXT, records INTEGER, reported_total INTEGER,
        comparison TEXT CHECK(comparison IN ('same','changed','new','empty')))""",
    "CREATE INDEX IF NOT EXISTS jilin_day_recollection_pages ON jilin_day_recollection_attempts(source_attempt_id,page)",
)
REOPEN_SCHEMA = """CREATE TABLE IF NOT EXISTS jilin_day_recollection_reopens(
    source_attempt_id INTEGER NOT NULL REFERENCES jilin_day_recollections(source_attempt_id),
    isolated_attempt_id INTEGER NOT NULL REFERENCES attempts(id),
    entry_json TEXT NOT NULL, approval TEXT NOT NULL, PRIMARY KEY(source_attempt_id,isolated_attempt_id))"""


def request_fingerprint(spec):
    return hashlib.sha256(canonical({"request": spec.request, "response": spec.response, "period": spec.period,
                                     "decoder": spec.source["decoder_contract"], "menu_path": spec.source.get("menu_path"),
                                     "identity": spec.source.get("identity_contract")})).hexdigest()


def member_snapshot(spec):
    return (spec.id in MEMBER_RECOLLECTIONS.values() and spec.period["kind"] == "snapshot"
            and spec.documents is None and not spec.scopes
            and spec.request["pagination"].get("page_size") == 20
            and spec.source["decoder_contract"].get("pages_diagnostic_only") is True)


def authorize(ledger, entry, approval):
    """Record the operator's verified prefix and reopen this day. Caller owns the transaction."""
    dataset, period, scope = (entry[key] for key in ("dataset", "period", "scope"))
    task = ledger.task(dataset, period, scope)
    prefix = entry["saved_pages"]
    handoff = ledger.handoff() or {}
    member = entry.get("quarantined_member_page") is not None
    first_page = entry.get("next_page") == 1 and entry.get("incomplete_target") is not None
    security = entry.get("snapshot_resize") is True and entry["attempt"] == SECURITY_RESIZE_SOURCE
    expected_task = ("pending", None, None) if member or first_page else ("failed", entry["reason"], None)
    if security:
        if (dataset, period, scope) != SECURITY_RESIZE_TASK or len(prefix) != 75 or entry["page_size"] != SECURITY_RESIZE_SIZE:
            raise ValueError(REFUSED)
        expected_task = ("saved", "pages=75,records=749", prefix[-1]["sha256"])
    if (not ledger.db.in_transaction or handoff.get("province") != "jilin" or dataset not in handoff["scope"]
            or not approval.strip() or not re.fullmatch(r"[a-f0-9]{64}", entry["request_fingerprint"])
            or entry["decision"] != "recollect-day"
            or task is None or (task["status"], task["reason"], task["artifact_sha256"]) != expected_task
            or (not prefix and not first_page) or [item["page"] for item in prefix] != list(range(1, entry["next_page"]))
            or any(not re.fullmatch(r"[a-f0-9]{64}", item[key]) for item in prefix for key in ("identity_key", "sha256"))):
        raise ValueError(REFUSED)
    if entry.get("native_page_size") is not None:
        _prove_publication_resize(ledger, entry)
    elif member:
        _prove_member_target(ledger, entry, entry["identity_key"])
    elif entry.get("incomplete_target") is not None:
        _prove_incomplete_target(ledger, entry, entry["attempt"], entry["attempt_scope"], entry["identity_key"])
    elif entry.get("quarantined_zero_total") is not None:
        _prove_zero_total_target(ledger, entry, entry["identity_key"])
    elif not security and entry.get("target_not_sent") is not True:
        raise ValueError(REFUSED)
    for statement in SCHEMA:
        ledger.db.execute(statement)
    if ledger.db.execute("SELECT 1 FROM jilin_day_recollections WHERE source_attempt_id=? OR (dataset=? AND period=? AND scope=?)",
                         (entry["attempt"], dataset, period, scope)).fetchone():
        raise ValueError("jilin_day_recollect_already_authorized")
    ledger.db.execute("INSERT INTO jilin_day_recollections VALUES(?,?,?,?,?,?,'pending',NULL)",
                      (entry["attempt"], dataset, period, scope, canonical(entry).decode(), approval))
    ledger.db.execute("UPDATE tasks SET status='pending',artifact_sha256=NULL,reason=?,updated_at=? WHERE dataset=? AND period=? AND scope=?",
                      (PURPOSE, ledger.clock(), dataset, period, scope))


def pending_task(ledger, enabled):
    if not enabled or not ledger._table_exists("jilin_day_recollections"):
        return None
    return ledger.db.execute(
        "SELECT t.* FROM jilin_day_recollections r JOIN tasks t USING(dataset,period,scope) "
        "WHERE r.status='pending' AND t.status='pending' AND t.reason=? AND t.dataset IN (" +
        ",".join("?" for _ in enabled) + ") ORDER BY r.source_attempt_id LIMIT 1", (PURPOSE, *enabled)).fetchone()


def plan_for(ledger, dataset, period, scope):
    if not ledger._table_exists("jilin_day_recollections"):
        return None
    return ledger.db.execute(
        "SELECT * FROM jilin_day_recollections WHERE (dataset,period,scope)=(?,?,?) AND status='pending'",
        (dataset, period, scope)).fetchone()


def member_one_page_plan(ledger, source):
    if source not in MEMBER_RECOLLECTIONS or not ledger._table_exists("jilin_day_recollections"):
        return None
    row = ledger.db.execute("SELECT entry_json FROM jilin_day_recollections WHERE source_attempt_id=?",
                            (source,)).fetchone()
    if row is None:
        return None
    plan = json.loads(row["entry_json"])
    return plan if MEMBER_ONE_PAGE_REVIEWS.get(plan.get("member_one_page_review")) == source else None


def _attempt_floor(ledger, source):
    reopen = latest_reopen(ledger, source)
    if reopen is not None:
        return reopen["isolated_attempt_id"]
    if source == PUBLICATION_RESIZE_ATTEMPT:
        row = ledger.db.execute("SELECT json_extract(entry_json,'$.completed_publication_review') "
                                "FROM jilin_day_recollections WHERE source_attempt_id=?", (source,)).fetchone()
        if row and row[0] == PUBLICATION_COMPLETED_REVIEW:
            return PUBLICATION_COMPLETED_REVIEW
    plan = member_one_page_plan(ledger, source)
    return plan["member_one_page_review"] if plan else 0


def latest_reopen(ledger, source):
    if not ledger._table_exists("jilin_day_recollection_reopens"):
        return None
    return ledger.db.execute("SELECT * FROM jilin_day_recollection_reopens WHERE source_attempt_id=? "
                             "ORDER BY isolated_attempt_id DESC LIMIT 1", (source,)).fetchone()


def reopen_evidence(ledger, plan):
    source = plan["source_attempt_id"]
    review = latest_reopen(ledger, source)
    if review is None:
        return None
    entry = json.loads(review["entry_json"])
    if (review["approval"] != PAGE_VIEW_APPROVAL or (entry.get("decision"), entry.get("attempt"),
            entry.get("isolated_attempt"), entry.get("plan_sha256")) != (REOPEN, source, review["isolated_attempt_id"],
            hashlib.sha256(plan["entry_json"].encode()).hexdigest()) or entry.get("next_page") != 1):
        raise ValueError(EVIDENCE)
    return entry


def baseline_page(plan_entry, reopen_entry, page):
    prefix = plan_entry["saved_pages"]
    if page <= len(prefix):
        return prefix[page - 1]
    tail = (reopen_entry or {}).get("retained_tail", [])
    index = page - len(prefix) - 1
    if index < len(tail):
        retained = tail[index]
        if retained["page"] != page or not re.fullmatch(r"[a-f0-9]{64}", retained["sha256"]):
            raise ValueError(EVIDENCE)
        return retained
    return None


def reopened_page_attempts(ledger, plan, identity, attempt_scope):
    entry = reopen_evidence(ledger, plan)
    if entry is None:
        return set()
    source = plan["source_attempt_id"]
    return {row[0] for row in ledger.db.execute(
        "SELECT a.id FROM json_each(?, '$.isolated_attempts') old "
        "JOIN jilin_day_recollection_attempts r ON r.attempt_id=old.value "
        "JOIN attempts a ON a.id=r.attempt_id JOIN attempt_identities i ON i.attempt_id=a.id "
        "WHERE r.source_attempt_id=? AND a.id BETWEEN ? AND ? AND r.page=? AND r.identity_key=? "
        "AND (a.kind,a.dataset,a.period,a.scope,i.identity_key,i.identity_json)=('collect',?,?,?,?,?)",
        (canonical(entry).decode(), source, source + 1, entry["isolated_attempt"], identity.page, identity.key,
         plan["dataset"], plan["period"], attempt_scope, identity.key, canonical(identity.document()).decode()))}


def retry_receipt(db, plan, row, attempt_scope):
    source, page, attempt = row["source_attempt_id"], row["page"], row["attempt_id"]
    lookup = db.cursor()
    lookup.row_factory = Row
    receipt = lookup.execute("SELECT * FROM jilin_unknown_attempt_reviews WHERE attempt_id=?", (attempt,)).fetchone()
    if receipt is None:
        return None
    entry = json.loads(receipt["entry_json"])
    if entry.get("decision") != RECOLLECT_PAGE_TIMEOUT:
        return None
    target = entry.get("incomplete_target") or {}
    expected = {"attempt": attempt, "dataset": plan["dataset"], "period": plan["period"], "scope": plan["scope"],
                "attempt_scope": attempt_scope, "identity_key": row["identity_key"], "next_page": page,
                "recollection_source_attempt_id": source, "previous_sha256": row["previous_sha256"],
                "plan_sha256": hashlib.sha256(plan["entry_json"].encode()).hexdigest(),
                "automatic_timeout": True, "no_original": True}
    wire = db.execute("SELECT attempt_id,method,path,charged,outcome,http_status,reason,started_at,ended_at "
                      "FROM production_requests WHERE run=? AND sequence=?", (receipt["run"], receipt["sequence"])).fetchone()
    if (receipt["approval"] != PAGE_VIEW_APPROVAL or source != plan["source_attempt_id"]
            or db.execute("SELECT 1 FROM released_attempts WHERE attempt_id=?", (attempt,)).fetchone()
            or any(entry.get(key) != value for key, value in expected.items())
            or (row["outcome"], row["http_status"], row["received_sha256"], row["comparison"]) != ("unknown", None, None, None)
            or wire is None or tuple(wire) != (attempt, "POST", LIST_QUERY, 1, "unknown", None, UNKNOWN_REQUEST,
                                               target.get("started_at"), target.get("ended_at"))
            or (target.get("run"), target.get("sequence"), target.get("attempt"), target.get("identity_key"),
                target.get("stage"), target.get("headers_received"), target.get("finish_confirmed"),
                target.get("response_complete")) != (receipt["run"], receipt["sequence"], attempt, row["identity_key"],
                                                       "response", False, False, False)):
        raise ValueError(EVIDENCE)
    return entry


def page_attempt(ledger, source, page, *, raw=False):
    from .production_jilin_service_unavailable import RELEASED

    rows = ledger.db.execute(
        "SELECT r.*,a.outcome,a.http_status,a.finished_at,i.identity_json FROM jilin_day_recollection_attempts r "
        "JOIN attempts a ON a.id=r.attempt_id JOIN attempt_identities i ON a.id=i.attempt_id "
        "WHERE r.source_attempt_id=? AND r.page=? AND a.outcome!='not_sent' AND r.attempt_id>? "
        f"AND a.id NOT IN ({RELEASED}) ORDER BY r.attempt_id",
        (source, page, _attempt_floor(ledger, source), PAGE_VIEW_APPROVAL)).fetchall()
    if any(row["outcome"] == "unknown" for row in rows):
        from . import production_jilin_list_retry as list_retry

        if len(rows) == 2 and list_retry.predecessor(ledger.db, rows[1]["attempt_id"]) == rows[0]["attempt_id"]:
            rows = rows[1:]
    if not raw and any(row["outcome"] == "unknown" for row in rows) and ledger._table_exists("jilin_unknown_attempt_reviews"):
        plan = ledger.db.execute("SELECT * FROM jilin_day_recollections WHERE source_attempt_id=?", (source,)).fetchone()
        scope = collection_page_scope(plan["scope"], page)
        reviewed = [row for row in rows if row["outcome"] == "unknown" and retry_receipt(ledger.db, plan, row, scope)]
        if len(reviewed) > 1 or reviewed and any(row["attempt_id"] < reviewed[0]["attempt_id"] for row in rows
                                                  if row["attempt_id"] != reviewed[0]["attempt_id"]):
            raise ValueError(EVIDENCE)
        rows = [row for row in rows if row not in reviewed]
    if len(rows) > 1:
        raise ValueError(EVIDENCE)
    return rows[0] if rows else None


def _reviewed_retry(ledger, plan, page, attempt_scope):
    if not ledger._table_exists("jilin_unknown_attempt_reviews"):
        return None
    rows = ledger.db.execute(
        "SELECT r.*,a.outcome,a.http_status,a.finished_at,i.identity_json FROM jilin_day_recollection_attempts r "
        "JOIN attempts a ON a.id=r.attempt_id JOIN attempt_identities i ON i.attempt_id=a.id "
        "JOIN jilin_unknown_attempt_reviews u ON u.attempt_id=a.id WHERE r.source_attempt_id=? AND r.page=? AND a.id>?",
        (plan["source_attempt_id"], page, _attempt_floor(ledger, plan["source_attempt_id"]))).fetchall()
    reviews = [(row, entry) for row in rows if (entry := retry_receipt(ledger.db, plan, row, attempt_scope)) is not None]
    if not reviews:
        return None
    if len(reviews) != 1:
        raise ValueError(EVIDENCE)
    row, entry = reviews[0]
    if ledger.db.execute("SELECT 1 FROM jilin_day_recollection_attempts r JOIN production_requests p ON p.attempt_id=r.attempt_id "
                         "WHERE r.source_attempt_id=? AND r.page=? AND r.attempt_id>? AND p.method='POST' AND p.path=? "
                         "AND (p.charged=1 OR p.outcome='unavailable') LIMIT 1",
                         (plan["source_attempt_id"], page, row["attempt_id"], LIST_QUERY)).fetchone():
        raise ValueError(REFUSED)
    return row, entry


def _compared(ledger, source):
    return ledger.db.execute(
        "SELECT * FROM jilin_day_recollection_attempts WHERE source_attempt_id=? AND comparison IS NOT NULL "
        "AND attempt_id>? ORDER BY page", (source, _attempt_floor(ledger, source))).fetchall()


def _prove_member_target(ledger, entry, identity_key):
    source = entry["attempt"]
    target = entry["quarantined_member_page"]
    if (MEMBER_RECOLLECTIONS.get(source) != entry["dataset"] or entry["scope"] != ""
            or entry["reason"] != MEMBER_PAGE_MISMATCH or entry["target_not_sent"] is not False
            or entry["next_page"] != 2 or entry["page_size"] != 20 or entry["attempt_scope"] != "p0002"
            or entry["identity_key"] != identity_key or target["records"] != 20
            or not re.fullmatch(r"[a-f0-9]{64}", target["sha256"])):
        raise ValueError(REFUSED)
    _prove_quarantined_target(ledger, entry, target, identity_key, MEMBER_PAGE_MISMATCH)


def _prove_publication_resize(ledger, entry):
    target = entry["quarantined_publication_page"]
    size = PUBLICATION_NATIVE_SIZE if entry.get("native_size_review_attempt") == PUBLICATION_NATIVE_REVIEW else PUBLICATION_RESIZE_SIZE
    if ((entry["attempt"], entry["dataset"], entry["scope"], entry["reason"], entry["target_not_sent"])
            != (PUBLICATION_RESIZE_ATTEMPT, PUBLICATION_RESIZE_DATASET, "", "isolated:" + PUBLICATION_MISMATCH, False)
            or entry["native_page_size"] != size or entry["page_size"] != size
            or entry["next_page"] != 2 or entry["attempt_scope"] != "p0002"
            or entry["reported_total"] != 34 or target["path"] != "/px-settlement-infpubquery/ipDisclosureApply/getData"
            or not re.fullmatch(r"[a-f0-9]{64}", target["sha256"])):
        raise ValueError(REFUSED)
    _prove_quarantined_target(ledger, entry, target, entry["identity_key"], PUBLICATION_MISMATCH)


def _prove_quarantined_target(ledger, entry, target, identity_key, reason, *, allow_unsent=False):
    source = entry["attempt"]
    rows = ledger.db.execute(
        "SELECT a.id,a.outcome,a.http_status,a.reason,a.finished_at,i.identity_key FROM attempts a "
        "LEFT JOIN attempt_identities i ON i.attempt_id=a.id WHERE a.kind IN ('collect','sample') "
        "AND a.outcome!='not_sent' AND ((a.dataset,a.period,a.scope)=(?,?,?) OR i.identity_key=?)",
        (entry["dataset"], entry["period"], entry["attempt_scope"], identity_key),
    ).fetchall()
    request = ledger.db.execute(
        "SELECT path,method,run,sequence,charged,outcome,http_status,reason,ended_at FROM production_requests "
        "WHERE attempt_id=?", (source,),
    ).fetchall()
    if allow_unsent:
        request = [row for row in request if tuple(row)[4:8] != (0, "not_sent", None, "sampling_request_outside_scope")
                   or tuple(row)[:3] != (target["path"], "POST", target["run"])
                   or row["ended_at"] is None or row["sequence"] <= target["sequence"]]
    if (len(rows) != 1 or tuple(rows[0])[:4] != (source, "failed", 200, reason)
            or rows[0]["finished_at"] is None or rows[0]["identity_key"] != identity_key
            or len(request) != 1 or tuple(request[0]) != (target["path"], "POST", target["run"], target["sequence"],
                                                        1, "finished", 200, None, target["ended_at"])
            or target["ended_at"] is None or target["ended_at"] > rows[0]["finished_at"]
            or ledger.legacy_states(identity_key) or ledger.db.execute(
                "SELECT 1 FROM released_attempts WHERE attempt_id=?", (source,)).fetchone()):
        raise ValueError(REFUSED)


def _prove_zero_total_target(ledger, entry, identity_key):
    target = entry["quarantined_zero_total"]
    if (entry["reason"] != ZERO_TOTAL_ISOLATED or entry["target_not_sent"] is not False
            or entry["scope"] or entry["next_page"] < 2 or entry["identity_key"] != identity_key
            or target["total"] != 0 or target["records"] != 0
            or entry["reported_total"] <= entry["page_size"] * (entry["next_page"] - 1)
            or not re.fullmatch(r"[a-f0-9]{64}", target["sha256"])):
        raise ValueError(REFUSED)
    _prove_quarantined_target(ledger, entry, target, identity_key, ZERO_TOTAL_FAILURE, allow_unsent=True)


def _prove_incomplete_target(ledger, entry, source, attempt_scope, identity_key, *, reopened=()):
    """Authorize only charged targets preserved by an explicit isolation review."""
    target = entry.get("incomplete_target")
    if (not isinstance(target, dict) or entry.get("target_not_sent") is not False
            or entry.get("reason") != INCOMPLETE_ISOLATED or
            (entry.get("attempt"), entry.get("attempt_scope"), entry.get("identity_key")) !=
            (source, attempt_scope, identity_key) or target.get("attempt") != source
            or target.get("identity_key") != identity_key or not ledger._table_exists("jilin_unknown_attempt_reviews")):
        raise ValueError(REFUSED)
    review = ledger.db.execute("SELECT * FROM jilin_unknown_attempt_reviews WHERE attempt_id=?", (source,)).fetchone()
    if (review is None or not review["approval"].strip()
            or (review["run"], review["sequence"]) != (target.get("run"), target.get("sequence"))):
        raise ValueError(REFUSED)
    recorded = json.loads(review["entry_json"])
    first_page = entry["next_page"] == 1
    expected_decision = FIRST_PAGE_DECISION if first_page else "isolate-incomplete-day"
    if (recorded.get("decision") != expected_decision or recorded.get("no_original") is not True
            or recorded.get("incomplete_target") != target
            or any(recorded.get(key) != entry[key] for key in ("dataset", "period", "scope", "next_page", "saved_pages"))):
        raise ValueError(REFUSED)
    rows = ledger.db.execute(
        "SELECT a.id,a.scope,a.kind,a.outcome,a.http_status,a.reason,i.identity_key FROM attempts a "
        "LEFT JOIN attempt_identities i ON a.id=i.attempt_id "
        "WHERE a.kind IN ('collect','sample') AND a.outcome!='not_sent' "
        "AND ((a.dataset,a.period,a.scope)=(?,?,?) OR i.identity_key=?)",
        (entry["dataset"], entry["period"], attempt_scope, identity_key),
    ).fetchall()
    request = ledger.db.execute(
        "SELECT attempt_id,method,path,charged,outcome,http_status,reason,ended_at FROM production_requests "
        "WHERE run=? AND sequence=?", (review["run"], review["sequence"]),
    ).fetchone()
    original = entry.get("linked_retry_original")
    if original != recorded.get("linked_retry_original"):
        raise ValueError(REFUSED)
    expected_attempts = {source}
    if original is not None:
        from . import production_jilin_list_retry as list_retry

        original_id = list_retry.predecessor(ledger.db, source)
        checkpoint = list_retry.authorized_target(ledger.db, original_id) if original_id is not None else None
        if (first_page or checkpoint is None or (original.get("attempt"), original.get("identity_key"),
                original.get("run"), original.get("sequence"), original.get("failure"), original.get("ended_at")) != (
                original_id, identity_key, checkpoint["run"], checkpoint["sequence"], checkpoint["failure"],
                checkpoint["ended_at"]) or target.get("run") != checkpoint["run"]
                or target.get("sequence", 0) <= checkpoint["sequence"]
                or (target.get("method"), target.get("path"), target.get("http_status")) != ("POST", LIST_QUERY, None)
                or target.get("failure") not in ("deadline", "failed")):
            raise ValueError(REFUSED)
        expected_attempts.add(original_id)
    http_status = target.get("http_status")
    before_headers = (http_status is None and target.get("stage") == "response"
                      and target.get("headers_received") is False and target.get("finish_confirmed") is False
                      and target.get("response_complete") is False)
    after_headers = (http_status == 200 and target.get("headers_received") is True
                     and target.get("response_complete") is False
                     and (target.get("stage"), target.get("finish_confirmed")) in (("finish", False), ("body", True)))
    request_reason = recorded.get("block_reason", UNKNOWN_REQUEST)
    if request_reason != UNKNOWN_REQUEST and (
            request_reason != GUARD_UNKNOWN or review["approval"] != PAGE_VIEW_APPROVAL
            or first_page or original is not None or not after_headers
            or (target.get("method"), target.get("path"), target.get("reason"), target.get("failure")) != (
                "POST", LIST_QUERY, GUARD_UNKNOWN, "deadline")
            or (target.get("guard_failure") or {}).get("method") != "Fetch.continueRequest"
            or (recorded.get("timeout_counts") or {}).get("guard_last_hour") != 1):
        raise ValueError(REFUSED)
    if ({tuple(row) for row in rows if row["id"] not in reopened} != {(attempt, attempt_scope, "collect", "unknown", None,
            request_reason, identity_key) for attempt in expected_attempts} or request is None
            or (http_status != 200 and not before_headers)
            or (first_page and (not (before_headers or recorded.get("automatic_timeout") is True and after_headers)
                               or attempt_scope != "p0001" or entry["scope"] or entry["saved_pages"]
                               or (target.get("method"), target.get("path")) != ("POST", LIST_QUERY)))
            or tuple(request) != (source, target.get("method"), target.get("path"), 1, "unknown", http_status,
                                 request_reason, target.get("ended_at"))
            or request["ended_at"] is None or ledger.legacy_states(identity_key)
            or ledger.db.execute("SELECT 1 FROM released_attempts WHERE attempt_id=?", (source,)).fetchone()):
        raise ValueError(REFUSED)


def menu_retry_unsent(ledger, instance, attempt, plan):
    dataset, period, source = plan["dataset"], plan["period"], plan["source_attempt_id"]
    if (dataset not in MENU_RETRY_DATASETS or (attempt["dataset"], attempt["period"], attempt["scope"])
            != (dataset, period, collection_page_scope(plan["scope"], 1))):
        return False
    reservation = ledger.db.execute(
        "SELECT source_attempt_id,page,identity_key,received_sha256,records,reported_total,comparison "
        "FROM jilin_day_recollection_attempts WHERE attempt_id=?", (attempt["id"],),
    ).fetchone()
    if reservation is None or tuple(reservation) != (source, 1, attempt["identity_key"], None, None, None, None):
        return False
    if any((instance / name / dataset / period / f"attempt_{attempt['id']}").exists()
           for name in ("responses", "quarantine", "original")):
        return False
    from .production_jilin_review import _jsonl

    return not any(record.get("recollection_attempt_id") == attempt["id"] or record.get("attempt_id") == attempt["id"]
                   or (record.get("dataset"), record.get("period"), record.get("scope"))
                   == (dataset, period, f"attempt_{attempt['id']}")
                   for name in ("original", "responses", "quarantine")
                   for _, record in _jsonl(instance / name / "manifest.jsonl", missing_ok=True))


def authorize_attempt(ledger, kind, dataset, period, attempt_scope, identity, source):
    """Reserve the same identity once. Ordinary consumed-identity guards stay in force elsewhere."""
    from .production_jilin_service_unavailable import RELEASED

    resize = source == PUBLICATION_RESIZE_ATTEMPT and dataset == PUBLICATION_RESIZE_DATASET
    security = source == SECURITY_RESIZE_SOURCE and (dataset, period, "") == SECURITY_RESIZE_TASK
    period_kind = "snapshot" if resize or security or MEMBER_RECOLLECTIONS.get(source) == dataset else "day"
    if (kind != "collect" or identity is None or identity.province != "jilin" or identity.dataset != dataset
            or identity.operation != "query" or identity.file_key or type(identity.page) is not int or identity.page < 1
            or not period_matches(period, period_kind, identity.document()["period"])):
        raise ValueError(REFUSED)
    scope = scope_key({key: value for key, value in identity.dimensions.items() if key != "_page_size"})
    plan = plan_for(ledger, dataset, period, scope)
    task = ledger.task(dataset, period, scope)
    if (plan is None or type(source) is not int or plan["source_attempt_id"] != source
            or attempt_scope != collection_page_scope(scope, identity.page) or task is None
            or (task["status"], task["reason"], task["artifact_sha256"]) != ("pending", PURPOSE, None)):
        raise ValueError(REFUSED)
    entry = json.loads(plan["entry_json"])
    if (ledger.handoff() or {}).get("account_alias") != identity.account_alias:
        raise ValueError(REFUSED)
    page = identity.page
    previous = _compared(ledger, source)
    size = entry["page_size"]
    if member_one_page_plan(ledger, source) is not None:
        if (page != 1 or identity.dimensions.get("_page_size") != size or previous
                or entry["saved_pages"][0]["identity_key"] != identity.key
                or not ledger.consumed_identity(identity.key) or page_attempt(ledger, source, page) is not None):
            raise ValueError(REFUSED)
        return None
    if resize:
        use_original = size == PUBLICATION_NATIVE_SIZE
        if (page != 1 or identity.dimensions.get("_page_size") != size
                or identity.key != entry.get("resize_identity_key") or previous
                or ledger.consumed_identity(identity.key) != use_original or page_attempt(ledger, source, page) is not None):
            raise ValueError(REFUSED)
        _prove_publication_resize(ledger, entry)
        if use_original:
            original = entry["saved_pages"][0]
            rows = ledger.db.execute(
                "SELECT a.id,a.outcome,a.http_status,i.identity_json FROM attempts a "
                "JOIN attempt_identities i ON i.attempt_id=a.id WHERE i.identity_key=? "
                "AND a.kind IN ('collect','sample') AND a.outcome!='not_sent'",
                (identity.key,),
            ).fetchall()
            if (original["identity_key"] != identity.key or ledger.legacy_states(identity.key)
                    or [tuple(row) for row in rows] != [(28126, "success", 200, canonical(identity.document()).decode())]):
                raise ValueError(REFUSED)
            return original["sha256"]
        return None
    if (identity.dimensions.get("_page_size") != size or page != len(previous) + 1
            or any(row["page"] != number for number, row in enumerate(previous, 1))
            or (previous and any(row["records"] != size or row["reported_total"] != previous[0]["reported_total"]
                                 for row in previous))
            or (previous and previous[0]["reported_total"] <= size * (page - 1))
            or page_attempt(ledger, source, page) is not None):
        raise ValueError(REFUSED)

    if security:
        keys = entry.get("resize_identity_keys", [])
        if (scope or entry.get("snapshot_resize") is not True or size != SECURITY_RESIZE_SIZE or len(keys) != 4
                or page > len(keys) or keys[page - 1] != identity.key or ledger.consumed_identity(identity.key)):
            raise ValueError(REFUSED)
        return None

    prefix = entry["saved_pages"]
    original = baseline_page(entry, reopen_evidence(ledger, plan), page)
    reopened = reopened_page_attempts(ledger, plan, identity, attempt_scope)
    unavailable = {row[0] for row in ledger.db.execute(
        f"SELECT attempt_id FROM jilin_day_recollection_attempts WHERE source_attempt_id=? AND page=? "
        f"AND identity_key=? AND attempt_id IN ({RELEASED})", (source, page, identity.key, PAGE_VIEW_APPROVAL),
    )}
    retry = _reviewed_retry(ledger, plan, page, attempt_scope)
    ignored = 0
    if retry is not None:
        failed, review = retry
        if (failed["identity_key"] != identity.key or failed["identity_json"] != canonical(identity.document()).decode()
                or ledger.legacy_states(identity.key) not in ([], ["saved"])):
            raise ValueError(REFUSED)
        ignored = failed["attempt_id"]
    if page > len(prefix):
        special = page == entry["next_page"] and any(entry.get(key) is not None for key in (
            "quarantined_member_page", "incomplete_target", "quarantined_zero_total"))
        if special and entry.get("incomplete_target") is not None:
            previous_sha = original["sha256"] if original else None
            if (original is not None and (original["identity_key"] != identity.key or not reopened)
                    or retry is not None and review["previous_sha256"] != previous_sha):
                raise ValueError(REFUSED)
            _prove_incomplete_target(ledger, entry, source, attempt_scope, identity.key,
                                     reopened=reopened | unavailable | {ignored})
            return previous_sha
        if original is not None or retry is not None or not special:
            conflicts = ledger.db.execute(
                "SELECT a.id FROM attempts a LEFT JOIN attempt_identities i ON i.attempt_id=a.id "
                "WHERE a.id!=? AND a.kind IN ('collect','sample') AND a.outcome!='not_sent' "
                "AND (? OR a.id NOT IN (SELECT attempt_id FROM released_attempts)) "
                "AND (i.identity_key=? OR (a.dataset,a.period,a.scope)=(?,?,?))",
                (ignored, bool(original or retry), identity.key, dataset, period, attempt_scope))
            previous_sha = original["sha256"] if original else None
            if (special or ledger.legacy_states(identity.key) or any(row[0] not in reopened | unavailable for row in conflicts)
                    or original is not None and (original["identity_key"] != identity.key or not reopened)
                    or retry is not None and review["previous_sha256"] != previous_sha):
                raise ValueError(REFUSED)
            return previous_sha
        if entry.get("quarantined_member_page") is not None:
            _prove_member_target(ledger, entry, identity.key)
        else:
            _prove_zero_total_target(ledger, entry, identity.key)
        return None

    if original["identity_key"] != identity.key or not ledger.consumed_identity(identity.key):
        raise ValueError(REFUSED)
    # A different request at this page or a newer attempt needs its own review.
    formal = [row for row in ledger.db.execute(
        "SELECT a.id,a.kind,a.outcome,a.http_status,a.finished_at,i.identity_json FROM attempts a "
        "LEFT JOIN attempt_identities i ON a.id=i.attempt_id WHERE a.kind IN ('collect','sample') "
        "AND a.outcome!='not_sent' AND a.id!=? AND a.id NOT IN (SELECT attempt_id FROM released_attempts) "
        "AND ((a.dataset,a.period,a.scope)=(?,?,?) OR i.identity_key=?) ORDER BY a.id",
        (ignored, dataset, period, attempt_scope, identity.key)) if row["id"] not in reopened]
    if len(formal) == 2 and formal[1]["outcome"] == "success":
        from . import production_jilin_list_retry as list_retry

        original_attempt, successful_retry = (row["id"] for row in formal)
        if (list_retry.predecessor(ledger.db, successful_retry) == original_attempt
                and list_retry.recorded(ledger.db, original_attempt) is not None):
            formal = formal[1:]
    states = ledger.legacy_states(identity.key)
    if (len(formal) > 1 or any(row["id"] >= source or row["kind"] != "collect" or row["outcome"] != "success"
                              or row["http_status"] != 200 or row["finished_at"] is None
                              or row["identity_json"] != canonical(identity.document()).decode() for row in formal)
            or states not in ([], ["saved"])
            or retry is not None and (review["previous_sha256"] != original["sha256"]
                                      or review["previous_attempt"] != (formal[0]["id"] if formal else None))):
        raise ValueError(REFUSED)
    return original["sha256"]


def reserve(ledger, source, identity, previous_sha256, attempt):
    ledger.db.execute(
        "INSERT INTO jilin_day_recollection_attempts(attempt_id,source_attempt_id,page,identity_key,previous_sha256) "
        "VALUES(?,?,?,?,?)", (attempt, source, identity.page, identity.key, previous_sha256))


def isolate(ledger, source, identity, period, scope, attempt):
    """End only this day after the caller proved the current target never sent."""
    plan = plan_for(ledger, identity.dataset, period, scope)
    task = ledger.task(identity.dataset, period, scope)
    reservation = ledger.db.execute(
        "SELECT source_attempt_id,page,identity_key,previous_sha256 FROM jilin_day_recollection_attempts "
        "WHERE attempt_id=? AND comparison IS NULL AND received_sha256 IS NULL",
        (attempt,),
    ).fetchone()
    if (not ledger.db.in_transaction or plan is None or plan["source_attempt_id"] != source or task is None
            or task["reason"] != PURPOSE or reservation is None):
        return False
    previous = authorize_attempt(ledger, "collect", identity.dataset, period, collection_page_scope(scope, identity.page),
                                 identity, source)
    if tuple(reservation) != (source, identity.page, identity.key, previous):
        return False
    return ledger.db.execute("UPDATE jilin_day_recollections SET status='isolated',finished_at=? WHERE source_attempt_id=?",
                             (ledger.clock(), source)).rowcount == 1


def original_path(engine, dataset, period, scope, digest):
    root = engine.archive.root.resolve()
    relative = engine.archive.directory(dataset, period, scope).relative_to(engine.archive.root)
    path = root / relative / (digest + ".json")
    if path.resolve() != path or not path.is_relative_to(root):
        raise Fault(EVIDENCE, "unknown")
    return path


def reference_same_response(engine, dataset, period, scope, attempt, response, source):
    row = engine.ledger.db.execute(
        "SELECT previous_sha256 FROM jilin_day_recollection_attempts WHERE attempt_id=? AND source_attempt_id=?",
        (attempt, source)).fetchone()
    if row is None:
        raise Fault(EVIDENCE, "unknown")
    previous = row["previous_sha256"]
    if previous is None or hashlib.sha256(response.body).hexdigest() != previous:
        return False
    engine._verify_retained_page(original_path(engine, dataset, period, scope, previous), previous)
    # The exact original is the response spool for this attempt. Its reference
    # is durable before the reply can become a completed attempt.
    engine.ledger._write("UPDATE jilin_day_recollection_attempts SET received_sha256=? WHERE attempt_id=?",
                         (previous, attempt))
    return True


def compare_page(engine, spec, period, scope, values, result, cursor, count):
    ledger = engine.ledger
    source, page = cursor["jilin_day_recollect"], cursor["page"]
    row = page_attempt(ledger, source, page)
    identity = engine.task_identity(spec, period, scope, page=page)
    outcome = "success" if count else "empty"
    if row is None or (row["identity_key"], row["http_status"], row["outcome"]) != (identity.key, 200, outcome):
        raise Fault(EVIDENCE, "unknown")
    previous = row["previous_sha256"]
    received = hashlib.sha256(result.response.body).hexdigest()
    if previous is not None:
        path = original_path(engine, spec.id, period, collection_page_scope(scope, page), previous)
        engine._verify_retained_page(path, previous)
    if row["received_sha256"] is not None and row["received_sha256"] != received:
        raise Fault(EVIDENCE, "unknown")
    comparison = ("same" if received == previous else "changed") if previous else ("new" if count else "empty")
    total = cursor["reported_total"]
    receipt = (received, count, total, comparison)
    if member_one_page_plan(ledger, source) is not None:
        proof = (result.response.operation or {}).get("jilin_snapshot_page") or {}
        if page != 1 or proof.get("member_one_page") is not True or total != count:
            raise Fault(EVIDENCE, "unknown")
    if row["comparison"] is not None and receipt != (row["received_sha256"], row["records"], row["reported_total"], row["comparison"]):
        raise Fault(EVIDENCE, "unknown")
    if comparison == "same":
        record = {"sha256": previous}
    elif comparison != "empty":
        record = store_collection_result(engine.archive, spec, period, scope, values, result, page=page, count=count,
                                         acquisition=PURPOSE, recollection_source_attempt_id=source,
                                         recollection_attempt_id=row["attempt_id"], previous_sha256=previous,
                                         comparison=comparison)
    else:
        record = None
    if row["comparison"] is None:
        ledger._write("UPDATE jilin_day_recollection_attempts SET received_sha256=?,records=?,reported_total=?,comparison=? "
                      "WHERE attempt_id=?",
                      (*receipt, row["attempt_id"]))
    return record


def finish(ledger, spec, period, scope, result, cursor, empty_reason=None):
    source = cursor["jilin_day_recollect"]
    with ledger.db:
        ledger.db.execute("BEGIN IMMEDIATE")
        task = ledger.task(spec.id, period, scope)
        plan = plan_for(ledger, spec.id, period, scope)
        rows = _compared(ledger, source)
        if (plan is None or plan["source_attempt_id"] != source or task is None
                or (task["status"], task["reason"]) != ("pending", PURPOSE)
                or [row["page"] for row in rows] != list(range(1, cursor["page"] + 1))
                or any(row["reported_total"] != cursor["records"] for row in rows)
                or sum(row["records"] for row in rows) != cursor["records"]):
            raise Fault(EVIDENCE, "unknown")
        settle_collection_task(ledger, spec, period, scope, result, cursor=cursor, empty_reason=empty_reason)
        ledger.db.execute("UPDATE jilin_day_recollections SET status='completed',finished_at=? WHERE source_attempt_id=?",
                          (ledger.clock(), source))
    return [entry["page"] for entry in json.loads(plan["entry_json"])["saved_pages"] if entry["page"] > cursor["page"]]


def settle_security_resize(engine, spec, period, scope, result, cursor, duplicates):
    ledger = engine.ledger
    source = cursor["jilin_day_recollect"]
    plan = plan_for(ledger, spec.id, period, scope)
    if (source != SECURITY_RESIZE_SOURCE or (spec.id, period, scope) != SECURITY_RESIZE_TASK
            or plan is None or plan["source_attempt_id"] != source):
        raise Fault(EVIDENCE, "unknown")
    entry = json.loads(plan["entry_json"])
    current = _compared(ledger, source)
    if (not current or len(current) > 4 or [row["page"] for row in current] != list(range(1, cursor["page"] + 1))
            or any(row["reported_total"] != cursor["records"] for row in current)
            or sum(row["records"] for row in current) != cursor["records"]):
        raise Fault(EVIDENCE, "unknown")

    def keys(pages):
        distinct = set()
        for page, digest, count in pages:
            if not count:
                continue
            path = original_path(engine, spec.id, period, collection_page_scope(scope, page), digest)
            raw = engine._verify_retained_page(path, digest)
            records = json.loads(raw)["data"]["records"]
            if len(records) != count:
                raise Fault(EVIDENCE, "unknown")
            distinct.update(hashlib.sha256(canonical(record)).digest() for record in records)
        return distinct

    old = entry["saved_pages"]
    previous_keys = keys((row["page"], row["sha256"], row["records"]) for row in old)
    current_keys = keys((row["page"], row["received_sha256"], row["records"]) for row in current)
    removed, added = len(previous_keys - current_keys), len(current_keys - previous_keys)
    evidence = {"previous_distinct": len(previous_keys), "current_distinct": len(current_keys), "removed": removed,
                "added": added, "records": cursor["records"], "pages": len(current),
                "attempts": [row["attempt_id"] for row in current], **(duplicates or {"across": 0, "within": 0})}
    verdict = "review" if removed else "new" if added else "previous"
    with ledger.db:
        ledger.db.execute("BEGIN IMMEDIATE")
        task = ledger.task(spec.id, period, scope)
        if task is None or (task["status"], task["reason"]) != ("pending", PURPOSE):
            raise Fault(EVIDENCE, "unknown")
        if verdict == "new":
            settle_collection_task(ledger, spec, period, scope, result, cursor=cursor)
        else:
            ledger.settle_task(spec.id, period, "saved", scope=scope, sha256=old[-1]["sha256"],
                               reason="pages=75,records=749")
        ledger.db.execute("UPDATE jilin_day_recollections SET status=?,finished_at=?,entry_json=? WHERE source_attempt_id=?",
                          ("isolated" if removed else "completed", ledger.clock(),
                           canonical({**entry, "resize_comparison": {"verdict": verdict, **evidence}}).decode(), source))
    engine.state.event("jilin_snapshot_resize_compared", dataset=spec.id, period=period, scope=scope,
                       source_attempt=source, verdict=verdict, **evidence)
