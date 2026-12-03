"""Cooldown and Beijing-day quota for registered, proved-unsent preparations."""
from datetime import datetime, time, timedelta
from urllib.parse import urlsplit

from . import production_early_recheck as early
from .engine import UNSENT_COOLDOWN_SECONDS, collection_page_scope
from .faults import Fault
from .ledger import EARLY_RECHECK_OPERATION
from .periods import CHINA
from .production_accounting import unsent_target_evidence

STATE = "unsent_retries"
DAILY_LIMIT = 6
CAP = "unsent_daily_cap:"


def report(state, now, codes):
    if not codes:
        return []
    day = datetime.fromtimestamp(now, CHINA).date().isoformat()
    entries = []
    for _, saved in sorted((state.read(STATE) or {}).items()):
        if saved["code"] not in codes:
            continue
        entry = dict(saved)
        if entry["beijing_date"] != day:
            entry.update(beijing_date=day, used=0, no_retry_reason=None)
        if entry["next_due_at"] is not None and entry["next_due_at"] <= now:
            entry.update(next_due_at=None, reason=None)
        entries.append(entry)
    return entries


def holds(state, now, codes):
    current = {}
    for entry in report(state, now, codes):
        dataset, due = entry["dataset"], entry["next_due_at"]
        if due is not None and (dataset not in current or due > current[dataset]["until"]):
            current[dataset] = {**entry, "status": "paused", "until": due}
    return current


def _record(state, row, code, now, refusal):
    dataset = row["dataset"]
    entries = state.read(STATE) or {}
    key = f"{dataset}:{code}"
    previous = entries.get(key, {})
    day = datetime.fromtimestamp(now, CHINA).date()
    used = previous.get("used", 0) if previous.get("beijing_date") == day.isoformat() else 0
    due, reason = previous.get("next_due_at"), previous.get("reason")
    if due is not None and due <= now:
        due, reason = None, None
    if refusal is None:
        if used < DAILY_LIMIT:
            used += 1
            due, reason = now + UNSENT_COOLDOWN_SECONDS, "unsent:" + code
        else:
            due = datetime.combine(day + timedelta(days=1), time.min, CHINA).timestamp()
            reason = refusal = CAP + code
    entry = {"dataset": dataset, "code": code, "beijing_date": day.isoformat(), "used": used,
             "next_due_at": due, "reason": reason, "attempt": row["id"],
             "attempt_beijing_date": day.isoformat(), "no_retry_reason": refusal}
    state.write(STATE, {**entries, key: entry})
    return entry


def _admission_refusal(engine, gate, row, now, fault, request, identity, grants, plan):
    if (row["kind"] != "collect" or identity is None or grants.keys() - {"settled_recollection"}
            or identity.operation not in ("query", EARLY_RECHECK_OPERATION)
            or (plan is not None and ("early_recheck" not in plan or identity.operation != EARLY_RECHECK_OPERATION))
            or grants.get("settled_recollection") != (plan["source_attempt_id"] if plan is not None else None)):
        return "operation_not_eligible"
    if gate is None:
        return "production_gate_missing"
    target = urlsplit(request["path"]).path
    ledger = engine.ledger
    if gate.target_sent or ledger.db.execute(
            "SELECT 1 FROM production_requests WHERE attempt_id=? AND path=? AND charged=1", (row["id"], target)).fetchone():
        return "target_sent"
    if unsent_target_evidence(ledger.db, row["id"], target, window=(row["started_at"], now)) is None:
        return "request_evidence_unproved"
    if engine.state.blocked() or engine.state.control().get("stop_all") or gate.blocked or gate.user_stop.is_set():
        return "province_protected"
    if gate.closed or gate.refusal or gate.failed_request or not gate._guard_business_drained():
        return "production_gate_not_ready"
    if (not fault.unsent or fault.category != "local" or fault.http_status is not None
            or fault.business_status is not None or fault.body is not None):
        return "not_local_unsent"
    if gate._navigation_status_count:
        # Accepted or tolerated navigation business codes still disqualify a retry.
        return "navigation_business_error"
    return None


def _identity_refusal(engine, row, identity, plan):
    ledger = engine.ledger
    if ledger.consumed_identity(identity.key):
        return "identity_consumed"
    if plan is not None:
        return early.retry_refusal(engine, plan, row, identity)
    if ledger.consumed(row["dataset"], row["period"], row["scope"]):
        return "identity_consumed"
    scope = row["scope"]
    if identity.page is not None:
        scope = scope.rpartition(".")[0]
        if row["scope"] != collection_page_scope(scope, identity.page):
            return "identity_scope_mismatch"
    task = ledger.task(row["dataset"], row["period"], scope)
    if task is None or (task["status"], task["artifact_sha256"]) != ("pending", None):
        return "task_not_pending"
    return None


def settle(engine, gate, attempt, fault, request, identity, grants, plan):
    ledger = engine.ledger
    with ledger.db:
        ledger.db.execute("BEGIN IMMEDIATE")
        row = ledger.db.execute("SELECT * FROM attempts WHERE id=?", (attempt,)).fetchone()
        now = engine.clock()
        refusal = _admission_refusal(engine, gate, row, now, fault, request, identity, grants, plan)
        # The formal ledger takes precedence over a preparation helper's
        # unsent flag. Keep the identity consumed if the wire contradicts it.
        unknown = refusal in ("target_sent", "request_evidence_unproved")
        if unknown:
            ledger.finish(attempt, "unknown", reason="observation_unknown_request")
        else:
            ledger.not_sent(attempt, fault.code)
            if refusal is None:
                refusal = _identity_refusal(engine, row, identity, plan)
        # Write the cooling window before requeueing. If settlement is interrupted,
        # the ordinary pending-attempt protection still prevents dispatch.
        entry = _record(engine.state, row, fault.code, now, refusal)
        if refusal is None and plan is not None:
            early.reschedule(ledger, plan, attempt, entry["next_due_at"])
    fault.unsent_retry_scheduled = refusal is None
    if refusal is not None:
        engine.state.event("unsent_retry_refused", **entry)
    elif entry["reason"].startswith(CAP):
        engine.state.event("unsent_retry_daily_cap", **entry, alert=True)
    else:
        engine.state.event("unsent_retry_scheduled", **entry)
    if unknown:
        gate.stop("observation_unknown_request", source="request_handler")
        raise Fault("observation_unknown_request", "network") from fault
