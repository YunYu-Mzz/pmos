"""Backoff for fully answered Jilin 5030 service failures."""

from .browser.transport import SITE_SERVICE_UNAVAILABLE
from .production_jilin_unknown_evidence import PAGE_VIEW_APPROVAL

RECHECK_DELAY = 60
COOLDOWN_SECONDS = 600
COOLDOWN_COUNT = 5
COOLDOWN_EVENT = "site_service_unavailable_cooldown"
COOLDOWN_STATE = "jilin_service_unavailable_cooldown"
DEFERRED_TASKS = "jilin_service_unavailable_tasks"
REQUEST_BACKOFF = "jilin_service_unavailable_request_backoff"
RELEASED = ("SELECT a.id FROM attempts a JOIN released_attempts r ON r.attempt_id=a.id "
            "WHERE a.outcome='failed' AND r.approval=? AND (a.reason='site_service_unavailable' "
            "OR (a.id=89710 AND a.reason='observation_rate_limited'))")


def release_answered(ledger, fault, identity, dataset, period, scope, path):
    attempt = fault.detail.get("attempt")
    if (fault.unsent or not fault.body or identity is None or identity.file_key is not None
            or identity.province != "jilin" or identity.operation != "query" or type(attempt) is not int):
        return
    ledger.db.execute("BEGIN IMMEDIATE")
    with ledger.db:
        row = ledger.db.execute(
            "SELECT a.dataset,a.period,a.scope,a.kind,a.outcome,a.reason,a.http_status,a.business_status,i.identity_key "
            "FROM attempts a JOIN attempt_identities i ON i.attempt_id=a.id WHERE a.id=? AND a.finished_at>=a.started_at",
            (attempt,),
        ).fetchone()
        if row is None or tuple(row) != (dataset, period, scope, "collect", "failed", SITE_SERVICE_UNAVAILABLE,
                                        200, "5030", identity.key):
            return
        requests = ledger.db.execute(
            "SELECT outcome,charged,http_status,reason FROM production_requests "
            "WHERE attempt_id=? AND method='POST' AND path=? AND charged=1", (attempt, path),
        ).fetchall()
        if [tuple(request) for request in requests] != [("failed", 1, 200, SITE_SERVICE_UNAVAILABLE)]:
            return
        ledger.db.execute("INSERT INTO released_attempts VALUES(?,?,?)", (attempt, PAGE_VIEW_APPROVAL, ledger.clock()))


def _key(task):
    return task["dataset"], task["period"], task["scope"]


def defer_task(engine, key, fault):
    state, now = engine.state, engine.clock()
    queued = state.read(DEFERRED_TASKS, [])
    prior = next((entry for entry in queued if _key(entry) == key), None)
    cursor = state.read("page_cursor")
    if cursor is not None and _key(cursor) != key:
        cursor = None
    dataset, period, scope = key
    retry = {"dataset": dataset, "period": period, "scope": scope, "cursor": cursor,
             "attempt": fault.detail.get("attempt"), "ready_at": now + RECHECK_DELAY, "tail": prior is not None}
    state.write(DEFERRED_TASKS, [entry for entry in queued if _key(entry) != key] + [retry])
    if retry["tail"] and cursor is not None:
        state.remove("page_cursor")
    fault.detail["service_recheck_scheduled"] = True
    state.event("site_service_unavailable_recheck", dataset=dataset, period=period, scope=scope,
                page=cursor and cursor["page"], attempt=retry["attempt"], ready_at=retry["ready_at"],
                at_queue_tail=retry["tail"], message=fault.detail.get("message"))


def clear_task(state, key):
    queued = state.read(DEFERRED_TASKS, [])
    remaining = [entry for entry in queued if _key(entry) != key]
    if len(remaining) != len(queued):
        state.write(DEFERRED_TASKS, remaining)


def next_task(engine, enabled, select):
    queued = engine.state.read(DEFERRED_TASKS, [])
    if not queued:
        return select(enabled)
    cursor = engine.state.read("page_cursor")
    if cursor is not None and not any(_key(entry) == _key(cursor) for entry in queued):
        return select(enabled)
    now = engine.clock()
    enabled_ids = {spec.id for spec in enabled}
    ready = [entry for entry in queued if entry["ready_at"] <= now and entry["dataset"] in enabled_ids]
    for entry in ready:
        dataset, period, scope = _key(entry)
        if entry["tail"] and cursor is not None and _key(cursor) != _key(entry):
            continue
        if scope.startswith("jlproof_"):
            from .production_jilin_filter_trial import pending_task

            task = pending_task(engine, [spec for spec in enabled if spec.id == dataset])
            if task is None or _key(task) != _key(entry):
                clear_task(engine.state, _key(entry))
                continue
        else:
            task = engine.ledger.task(dataset, period, scope)
            if task is None or task["status"] not in ("pending", "empty"):
                clear_task(engine.state, _key(entry))
                continue
        if entry["cursor"] is not None:
            engine.state.write("page_cursor", entry["cursor"])
        return task, set()
    delayed = {entry["dataset"] for entry in queued if entry["ready_at"] > now}
    return select([spec for spec in enabled if spec.id not in delayed])


def defer_request(engine, fault):
    if not fault.detail.get("service_recheck_scheduled"):
        engine.state.write(REQUEST_BACKOFF, engine.clock() + RECHECK_DELAY)


def wait(engine):
    state, now, db = engine.state, engine.clock(), engine.ledger.db
    if not engine.ledger._table_exists("production_requests"):
        return None
    cooldown = state.read(COOLDOWN_STATE, {})
    until = cooldown.get("until", 0)
    if until > now:
        engine._status(COOLDOWN_EVENT, wait_seconds=round(until - now))
        return min(until - now, 30)
    failures = db.execute(
        "SELECT ended_at FROM production_requests WHERE reason=? AND outcome='failed' AND charged=1 AND http_status=200 "
        "AND ended_at>? AND ended_at<=? ORDER BY ended_at DESC LIMIT ?",
        (SITE_SERVICE_UNAVAILABLE, max(until, now - COOLDOWN_SECONDS), now, COOLDOWN_COUNT),
    ).fetchall()
    if len(failures) >= 2 and until and not cooldown.get("reported"):
        recent = db.execute(
            "SELECT outcome,reason FROM production_requests WHERE charged=1 AND ended_at>? AND ended_at<=? "
            "ORDER BY ended_at DESC LIMIT 2", (until, now),
        ).fetchall()
        if [tuple(row) for row in recent] == [("failed", SITE_SERVICE_UNAVAILABLE)] * 2:
            state.event("site_service_unavailable_needs_review", message="需要审批。吉林服务暂不可用在冷却后再次连续出现")
            state.write(COOLDOWN_STATE, {**cooldown, "reported": True})
    if len(failures) >= COOLDOWN_COUNT:
        until = failures[0][0] + COOLDOWN_SECONDS
        state.write(COOLDOWN_STATE, {"until": until})
        state.event(COOLDOWN_EVENT, failures=len(failures), resume_at=until)
        engine._status(COOLDOWN_EVENT, wait_seconds=round(until - now))
        return min(until - now, 30)
    queued = state.read(DEFERRED_TASKS, [])
    due = [entry["ready_at"] for entry in queued if not entry["tail"]]
    if failures and not queued:
        due.append(failures[0][0] + RECHECK_DELAY)
    remaining = max([state.read(REQUEST_BACKOFF, 0), *due]) - now
    return min(remaining, 30) if remaining > 0 else None
