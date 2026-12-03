"""Bounded, durable rechecks of a day's proved-empty option lists."""
from datetime import timedelta
import json
import sqlite3

from . import periods, production_recheck
from .ledger import OPTION_LIST_EMPTY
from .province_registry import OPTION_LIST_EMPTY_FAULT

REQUEST_KEY = "_production_option_list_retry"
NOT_DUE = "production_option_list_retry_not_due"
FINISHED = "production_option_list_retry_finished"
UNPROVED = "production_option_list_retry_unproved"
BINDING_REQUIRED = "production_option_list_retry_binding_required"
TABLE = "production_option_list_retries"
SCHEMA = """
CREATE TABLE IF NOT EXISTS production_option_list_retries(
    attempt_id INTEGER PRIMARY KEY REFERENCES attempts(id), dataset TEXT NOT NULL, period TEXT NOT NULL,
    target_path TEXT NOT NULL, result TEXT CHECK(result IN ('empty','nonempty')), sources_json TEXT, reopened INTEGER);
CREATE INDEX IF NOT EXISTS production_option_list_retry_day ON production_option_list_retries(dataset,period);
CREATE INDEX IF NOT EXISTS production_option_list_empty_tasks ON tasks(dataset,period,scope)
    WHERE status='deferred' AND reason='option_list_empty' AND artifact_sha256 IS NULL;
"""
DEFERRED = f"t.status='deferred' AND t.reason='{OPTION_LIST_EMPTY}' AND t.artifact_sha256 IS NULL"
HAS_RECEIPT = """EXISTS (SELECT 1 FROM attempts a JOIN production_option_list_deferrals d ON a.id=d.attempt_id
    JOIN production_requests w ON (w.run,w.sequence)=(d.request_run,d.request_sequence)
    JOIN attempts src ON w.attempt_id=src.id AND (src.dataset,src.period)=(a.dataset,a.period)
    WHERE (a.dataset,a.period,a.scope)=(t.dataset,t.period,t.scope) AND a.kind='collect' AND d.scope=t.scope
      AND a.outcome='not_sent' AND a.reason=? AND d.target_path=? AND w.method='POST' AND w.outcome='finished'
      AND w.charged=1 AND w.http_status=200 AND w.reason IS NULL AND w.path<>d.target_path
      AND src.id<=a.id AND src.started_at<=w.started_at AND w.started_at<=w.ended_at AND w.ended_at<=a.finished_at
      AND d.attempt_id=(SELECT MAX(d2.attempt_id) FROM attempts a2 JOIN production_option_list_deferrals d2 ON a2.id=d2.attempt_id
        WHERE (a2.dataset,a2.period,a2.scope)=(t.dataset,t.period,t.scope) AND d2.scope=t.scope))"""
NOT_SCOPE_HELD = """NOT EXISTS (SELECT 1 FROM production_option_scope_holds h
    WHERE (h.dataset,h.scope)=(t.dataset,t.scope))"""


def rule(registration, spec):
    policy = registration.production_option_list_retry
    if (policy is not None and spec.id in policy.datasets and spec.status == "enabled" and spec.period["kind"] == "day"
            and spec.request["transport"] == "component" and "pagination" not in spec.request and spec.documents is None
            and production_recheck.has_period_matcher(spec)):
        return policy


def _window(spec, policy):
    today = periods.today()
    newest = spec.newest_due(on=today) or today.isoformat()
    oldest = (periods.parse("day", newest) - timedelta(days=policy.days - 1)).isoformat()
    end = spec.period.get("end", "today")
    return max(spec.period["start"], oldest), newest if end == "today" else min(end, newest)


def _days(db, dataset, bounds=()):
    return db.execute(f"SELECT period, MAX(updated_at) AS last, COUNT(*) AS deferred FROM tasks t "
                      f"WHERE dataset=? AND {DEFERRED}" + (" AND period BETWEEN ? AND ?" if bounds else "")
                      + " GROUP BY period ORDER BY period DESC", (dataset, *bounds))


def _history(db, dataset, period):
    return db.execute("SELECT COUNT(*),MAX(COALESCE(a.finished_at,a.started_at)) "
                      "FROM production_option_list_retries r JOIN attempts a ON a.id=r.attempt_id "
                      "WHERE r.dataset=? AND r.period=?", (dataset, period)).fetchone()


def next_task(engine, spec, policy, oldest, *, scoped):
    ledger, db = engine.ledger, engine.ledger.db
    if not ledger._table_exists("production_option_list_deferrals") or not ledger._table_exists(TABLE):
        return None
    start, end = _window(spec, policy)
    held = ledger._table_exists("production_option_scope_holds")
    for period, last, _ in _days(db, spec.id, (max(start, oldest or start), end)):
        used, tried_at = _history(db, spec.id, period)
        if used >= policy.max_retries or max(last, tried_at or last) + policy.interval_seconds > engine.clock():
            continue
        rows = db.execute(f"SELECT * FROM tasks t WHERE dataset=? AND period=? AND {DEFERRED}"
                          + (" AND (scope<>'')=?" if scoped is not None else "")
                          + (f" AND {NOT_SCOPE_HELD}" if held else "") + f" AND {HAS_RECEIPT} ORDER BY scope",
                          (spec.id, period, *((scoped,) if scoped is not None else ()), OPTION_LIST_EMPTY_FAULT,
                           spec.request["path"]))
        for task in rows:
            scope = task["scope"]
            if (scope in spec.scope_index() and production_recheck.has_period_matcher(spec, spec.scope_values(scope))
                    and not ledger.consumed(spec.id, period, scope)
                    and not ledger.consumed_identity(engine.task_identity(spec, period, scope).key)):
                return task
    return None


def reserve(ledger, attempt, spec, period, policy):
    """Before navigation, bind a single new attempt to the day, including across restarts."""
    db = ledger.db
    dataset = spec.id
    start, end = _window(spec, policy)
    if not start <= period <= end or not ledger._table_exists("production_option_list_deferrals"):
        return False
    with db:
        db.execute("BEGIN IMMEDIATE")
        candidate = db.execute(f"SELECT t.scope FROM tasks t JOIN attempts p USING(dataset,period,scope) WHERE p.id=? "
                               f"AND (t.dataset,t.period)=(?,?) AND p.kind='probe' AND p.outcome='pending' "
                               f"AND {DEFERRED} AND {HAS_RECEIPT}"
                               + (f" AND {NOT_SCOPE_HELD}" if ledger._table_exists("production_option_scope_holds") else ""),
                               (attempt, dataset, period, OPTION_LIST_EMPTY_FAULT, spec.request["path"])).fetchone()
        if candidate is None or ledger.consumed(dataset, period, candidate["scope"]):
            return False
        identity, = db.execute("SELECT identity_key FROM attempt_identities WHERE attempt_id=?", (attempt,)).fetchone()
        if ledger.consumed_identity(identity):
            return False
        row = db.execute(f"SELECT MAX(updated_at) FROM tasks t WHERE (dataset,period)=(?,?) AND {DEFERRED}",
                         (dataset, period)).fetchone()
        used, last = _history(db, dataset, period)
        if row[0] is None or used >= policy.max_retries or max(row[0], last or row[0]) + policy.interval_seconds > ledger.clock():
            return False
        db.execute("INSERT INTO production_option_list_retries(attempt_id,dataset,period,target_path) VALUES(?,?,?,?)",
                   (attempt, dataset, period, spec.request["path"]))
    return True


def settle(ledger, attempt, dataset, period, scope, *, code, target_path, empty, sources):
    """Settle the proof once for the day, without rewriting old deferral receipts."""
    db = ledger.db
    with db:
        db.execute("BEGIN IMMEDIATE")
        proof = db.execute(f"SELECT 1 FROM {TABLE} r JOIN tasks t USING(dataset,period) "
                           f"WHERE (r.attempt_id,r.dataset,r.period,t.scope,r.target_path)=(?,?,?,?,?) "
                           f"AND r.result IS NULL AND {DEFERRED}",
                           (attempt, dataset, period, scope, target_path)).fetchone()
        ledger.not_sent(attempt, code)
        if proof is None:
            return None
        reopened = 0
        if not empty:
            reopened = db.execute(f"UPDATE tasks AS t SET status='pending',reason=NULL,updated_at=? "
                                  f"WHERE (dataset,period)=(?,?) AND {DEFERRED}", (ledger.clock(), dataset, period)).rowcount
        db.execute(f"UPDATE {TABLE} SET result=?,sources_json=?,reopened=? WHERE attempt_id=?",
                   ("empty" if empty else "nonempty", json.dumps(sources, sort_keys=True), reopened, attempt))
    return reopened


def witnessed_source(db, wire, dataset, period, target_path, digest, *, empty=False):
    """A later task may cite a probe only after its dated proof was committed."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (TABLE,)).fetchone():
        return False
    row = db.execute(f"""SELECT r.sources_json FROM {TABLE} r JOIN attempts a ON a.id=r.attempt_id
        WHERE (r.attempt_id,r.dataset,r.period,r.target_path)=(?,?,?,?) AND a.kind='probe' AND a.outcome='not_sent'
          AND a.reason=CASE r.result WHEN 'empty' THEN ? WHEN 'nonempty' THEN ? END
          AND (a.dataset,a.period)=(r.dataset,r.period)
          AND a.started_at<=? AND a.finished_at>=? AND (NOT ? OR r.result='empty')""",
        (wire["attempt_id"], dataset, period, target_path, OPTION_LIST_EMPTY_FAULT, FINISHED,
         wire["started_at"], wire["ended_at"], empty)).fetchone()
    if row is None:
        return False
    try:
        sources = json.loads(row["sources_json"])
    except (ValueError, TypeError):
        return False
    expected = {"source_attempt_id": wire["attempt_id"], "source_run": wire["run"], "source_sequence": wire["sequence"],
                "response_sha256": digest, "path": wire["path"]}
    return isinstance(sources, list) and any(isinstance(source, dict) and all(source.get(k) == v for k, v in expected.items())
                                              for source in sources)


def report(db, registration, specs, tables, now):
    policy = registration.production_option_list_retry
    has_history = TABLE in tables
    datasets = {}
    for name in sorted(policy.datasets & specs.keys()):
        spec = specs[name]
        if not rule(registration, spec):
            continue
        oldest, newest = _window(spec, policy)
        expired, recent = [], []
        for period, last, count in _days(db, name):
            if period < oldest:
                expired.append(period)
                continue
            used, tried_at = _history(db, name, period) if has_history else (0, None)
            not_before = max(last, tried_at or last) + policy.interval_seconds
            status = ("retry_limit_reached" if used >= policy.max_retries else "not_due" if period > newest else
                      "waiting_interval" if now < not_before else "ready")
            recent.append({"period": period, "deferred": count, "retries_used": used, "status": status,
                           "not_before": not_before if status in ("waiting_interval", "ready") else None})
        if expired or recent:
            datasets[name] = {"newest_due": newest, "outside_window": expired, "recent": recent}
    return {"days": policy.days, "interval_seconds": policy.interval_seconds,
            "max_retries": policy.max_retries, "datasets": datasets}
