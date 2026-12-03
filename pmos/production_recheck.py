"""One formal query for a retained sampling page without period proof."""
import json
import sqlite3
from string import Formatter

from .contracts import TaskIdentity, canonical, period_matches
from .production_handoff import SOURCE
from .province_registry import PRODUCTION_PROVINCES
from .spec import scope_key

PURPOSE = "sampling_empty_period_recheck"
MATCHER_REQUIRED = "period_matcher_required"
SPENT = "sampling_empty_period_recheck_spent"
EMPTY = "empty_after_period_recheck"

PERIOD_PROOFS = """
CREATE TABLE IF NOT EXISTS production_sample_period_proofs(
    identity_key TEXT PRIMARY KEY REFERENCES production_sample_pages(identity_key),
    source_attempt_id INTEGER NOT NULL, sha256 TEXT NOT NULL);
"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS production_empty_period_rechecks(
    identity_key TEXT PRIMARY KEY,
    source_attempt_id INTEGER NOT NULL CHECK(source_attempt_id>0),
    source_snapshot_sha256 TEXT NOT NULL,
    attempt_id INTEGER NOT NULL UNIQUE REFERENCES attempts(id),
    reason TEXT NOT NULL CHECK(reason='sampling_empty_period_recheck'));
CREATE INDEX IF NOT EXISTS production_tasks_waiting_recheck ON tasks(dataset) WHERE status='pending' AND reason='period_matcher_required';
"""


def has_sampling_period_proof(db, identity_key, source_attempt_id, sha256):
    """Check exact identity, attempt and original; historical ledgers have no proof table."""
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='production_sample_period_proofs'").fetchone()
                and db.execute("SELECT 1 FROM production_sample_period_proofs WHERE identity_key=? "
                               "AND source_attempt_id=? AND sha256=?", (identity_key, source_attempt_id, sha256)).fetchone())


def needs_period_recheck(kind, operation, state):
    return kind in ("day", "month") and operation == "query" and state == "empty"


def has_period_matcher(spec, scope=None):
    if spec is None or spec.period["kind"] not in ("day", "month"):
        return False
    request = spec.request_for_scope(scope)
    if request.get("method", "POST") != "POST":
        return False
    matcher = request.get("match_request_body")
    if not isinstance(matcher, dict) or not matcher or not all(isinstance(path, str) and all(path.split(".")) for path in matcher):
        return False
    fields = {"period", "date", "date_compact", "start", "end", "start_compact", "end_compact"}
    if spec.period["kind"] == "month":
        fields.update(("month", "month_compact"))

    def bound(value):
        if isinstance(value, dict):
            return any(bound(child) for child in value.values())
        if isinstance(value, list):
            return any(bound(child) for child in value)
        return isinstance(value, str) and any(field in fields and not format_spec and conversion is None
                                              for _, field, format_spec, conversion in Formatter().parse(value))

    return bound(matcher)


def period_matcher(registration, spec, period, scope):
    if registration.bind_empty_period and has_period_matcher(spec, scope):
        # Preserve the rendered period constraint separately from pager fields
        # a navigator adds to the outgoing matcher.
        return spec.build(period, scope)["match_request_body"]
    return None


def _source_attempt(value):
    prefix, _, number = value.partition(":")
    if prefix != "sample-attempt" or not number.isascii() or not number.isdigit() or len(number) > 19:
        return None
    attempt = int(number)
    return attempt if 0 < attempt < 2**63 and str(attempt) == number else None


def _scope(identity):
    return scope_key({key: value for key, value in identity.dimensions.items() if key != "_page_size"})


def source_page(ledger, identity):
    """Bind the retained page to the one consumed sample in its handoff snapshot."""
    rows = ledger.db.execute(
        "SELECT s.path,s.sha256,s.state,l.legacy_key,l.source_id,l.snapshot_sha256,l.identity_json,l.state AS source_state "
        "FROM production_sample_pages s JOIN legacy_records l ON l.identity_key=s.identity_key "
        "WHERE s.identity_key=? AND l.consumed=1", (identity.key,)).fetchall()
    receipt = ledger.handoff() or {}
    if (len(rows) != 1 or identity.province not in PRODUCTION_PROVINCES or receipt.get("province") != identity.province
            or receipt.get("account_alias") != identity.account_alias or identity.page is None):
        raise ValueError("sampling_empty_period_source_mismatch")
    row = rows[0]
    snapshots = {(item["source_id"], item["snapshot_sha256"]) for item in receipt["snapshots"]}
    attempt = _source_attempt(row["legacy_key"])
    if (row["source_id"] != SOURCE or (SOURCE, row["snapshot_sha256"]) not in snapshots or attempt is None
            or row["identity_json"] != canonical(identity.document()).decode()
            or not needs_period_recheck(identity.period["kind"], identity.operation, row["state"])
            or row["source_state"] != "empty"):
        raise ValueError("sampling_empty_period_source_mismatch")
    return row, attempt


def authorize_attempt(ledger, kind, dataset, period, scope, identity, source_attempt):
    """Called in Ledger.begin's transaction before making the only exception to the tombstone."""
    reason = "sampling_empty_period_recheck_not_authorized"
    if (kind != "collect" or identity is None or identity.dataset != dataset or identity.page is None
            or not period_matches(period, identity.period["kind"], identity.period)
            or ledger.consumed(dataset, period, scope) or identity.file_key):
        raise ValueError(reason)
    base = _scope(identity)
    expected_scope = f"{base}.p{identity.page:04d}" if base else f"p{identity.page:04d}"
    task = ledger.task(dataset, period, base)
    if scope != expected_scope or task is None or task["status"] != "pending" or task["reason"] != PURPOSE:
        raise ValueError(reason)
    row, original = source_page(ledger, identity)
    if (type(source_attempt) is not int or original != source_attempt
            or has_sampling_period_proof(ledger.db, identity.key, original, row["sha256"])
            or ledger.db.execute("SELECT 1 FROM production_empty_period_rechecks WHERE identity_key=?", (identity.key,)).fetchone()
            or ledger.db.execute("SELECT 1 FROM attempts a JOIN attempt_identities i ON i.attempt_id=a.id "
                                 "WHERE i.identity_key=? AND a.kind IN ('collect','sample') AND a.outcome!='not_sent'",
                                 (identity.key,)).fetchone()):
        raise ValueError(reason)
    return row["snapshot_sha256"]


def reserve(ledger, identity_key, source_attempt, snapshot, attempt):
    ledger.db.execute("INSERT INTO production_empty_period_rechecks VALUES(?,?,?,?,?)",
                      (identity_key, source_attempt, snapshot, attempt, PURPOSE))
    ledger.db.execute("UPDATE attempts SET reason=? WHERE id=?", (PURPOSE, attempt))


def recorded_attempt(db, identity_key):
    return db.execute("SELECT attempt_id FROM production_empty_period_rechecks WHERE identity_key=?", (identity_key,)).fetchone()


def formal_page_attempt(db, identity_key):
    return db.execute("SELECT a.id,a.outcome,a.reason FROM attempts a JOIN attempt_identities i ON i.attempt_id=a.id "
                      "WHERE i.identity_key=? AND a.kind='collect' AND a.outcome IN ('success','empty') "
                      "AND a.id NOT IN (SELECT attempt_id FROM released_attempts) ORDER BY a.id DESC LIMIT 1", (identity_key,)).fetchone()


def empty_sample_pages(db):
    return db.execute(
        "SELECT s.identity_key,s.sha256,l.identity_json,l.legacy_key,l.snapshot_sha256 FROM production_sample_pages s "
        "JOIN legacy_records l ON l.identity_key=s.identity_key "
        "WHERE s.state='empty' AND l.state='empty' AND l.consumed=1 AND l.source_id=? "
        "AND json_extract(l.identity_json,'$.operation')='query' "
        "AND json_extract(l.identity_json,'$.period.kind') IN ('day','month') ORDER BY l.identity_json,l.legacy_key", (SOURCE,))


def _coordinates(row):
    raw = json.loads(row["identity_json"])
    identity = TaskIdentity(**{key: value for key, value in raw.items() if key != "version"})
    return identity, identity.dataset, identity.period["label"], _scope(identity)


def reopen_old_coverage(ledger, specs, approved):
    for row in empty_sample_pages(ledger.db):
        identity, dataset, period, scope = _coordinates(row)
        spec = specs.get(dataset)
        task = ledger.task(dataset, period, scope)
        if (dataset not in approved or not spec or spec.status != "enabled" or not spec.request.get("pagination")
                or spec.documents is not None or spec.period["kind"] != identity.period["kind"]
                or identity.page != spec.request["pagination"].get("first_page", 1)
                or not task or (task["status"], task["reason"]) != ("empty", "verified_empty_listing")
                or has_sampling_period_proof(ledger.db, row["identity_key"], _source_attempt(row["legacy_key"]), row["sha256"])):
            continue
        if ledger.db.execute("SELECT 1 FROM attempts a JOIN attempt_identities i ON i.attempt_id=a.id "
                             "WHERE i.identity_key=? AND a.kind='collect' AND a.outcome!='not_sent'", (row["identity_key"],)).fetchone():
            continue
        source_page(ledger, identity)
        reason = PURPOSE if has_period_matcher(spec) else MATCHER_REQUIRED
        ledger._write("UPDATE tasks SET status='pending',reason=?,updated_at=? WHERE dataset=? AND period=? AND scope=?",
                      (reason, ledger.clock(), dataset, period, scope))


def report(db, specs, *, include_items):
    db.row_factory = sqlite3.Row
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    totals = dict(pending=0, held_missing_matcher=0, rechecked=0, empty=0, nonempty=0, unsettled_or_failed=0)
    items = []
    prior_attempts = ({row["identity_key"]: row for row in db.execute(
        "SELECT r.identity_key,a.id,a.outcome,a.reason FROM production_empty_period_rechecks r "
        "JOIN attempts a ON a.id=r.attempt_id")} if "production_empty_period_rechecks" in tables else {})
    for row in empty_sample_pages(db):
        identity, dataset, period, scope = _coordinates(row)
        spec = specs.get(dataset)
        if spec is not None and spec.documents is not None:
            continue
        source_attempt = _source_attempt(row["legacy_key"])
        if has_sampling_period_proof(db, row["identity_key"], source_attempt, row["sha256"]):
            continue
        attempt = prior_attempts.get(row["identity_key"])
        settled = None if attempt is not None else formal_page_attempt(db, row["identity_key"])
        if attempt is not None:
            status, reason = attempt["outcome"], attempt["reason"] or PURPOSE
            if status in ("empty", "success"):
                totals["rechecked"] += 1
                totals["empty" if status == "empty" else "nonempty"] += 1
                if status == "empty":
                    reason = EMPTY
            else:
                totals["unsettled_or_failed"] += 1
        elif settled is not None:
            # A previously completed formal query already covers this sample, without spending a recheck.
            status, reason = "covered_by_formal_query", settled["reason"]
        else:
            totals["pending"] += 1
            status, reason = "pending", PURPOSE
            if not has_period_matcher(spec):
                totals["held_missing_matcher"] += 1
                reason = MATCHER_REQUIRED
        if include_items:
            items.append({"dataset": dataset, "period": period, "scope": scope, "page": identity.page,
                          "identity_key": row["identity_key"], "source_attempt_id": source_attempt,
                          "source_snapshot_sha256": row["snapshot_sha256"],
                          "status": status, "reason": reason, "recheck_attempt_id": attempt["id"] if attempt else None,
                          **({"covering_attempt_id": settled["id"]} if settled is not None else {})})
    return {"sampling_empty_period_rechecks": totals,
            **({"sampling_empty_period_recheck_items": items} if include_items else {})}
