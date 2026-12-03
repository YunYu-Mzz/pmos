"""One in-place retry of an exact, browser-terminated production list POST."""

from sqlite3 import Row

from .contracts import canonical
from .production_jilin_unknown_evidence import LIST_QUERY, UNKNOWN_REQUEST


DELAY = 20
HISTORICAL_MINIMUM_DELAY = 5
REFUSED = "jilin_in_place_list_retry_not_authorized"
SCHEMA = """CREATE TABLE IF NOT EXISTS jilin_in_place_list_retries(
    original_attempt INTEGER PRIMARY KEY REFERENCES attempts(id),
    run TEXT NOT NULL, sequence INTEGER NOT NULL, failure TEXT NOT NULL CHECK(failure IN ('failed','deadline')),
    retry_attempt INTEGER UNIQUE REFERENCES attempts(id), UNIQUE(run,sequence))"""


def available(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='jilin_in_place_list_retries'").fetchone() is not None


def checkpoint(ledger, attempt, run, sequence, failure):
    with ledger.db:
        ledger.db.execute("BEGIN IMMEDIATE")
        if not ledger.db.execute(
                "SELECT 1 FROM production_requests r JOIN attempts a ON a.id=r.attempt_id "
                "WHERE (r.run,r.sequence,a.id,a.kind,a.outcome)=(?,?,?,'collect','pending') "
                "AND (r.method,r.path,r.charged,r.outcome,r.reason)=('POST',?,1,'unknown',?) AND r.http_status IS NULL "
                "AND r.ended_at>=r.started_at AND NOT EXISTS(SELECT 1 FROM production_requests WHERE outcome='pending')",
                (run, sequence, attempt, LIST_QUERY, UNKNOWN_REQUEST)).fetchone():
            raise ValueError(REFUSED)
        ledger.db.execute(SCHEMA)
        ledger.db.execute("INSERT INTO jilin_in_place_list_retries VALUES(?,?,?,?,NULL)", (attempt, run, sequence, failure))


def authorized_target(db, original):
    if not available(db):
        return None
    lookup = db.cursor()
    lookup.row_factory = Row
    return lookup.execute(
        "SELECT l.run,l.sequence,l.failure,l.retry_attempt,p.ended_at,a.finished_at,i.identity_key,i.identity_json,"
        "a.dataset,a.period,a.scope FROM jilin_in_place_list_retries l JOIN attempts a ON a.id=l.original_attempt "
        "JOIN attempt_identities i ON i.attempt_id=a.id JOIN production_requests p "
        "ON (p.run,p.sequence,p.attempt_id)=(l.run,l.sequence,a.id) "
        "WHERE a.id=? AND (a.kind,a.outcome,a.reason)=('collect','unknown',?) "
        "AND a.http_status IS NULL AND a.business_status IS NULL AND a.finished_at>=p.ended_at "
        "AND (p.method,p.path,p.charged,p.outcome,p.reason)=('POST',?,1,'unknown',?) AND p.http_status IS NULL "
        "AND p.started_at>=a.started_at AND p.ended_at>=p.started_at "
        "AND NOT EXISTS(SELECT 1 FROM released_attempts WHERE attempt_id=a.id)",
        (original, UNKNOWN_REQUEST, LIST_QUERY, UNKNOWN_REQUEST)).fetchone()


def authorize(ledger, original, kind, dataset, period, scope, identity, day_recollect):
    target = authorized_target(ledger.db, original)
    if (target is None or target["retry_attempt"] is not None or identity is None or identity.province != "jilin"
            or identity.operation != "query" or identity.file_key is not None or identity.page is None
            or (kind, dataset, period, scope, identity.key, canonical(identity.document()).decode()) != (
                "collect", target["dataset"], target["period"], target["scope"], target["identity_key"], target["identity_json"])
            or ledger.clock() < target["ended_at"] + DELAY
            or ledger.db.execute("SELECT MAX(id) FROM attempts").fetchone()[0] != original
            or ledger.unsettled() or ledger.db.execute("SELECT 1 FROM production_requests WHERE outcome='pending'").fetchone()):
        raise ValueError(REFUSED)
    from .production_jilin_recollect import PURPOSE, plan_for

    day_scope = scope.rpartition(".")[0] if "." in scope else ""
    task = ledger.task(dataset, period, day_scope)
    if task is None or task["status"] != "pending" or task["artifact_sha256"] is not None:
        raise ValueError(REFUSED)
    plan = plan_for(ledger, dataset, period, day_scope)
    if day_recollect is None:
        if plan is not None or task["reason"] == PURPOSE or ledger.legacy_states(identity.key):
            raise ValueError(REFUSED)
        return None
    if plan is None or plan["source_attempt_id"] != day_recollect or task["reason"] != PURPOSE:
        raise ValueError(REFUSED)
    reservation = ledger.db.execute(
        "SELECT previous_sha256 FROM jilin_day_recollection_attempts WHERE attempt_id=? AND "
        "(source_attempt_id,page,identity_key)=(?,?,?) AND received_sha256 IS NULL AND comparison IS NULL "
        "AND records IS NULL AND reported_total IS NULL", (original, day_recollect, identity.page, identity.key)).fetchone()
    if reservation is None:
        raise ValueError(REFUSED)
    return reservation[0]


def link(ledger, original, retry):
    if ledger.db.execute("UPDATE jilin_in_place_list_retries SET retry_attempt=? WHERE original_attempt=? AND retry_attempt IS NULL",
                         (retry, original)).rowcount != 1:
        raise ValueError(REFUSED)


def recorded(db, original, *, finished=True):
    target = authorized_target(db, original)
    if target is None or target["retry_attempt"] is None:
        return None
    lookup = db.cursor()
    lookup.row_factory = Row
    retry = lookup.execute("SELECT a.*,i.identity_key,i.identity_json FROM attempts a JOIN attempt_identities i ON i.attempt_id=a.id "
                       "WHERE a.id=?", (target["retry_attempt"],)).fetchone()
    keys = ("dataset", "period", "scope", "identity_key", "identity_json")
    if (retry is None or retry["kind"] != "collect" or retry["id"] <= original
            or tuple(retry[key] for key in keys) != tuple(target[key] for key in keys)
            or retry["started_at"] < target["ended_at"] + HISTORICAL_MINIMUM_DELAY
            or retry["started_at"] < target["finished_at"]):
        return None
    if finished:
        wire = lookup.execute("SELECT run,charged,outcome,http_status,reason,started_at,ended_at FROM production_requests "
                          "WHERE attempt_id=? AND method='POST' AND path=? AND charged=1", (retry["id"], LIST_QUERY)).fetchall()
        if (retry["outcome"] not in ("success", "empty") or retry["http_status"] != 200 or len(wire) != 1
                or tuple(wire[0])[:5] != (target["run"], 1, "finished", 200, None) or retry["finished_at"] is None
                or not retry["started_at"] <= wire[0]["started_at"] <= wire[0]["ended_at"] <= retry["finished_at"]):
            return None
    return target["run"], target["sequence"], original


def resolved(db, original):
    link = recorded(db, original, finished=False)
    if link is None:
        return None
    if recorded(db, original):
        return link
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='jilin_unknown_attempt_reviews'").fetchone() and db.execute(
            "SELECT 1 FROM jilin_unknown_attempt_reviews WHERE attempt_id=(SELECT retry_attempt "
            "FROM jilin_in_place_list_retries WHERE original_attempt=?)", (original,)).fetchone():
        return link
    return None


def predecessor(db, retry):
    if not available(db):
        return None
    row = db.execute("SELECT original_attempt FROM jilin_in_place_list_retries WHERE retry_attempt=?", (retry,)).fetchone()
    return row[0] if row and recorded(db, row[0], finished=False) else None


def open_checkpoint(db):
    if not available(db):
        return False
    reviews = db.execute("SELECT 1 FROM sqlite_master WHERE name='jilin_unknown_attempt_reviews'").fetchone()
    for original, in db.execute("SELECT original_attempt FROM jilin_in_place_list_retries"):
        if resolved(db, original):
            continue
        if not reviews or not db.execute("SELECT 1 FROM jilin_unknown_attempt_reviews WHERE attempt_id=?",
                                         (original,)).fetchone():
            return True
    return False
