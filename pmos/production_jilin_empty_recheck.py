"""Durable daily rechecks of verified empty Jilin listings (JL-6 reply 119)."""
from dataclasses import replace
from datetime import datetime, time, timedelta
import json

from . import paging, periods
from .browser.jilin_navigation import navigation_plan
from .contracts import canonical, period_matches
from .engine import collection_page_scope, settle_collection_task
from .production_jilin_service_unavailable import RELEASED
from .spec import scope_key


CURSOR = "jilin_empty_recheck"
REFUSED = "jilin_empty_recheck_unproven"
EMPTY_REASON = "verified_empty_listing"
APPROVAL = "你直接监督codex一直到吉林稳定运行起来"
RESTART = "restart-interrupted-empty-recheck"
PREFIX_MISMATCH = "jilin_empty_recheck_prefix_sha_mismatch"
BACKFILL = "jl119"
BACKFILL_LAST_DAY = "2026-12-01"
BACKFILL_DATASETS = tuple("JL238 JL239 JL241 JL242 JL243 JL244 JL245 JL251 JL252 JL260 JL261 "
                          "JL275 JL288 JL289 JL299 JL558".split())
SCHEMA = """
CREATE TABLE IF NOT EXISTS jilin_empty_rechecks(
  id INTEGER PRIMARY KEY, dataset TEXT NOT NULL, period TEXT NOT NULL, scope TEXT NOT NULL,
  round TEXT NOT NULL, source_attempt INTEGER NOT NULL, approval TEXT NOT NULL,
  started_at REAL NOT NULL, finished_at REAL, first_nonempty_at REAL, reason TEXT,
  status TEXT NOT NULL CHECK(status IN ('active','empty','saved','review')),
  UNIQUE(dataset,period,scope,round));
CREATE TABLE IF NOT EXISTS jilin_empty_recheck_pages(
  recheck_id INTEGER NOT NULL, page INTEGER NOT NULL, attempt_id INTEGER PRIMARY KEY);
CREATE INDEX IF NOT EXISTS jilin_empty_recheck_page_lookup ON jilin_empty_recheck_pages(recheck_id,page);
CREATE TABLE IF NOT EXISTS jilin_empty_recheck_restarts(
  recheck_id INTEGER PRIMARY KEY, previous_id INTEGER NOT NULL UNIQUE, entry_json TEXT NOT NULL);
"""


def window(now):
    local = datetime.fromtimestamp(now, periods.CHINA)
    day = local.date()
    return ((day - timedelta(days=13)).isoformat(), day.isoformat(),
            datetime.combine(day, time.min, periods.CHINA).timestamp(), local.time() >= time(1, 30))


def eligible(spec):
    request = spec.request
    pagination = request.get("pagination")
    if (spec.period["kind"] != "day" or spec.documents is not None or spec.period.get("daily")
            or request["transport"] != "component" or request.get("method", "POST") != "POST"
            or not pagination or paging.first_page(pagination) != 1 or not pagination.get("total")):
        return False
    plan = navigation_plan(spec)
    if plan is None or plan["binding"].get("periodKind") != "day":
        return False
    binding = plan["binding"]
    return (not binding.get("component") and (
        bool(binding.get("dateFormFields")) or (binding.get("dateInputCount") == 1 and bool(binding.get("dateLabels")))
        or (spec.id == "JL558" and request["path"] == "/px-userside-settlement-out/seXhReport/pageList"
            and binding.get("dateInputCount") == 2 and binding.get("dateLabels") == ["开始日期", "结束日期"])))


def _backfill(dataset, period, scope):
    return period <= BACKFILL_LAST_DAY and (
        dataset == "JL237" and bool(scope) and period >= "2026-11-17"
        or dataset in BACKFILL_DATASETS and not scope and period >= "2026-11-22")


def _round(db, task, now):
    dataset, period, scope = (task[key] for key in ("dataset", "period", "scope"))
    if (task["status"], task["reason"], task["artifact_sha256"]) != ("empty", EMPTY_REASON, None):
        return None
    first, today, midnight, ready = window(now)
    rows = db.execute("SELECT round,started_at,finished_at,status FROM jilin_empty_rechecks "
                      "WHERE (dataset,period,scope)=(?,?,?)", (dataset, period, scope)).fetchall()
    if active := next((row["round"] for row in rows if row["status"] == "active"), None):
        return active
    if any(row["status"] == "review" for row in rows):
        return None
    if period > today:
        return None
    if _backfill(dataset, period, scope) and not any(row["round"] == BACKFILL for row in rows):
        return BACKFILL
    if ready and first <= period <= today and not any(
            row["round"] == today or (row["finished_at"] or row["started_at"]) >= midnight for row in rows):
        return today
    return None


def pending_task(engine, enabled):
    specs = {spec.id: spec for spec in enabled}
    if not specs:
        return None
    now = engine.clock()
    first, today, _, ready = window(now)
    rows = engine.ledger.db.execute(
        f"SELECT * FROM tasks WHERE dataset IN ({','.join('?' for _ in specs)}) "
        "AND status='empty' AND reason=? AND artifact_sha256 IS NULL AND "
        "((? AND period BETWEEN ? AND ?) OR period BETWEEN ? AND ? OR EXISTS "
        "(SELECT 1 FROM jilin_empty_rechecks r WHERE r.status='active' AND "
        "(r.dataset,r.period,r.scope)=(tasks.dataset,tasks.period,tasks.scope))) ORDER BY dataset,period DESC,scope",
        (*specs, EMPTY_REASON, ready, first, today, "2026-11-17", min(today, BACKFILL_LAST_DAY)),
    )
    daily = None
    for task in rows:
        round_key = _round(engine.ledger.db, task, now)
        if round_key is None:
            continue
        spec = specs[task["dataset"]]
        if not eligible(spec):
            continue
        scope = task["scope"]
        default = not scope and spec.source.get("native_filter_keep_default") is True
        if not default and scope not in spec.scope_index():
            continue
        if round_key == BACKFILL or active(engine.ledger, task["dataset"], task["period"], scope) is not None:
            return task
        if daily is None:
            daily = task
    return daily


def active(ledger, dataset, period, scope):
    return ledger.db.execute("SELECT * FROM jilin_empty_rechecks WHERE (dataset,period,scope)=(?,?,?) "
                             "AND status='active'", (dataset, period, scope)).fetchone()


def _latest_attempt(ledger, dataset, period, attempt_scope):
    return ledger.db.execute(
        "SELECT a.*,i.identity_key,i.identity_json FROM attempts a LEFT JOIN attempt_identities i ON i.attempt_id=a.id "
        "WHERE (a.dataset,a.period,a.scope)=(?,?,?) AND a.kind='collect' AND a.outcome!='not_sent' "
        f"AND a.id NOT IN ({RELEASED}) ORDER BY a.id DESC LIMIT 1", (dataset, period, attempt_scope, APPROVAL)).fetchone()


def _identified(attempt, identity):
    return (attempt is not None and attempt["identity_key"] == identity.key
            and attempt["identity_json"] == canonical(identity.document()).decode())


def _answered(attempt):
    return (attempt is not None and attempt["finished_at"] is not None and attempt["http_status"] == 200
            and attempt["outcome"] in ("empty", "success"))


def start(ledger, task, identity):
    dataset, period, scope = (task[key] for key in ("dataset", "period", "scope"))
    ledger.db.execute("BEGIN IMMEDIATE")
    with ledger.db:
        current = ledger.task(dataset, period, scope)
        if current is None or (round_key := _round(ledger.db, current, ledger.clock())) is None:
            raise ValueError(REFUSED)
        if plan := active(ledger, dataset, period, scope):
            return plan["id"]
        source = _latest_attempt(ledger, dataset, period, collection_page_scope(scope, 1))
        if not (_identified(source, identity) and _answered(source) and source["outcome"] == "empty"):
            raise ValueError(REFUSED)
        return ledger.db.execute(
            "INSERT INTO jilin_empty_rechecks(dataset,period,scope,round,source_attempt,approval,started_at,status) "
            "VALUES(?,?,?,?,?,?,?,'active')", (dataset, period, scope, round_key, source["id"], APPROVAL, ledger.clock()),
        ).lastrowid


def page_attempt(ledger, recheck, page):
    return ledger.db.execute(
        "SELECT a.*,i.identity_key,i.identity_json FROM jilin_empty_recheck_pages p JOIN attempts a ON a.id=p.attempt_id "
        "JOIN attempt_identities i ON i.attempt_id=a.id WHERE p.recheck_id=? AND p.page=? AND a.outcome!='not_sent' "
        f"AND a.id NOT IN ({RELEASED}) ORDER BY a.id DESC LIMIT 1", (recheck, page, APPROVAL)).fetchone()


def baseline(ledger, recheck, page):
    if not ledger._table_exists("jilin_empty_recheck_restarts"):
        return None
    row = ledger.db.execute("SELECT entry_json FROM jilin_empty_recheck_restarts WHERE recheck_id=?", (recheck,)).fetchone()
    if row is None:
        return None
    prefix = json.loads(row[0])["prefix"]
    return prefix[page - 1] if 1 <= page <= len(prefix) else None


def authorize_attempt(ledger, kind, dataset, period, attempt_scope, identity, recheck):
    if (kind != "collect" or identity is None or identity.province != "jilin" or identity.dataset != dataset
            or identity.operation != "query" or identity.file_key is not None
            or type(identity.page) is not int or identity.page < 1 or type(recheck) is not int
            or not period_matches(period, "day", identity.document()["period"])
            or (ledger.handoff() or {}).get("account_alias") != identity.account_alias):
        raise ValueError(REFUSED)
    dimensions = {key: value for key, value in identity.dimensions.items() if key != "_page_size"}
    scope = scope_key(dimensions)
    plan = active(ledger, dataset, period, scope)
    task = ledger.task(dataset, period, scope)
    if (task is None or (task["status"], task["reason"], task["artifact_sha256"]) != ("empty", EMPTY_REASON, None)
            or plan is None or plan["id"] != recheck or plan["approval"] != APPROVAL
            or attempt_scope != collection_page_scope(scope, identity.page)
            or page_attempt(ledger, recheck, identity.page) is not None):
        raise ValueError(REFUSED)
    retained_page = baseline(ledger, recheck, identity.page)
    if retained_page is not None:
        conflicts = ledger.db.execute(
            "SELECT a.id FROM attempts a LEFT JOIN attempt_identities i ON i.attempt_id=a.id "
            "WHERE a.kind IN ('collect','sample') AND a.outcome!='not_sent' "
            "AND ((a.dataset,a.period,a.scope)=(?,?,?) OR i.identity_key=?) "
            f"AND a.id NOT IN ({RELEASED}) ORDER BY a.id", (dataset, period, attempt_scope, identity.key, APPROVAL),
        )
        expected = [plan["source_attempt"], retained_page["attempt"]] if identity.page == 1 else [retained_page["attempt"]]
        if (retained_page["identity_key"] != identity.key or [row[0] for row in conflicts] != expected
                or ledger.legacy_states(identity.key)):
            raise ValueError(REFUSED)
    elif identity.page == 1:
        source = _latest_attempt(ledger, dataset, period, attempt_scope)
        if not (_identified(source, identity) and _answered(source) and source["outcome"] == "empty"
                and source["id"] == plan["source_attempt"]):
            raise ValueError(REFUSED)
    if identity.page > 1:
        previous = page_attempt(ledger, recheck, identity.page - 1)
        prior_identity = replace(identity, page=identity.page - 1)
        if (not (_identified(previous, prior_identity) and _answered(previous) and previous["outcome"] == "success")
                or retained_page is None and (ledger.consumed(dataset, period, attempt_scope)
                                              or ledger.consumed_identity(identity.key))):
            raise ValueError(REFUSED)


def reserve(ledger, recheck, identity, attempt):
    ledger.db.execute("INSERT INTO jilin_empty_recheck_pages VALUES(?,?,?)", (recheck, identity.page, attempt))


def retained(attempt, identity):
    if not (_identified(attempt, identity) and _answered(attempt)):
        raise ValueError(REFUSED)
    return "saved" if attempt["outcome"] == "success" else "empty"


def review(ledger, recheck, reason):
    ledger.db.execute("UPDATE jilin_empty_rechecks SET status='review',finished_at=?,reason=? "
                      "WHERE id=? AND status='active'", (ledger.clock(), reason, recheck))


def finish(ledger, spec, period, scope, result, cursor):
    recheck = cursor[CURSOR]
    ledger.db.execute("BEGIN IMMEDIATE")
    with ledger.db:
        plan = active(ledger, spec.id, period, scope)
        if plan is None or plan["id"] != recheck:
            raise ValueError(REFUSED)
        settle_collection_task(ledger, spec, period, scope, result, cursor=cursor, empty_reason=EMPTY_REASON)
        status = "saved" if cursor["records"] else "empty"
        first_nonempty = page_attempt(ledger, recheck, 1)["finished_at"] if status == "saved" else None
        ledger.db.execute("UPDATE jilin_empty_rechecks SET status=?,finished_at=?,first_nonempty_at=? WHERE id=?",
                          (status, ledger.clock(), first_nonempty, recheck))
    return first_nonempty
