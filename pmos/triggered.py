"""Single-item triggered collection handed off by the fleet coordinator (P-H1).

Iron law enforced here:
    acquire ``<instance>/state/.worker.lock`` -> run gates -> attach browser ->
    collect one item -> detach browser (``playwright.stop()``) -> release lock.

Covers entry validation, lock/browser ordering, pre-browser gates, shared-budget
request caps and deadline truncation (``partial_budget_cap``), attach failure
cleanup, session/fault handling aligned with :meth:`Engine.tick`, graceful
SIGINT/SIGTERM handling with in-flight grace and pending-attempt settling, and
single-line JSON output.
"""
from __future__ import annotations

import asyncio
import json
import math
import os
import re
import signal
import stat
import time
from pathlib import Path
from typing import Any, Callable

from .browser.attach import AttachError
from .engine import Engine, WorkerLockConflict, acquire_worker_lock, legacy_consumed_states, task_identity
from .faults import Fault, decide
from .ledger import Ledger
from .periods import PeriodError
from .province import Province
from .spec import DatasetSpec

SCHEMA = "pmos-collect-triggered/1"
OUTCOMES = frozenset({
    "collected",
    "already_collected",
    "not_yet_published",
    "partial_budget_cap",
    "blocked",
    "failed",
    "refused",
})
ZERO_EXIT_OUTCOMES = frozenset({"collected", "already_collected", "not_yet_published", "partial_budget_cap"})

DATASET_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]{1,63}")
PERIOD_RE = re.compile(r"[A-Za-z0-9_.-]{1,32}")
HANDOFF_ID_RE = re.compile(r"ho-[0-9]{8}T[0-9]{6}-[0-9a-f]{6,16}")
CODE_RE = re.compile(r"[a-z][a-z0-9_:.-]{0,79}")

ALLOWED_SPEC_STATUSES = frozenset({"sampled", "verified", "enabled"})

SHARED_BUDGET_SCHEMA = "fleet-shared-budget/1"
SHARED_BUDGET_KEYS = frozenset({
    "schema",
    "at",
    "pmos_requests_1h",
    "watch_requests_1h",
    "last_pmos_request_at",
    "hourly_total_cap",
    "watch_reserve_per_hour",
})
MAX_SHARED_BUDGET_BYTES = 16384
MAX_STATE_JSON_BYTES = 1024 * 1024
MAX_SPACING_RETRIES = 3
# Coordinator sends SIGKILL 20 s after SIGTERM: 12 s grace + settle + 5 s stop <= 20 s.
TERM_INFLIGHT_GRACE_SECONDS = 12.0
BROWSER_STOP_TIMEOUT_SECONDS = 5.0


def _finite_number(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _positive_int(value: Any) -> bool:
    return type(value) is int and value > 0


def _nonneg_int(value: Any) -> bool:
    return type(value) is int and 0 <= value <= 2**63 - 1


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant: {token}")


def clean_code(value: Any) -> str | None:
    """Return ``value`` if it matches the coordinator fixed-code regex, else None."""
    if type(value) is str and CODE_RE.fullmatch(value) is not None:
        return value
    return None


def exit_code_for_outcome(outcome: str) -> int:
    """Return 0 for collected / already_collected / not_yet_published / partial_budget_cap, non-zero otherwise."""
    return 0 if outcome in ZERO_EXIT_OUTCOMES else 1


def compute_request_room(budget: dict[str, Any]) -> int:
    """Remaining shared-budget room in the 1-hour window after watch usage/reserve."""
    return (
        int(budget["hourly_total_cap"])
        - int(budget["pmos_requests_1h"])
        - max(int(budget["watch_requests_1h"]), int(budget["watch_reserve_per_hour"]))
    )


def build_result(
    handoff_id: str,
    outcome: str,
    requests_used: int = 0,
    items_collected: int = 0,
    *,
    block_category: str | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    """Build a strict ``pmos-collect-triggered/1`` result object."""
    if outcome not in OUTCOMES:
        raise ValueError(f"invalid triggered outcome: {outcome!r}")
    if not _nonneg_int(requests_used):
        raise ValueError("requests_used must be a non-negative int")
    if not _nonneg_int(items_collected):
        raise ValueError("items_collected must be a non-negative int")
    payload: dict[str, Any] = {
        "schema": SCHEMA,
        "handoff_id": str(handoff_id),
        "outcome": outcome,
        "requests_used": requests_used,
        "items_collected": items_collected,
    }
    if block_category is not None:
        cleaned_cat = clean_code(block_category)
        if cleaned_cat is None:
            raise ValueError(f"invalid block_category: {block_category!r}")
        payload["block_category"] = cleaned_cat
    if reason is not None:
        cleaned_reason = clean_code(reason)
        if cleaned_reason is None:
            raise ValueError(f"invalid reason: {reason!r}")
        payload["reason"] = cleaned_reason
    return payload


def format_result_line(result: dict[str, Any]) -> str:
    """Serialize a triggered result as a single-line JSON string (no NaN)."""
    return json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def validate_shared_budget(data: Any) -> dict[str, Any]:
    """Validate a ``shared_budget.json`` payload (matches fleet ``handoff_budget`` rules)."""
    if type(data) is not dict or data.keys() != SHARED_BUDGET_KEYS:
        raise ValueError("shared_budget keys mismatch")
    if data["schema"] != SHARED_BUDGET_SCHEMA:
        raise ValueError("shared_budget schema mismatch")
    at = data["at"]
    if not _finite_number(at) or at < 0:
        raise ValueError("shared_budget invalid at")
    pmos_1h = data["pmos_requests_1h"]
    watch_1h = data["watch_requests_1h"]
    if not _nonneg_int(pmos_1h) or not _nonneg_int(watch_1h):
        raise ValueError("shared_budget invalid request counts")
    last_pmos = data["last_pmos_request_at"]
    if last_pmos is not None and (not _finite_number(last_pmos) or last_pmos < 0):
        raise ValueError("shared_budget invalid last_pmos_request_at")
    total_cap = data["hourly_total_cap"]
    watch_reserve = data["watch_reserve_per_hour"]
    if not _positive_int(total_cap) or not _positive_int(watch_reserve) or watch_reserve >= total_cap:
        raise ValueError("shared_budget invalid caps")
    return {
        "schema": SHARED_BUDGET_SCHEMA,
        "at": float(at),
        "pmos_requests_1h": pmos_1h,
        "watch_requests_1h": watch_1h,
        "last_pmos_request_at": None if last_pmos is None else float(last_pmos),
        "hourly_total_cap": total_cap,
        "watch_reserve_per_hour": watch_reserve,
    }


def read_shared_budget(path: str | os.PathLike[str]) -> dict[str, Any]:
    """Safely read and validate ``shared_budget.json`` (fail-closed)."""
    try:
        raw_path = os.fspath(path)
    except TypeError:
        raise ValueError("budget_unreadable") from None
    if not isinstance(raw_path, str) or not raw_path:
        raise ValueError("budget_unreadable")

    try:
        fd = os.open(raw_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise ValueError("budget_unreadable") from None

    fd_owned = True
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_uid != os.getuid()
            or bool(info.st_mode & 0o022)
        ):
            raise ValueError("budget_unreadable")
        fd_owned = False
        with os.fdopen(fd, "rb") as stream:
            raw = stream.read(MAX_SHARED_BUDGET_BYTES + 1)
    except OSError:
        raise ValueError("budget_unreadable") from None
    finally:
        if fd_owned:
            os.close(fd)

    if len(raw) > MAX_SHARED_BUDGET_BYTES:
        raise ValueError("budget_unreadable")

    try:
        parsed = json.loads(raw.decode("utf-8", "strict"), parse_constant=_reject_json_constant)
    except (UnicodeDecodeError, ValueError):
        raise ValueError("budget_unreadable") from None

    try:
        return validate_shared_budget(parsed)
    except ValueError:
        raise ValueError("budget_unreadable") from None


def validate_triggered_args(
    province: Province,
    *,
    dataset: str,
    period: str,
    handoff_id: str,
    max_requests: int,
    deadline_seconds: int,
    shared_budget_file: str,
    approval: str,
    revision: bool = False,
    no_settle_empty: bool = False,
) -> tuple[DatasetSpec | None, str | None]:
    """Local argument validation before acquiring any lock or browser connection."""
    if type(handoff_id) is not str or HANDOFF_ID_RE.fullmatch(handoff_id) is None:
        return None, "invalid_handoff_id"
    if type(approval) is not str or not approval.strip():
        return None, "approval_required"
    if not _positive_int(max_requests):
        return None, "invalid_max_requests"
    if not _positive_int(deadline_seconds):
        return None, "invalid_deadline_seconds"
    if deadline_seconds < province.policy.request_timeout_seconds + 5:
        return None, "deadline_too_short"
    if type(shared_budget_file) is not str or not shared_budget_file.strip():
        return None, "budget_unreadable"
    if type(period) is not str or PERIOD_RE.fullmatch(period) is None or ".." in period:
        return None, "invalid_period"
    if revision and no_settle_empty:
        return None, "revision_with_no_settle_empty"
    if type(dataset) is not str or DATASET_RE.fullmatch(dataset) is None:
        return None, "unknown_dataset"
    spec = province.datasets().get(dataset)
    if spec is None:
        return None, "unknown_dataset"
    if spec.status not in ALLOWED_SPEC_STATUSES:
        return None, "dataset_not_enabled"
    if (revision or no_settle_empty) and (
        bool(spec.scopes)
        or "pagination" in spec.request
        or spec.documents is not None
        or spec.period.get("kind") != "day"
    ):
        return None, "flag_unsupported_dataset"
    return spec, None


def scope_collection_status(
    ledger: Ledger,
    province_id: str,
    account_alias: str,
    spec: DatasetSpec,
    period: str,
    scope: str = "",
) -> str:
    """Classify one ``(spec, period, scope)`` as ``'collected'``, ``'failed'``, or ``'pending'``.

    Reuses the engine's ``task_identity`` and ``legacy_consumed_states`` rules
    so triggered runs match normal engine consumption checks.
    """
    row = ledger.task(spec.id, period, scope)
    if row is not None:
        if row["status"] in ("saved", "empty", "skipped"):
            return "collected"
        if row["status"] == "failed":
            return "failed"

    if "pagination" in spec.request:
        if row is None and not spec.scopes:
            done = ledger.legacy_periods().get(spec.id, {}).get(period)
            if done is not None and done[0] and not done[1]:
                return "collected"
        return "pending"

    identity = task_identity(province_id, account_alias, spec, period, scope)
    if legacy_consumed_states(ledger, identity):
        return "collected"

    consumed = (
        ledger.consumed(spec.id, period, scope)
        or ledger.consumed_identity(identity.key)
        or bool(identity.file_key and ledger.consumed_file(identity.file_key))
    )
    if consumed:
        has_good = (
            bool(identity.file_key and ledger.consumed_file(identity.file_key))
            or ledger.db.execute(
                "SELECT 1 FROM attempts WHERE dataset=? AND period=? AND scope=?"
                " AND kind IN ('collect','sample') AND outcome IN ('success','empty')"
                " AND id NOT IN (SELECT attempt_id FROM released_attempts) LIMIT 1",
                (spec.id, period, scope),
            ).fetchone() is not None
            or ledger.db.execute(
                "SELECT 1 FROM attempt_identities i JOIN attempts a ON a.id=i.attempt_id"
                " WHERE i.identity_key=? AND a.kind IN ('collect','sample')"
                " AND a.outcome IN ('success','empty')"
                " AND a.id NOT IN (SELECT attempt_id FROM released_attempts) LIMIT 1",
                (identity.key,),
            ).fetchone() is not None
        )
        return "collected" if has_good else "failed"

    return "pending"


def _read_optional_state_json(path: Path) -> tuple[bool, Any]:
    """Read an optional JSON file under ``state/`` (no symlinks, strict JSON).

    Returns ``(False, None)`` if absent; raises ``ValueError("state_unreadable")``
    if present but unreadable or invalid JSON.
    """
    if not os.path.lexists(path):
        return False, None
    fd = -1
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("state_unreadable")
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            raw = stream.read(MAX_STATE_JSON_BYTES + 1)
    except OSError:
        raise ValueError("state_unreadable") from None
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > MAX_STATE_JSON_BYTES:
        raise ValueError("state_unreadable")
    try:
        return True, json.loads(raw.decode("utf-8", "strict"), parse_constant=_reject_json_constant)
    except (UnicodeDecodeError, ValueError):
        raise ValueError("state_unreadable") from None


def _check_control_gate(state_dir: Path) -> str | None:
    present, raw = _read_optional_state_json(state_dir / "control.json")
    if not present:
        return None
    if type(raw) is not dict:
        return "state_unreadable"
    if "stop_all" in raw and type(raw["stop_all"]) is not bool:
        return "state_unreadable"
    if "paused" in raw and type(raw["paused"]) is not bool:
        return "state_unreadable"
    if raw.get("stop_all") is True:
        return "stop_all_requested"
    if raw.get("paused") is True:
        return "pmos_paused"
    return None


def _check_query_lapse_gate(state_dir: Path) -> str | None:
    present, raw = _read_optional_state_json(state_dir / "query_lapse.json")
    if not present or raw is None:
        return None
    return "query_lapse_pending"


def _check_dataset_holds_gate(state_dir: Path, dataset: str) -> str | None:
    present, holds = _read_optional_state_json(state_dir / "dataset_holds.json")
    if not present:
        return None
    if not isinstance(holds, (dict, list)):
        return "state_unreadable"
    if dataset in holds:
        return "dataset_held"
    return None


def check_triggered_gates(
    province: Province,
    spec: DatasetSpec,
    period: str,
    shared_budget_file: str,
    *,
    revision: bool = False,
) -> dict[str, Any]:
    """Run all pre-browser gates while ``.worker.lock`` is held."""
    instance = province.instance()
    state_dir = instance / "state"

    if os.path.lexists(state_dir / "block.json"):
        return {"allowed": False, "outcome": "refused", "reason": "pmos_blocked"}

    try:
        control_reason = _check_control_gate(state_dir)
        if control_reason is not None:
            return {"allowed": False, "outcome": "refused", "reason": control_reason}

        lapse_reason = _check_query_lapse_gate(state_dir)
        if lapse_reason is not None:
            return {"allowed": False, "outcome": "refused", "reason": lapse_reason}

        hold_reason = _check_dataset_holds_gate(state_dir, spec.id)
        if hold_reason is not None:
            return {"allowed": False, "outcome": "refused", "reason": hold_reason}
    except ValueError:
        return {"allowed": False, "outcome": "refused", "reason": "state_unreadable"}

    revision_previous: tuple[str, str | None] | None = None
    ledger = Ledger(instance / "ledger.sqlite3")
    try:
        blocker = ledger.dispatch_blocker()
        if blocker:
            return {
                "allowed": False,
                "outcome": "refused",
                "reason": clean_code(blocker) or "dispatch_blocked",
            }
        if ledger.unsettled():
            return {"allowed": False, "outcome": "refused", "reason": "unsettled_attempt"}

        handoff = ledger.handoff()
        if handoff is not None:
            account_alias = handoff["account_alias"]
            if spec.id not in handoff["scope"]:
                return {
                    "allowed": False,
                    "outcome": "refused",
                    "reason": "dataset_outside_handoff_scope",
                }
        else:
            account_alias = "offline-default"
            if spec.status != "enabled":
                return {
                    "allowed": False,
                    "outcome": "refused",
                    "reason": "dataset_not_enabled",
                }

        scopes = [key for key, _ in spec.scope_items()]
        statuses: list[str] = []
        for scope in scopes:
            try:
                statuses.append(scope_collection_status(ledger, province.id, account_alias, spec, period, scope))
            except PeriodError:
                return {"allowed": False, "outcome": "refused", "reason": "invalid_period"}

        if statuses and all(st == "collected" for st in statuses):
            if not revision:
                return {"allowed": False, "outcome": "already_collected", "reason": None}
            if len(scopes) != 1 or scopes[0] != "":
                return {"allowed": False, "outcome": "refused", "reason": "flag_unsupported_dataset"}
            row = ledger.task(spec.id, period, "")
            if row is None or row["status"] not in ("saved", "empty"):
                return {"allowed": False, "outcome": "refused", "reason": "revision_not_pmos_collected"}
            revision_previous = (str(row["status"]), row["reason"])
        elif not any(st == "pending" for st in statuses) and any(st == "failed" for st in statuses):
            return {"allowed": False, "outcome": "refused", "reason": "pmos_task_failed"}
    finally:
        ledger.close()

    try:
        budget = read_shared_budget(shared_budget_file)
    except ValueError:
        return {"allowed": False, "outcome": "refused", "reason": "budget_unreadable"}

    if compute_request_room(budget) <= 0:
        return {"allowed": False, "outcome": "partial_budget_cap", "reason": "budget_exhausted"}

    result: dict[str, Any] = {
        "allowed": True,
        "outcome": None,
        "reason": None,
        "account_alias": account_alias,
        "budget": budget,
    }
    if revision_previous is not None:
        result["revision_previous"] = revision_previous
    return result


def _latest_attempt_id(ledger: Ledger) -> int:
    row = ledger.db.execute("SELECT COALESCE(MAX(id), 0) FROM attempts").fetchone()
    return int(row[0]) if row else 0


def _count_sent_attempts_since(ledger: Ledger, after_id: int) -> int:
    row = ledger.db.execute(
        "SELECT COUNT(*) FROM attempts WHERE id > ? AND outcome != 'not_sent'",
        (after_id,),
    ).fetchone()
    return int(row[0]) if row else 0


def _safe_count_attempts(engine: Any, after_id: int | None) -> int:
    if engine is None or after_id is None:
        return 0
    ledger = getattr(engine, "ledger", None)
    if ledger is None:
        return 0
    try:
        return _count_sent_attempts_since(ledger, after_id)
    except Exception:
        return 0


def _settle_inflight_pending_attempts(engine: Any, before_attempt_id: int | None) -> int:
    """Settle any ``outcome='pending'`` attempts created during this run as ``unknown/interrupted``."""
    if engine is None or before_attempt_id is None:
        return 0
    ledger = getattr(engine, "ledger", None)
    if ledger is None:
        return 0
    rows = ledger.db.execute(
        "SELECT id FROM attempts WHERE id > ? AND outcome='pending' ORDER BY id",
        (before_attempt_id,),
    ).fetchall()
    settled = 0
    for row in rows:
        ledger.finish(int(row["id"]), "unknown", reason="interrupted")
        settled += 1
    return settled


class _StopController:
    """Coordinate first-signal graceful stop, in-flight grace timeout, and second-signal cancel."""

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        task: asyncio.Task[Any] | None,
        monotonic: Callable[[], float],
    ) -> None:
        self.loop = loop
        self.task = task
        self.monotonic = monotonic
        self.event = asyncio.Event()
        self.count = 0
        self.first_at: float | None = None
        self.items_collected = 0
        self._in_collect = False
        self._inflight = False
        self._cancelled = False
        self._grace_handle: asyncio.TimerHandle | None = None

    def set_in_collect(self, active: bool) -> None:
        self._in_collect = active
        if not active:
            self.set_inflight(False)

    def set_inflight(self, active: bool) -> None:
        self._inflight = active
        if active:
            if self.event.is_set():
                self._arm_grace_timer()
        else:
            self._disarm_grace_timer()

    def _arm_grace_timer(self) -> None:
        if self._grace_handle is not None or self._cancelled or self.task is None or self.task.done():
            return
        grace = max(0.0, float(TERM_INFLIGHT_GRACE_SECONDS))
        if self.first_at is not None:
            elapsed = max(0.0, float(self.monotonic()) - self.first_at)
            remaining = max(0.0, grace - elapsed)
        else:
            remaining = grace
        self._grace_handle = self.loop.call_later(remaining, self._cancel_task)

    def _disarm_grace_timer(self) -> None:
        if self._grace_handle is not None:
            self._grace_handle.cancel()
            self._grace_handle = None

    def _cancel_task(self) -> None:
        self._disarm_grace_timer()
        if self._cancelled:
            return
        self._cancelled = True
        if self.task is not None and not self.task.done():
            self.task.cancel()

    def on_signal(self, _sig: signal.Signals) -> None:
        self.count += 1
        if self.count == 1:
            self.first_at = float(self.monotonic())
            self.event.set()
            if not self._in_collect:
                # Before collect (attaching browser, session check, or pre-browser):
                # cancel immediately so attach/session does not hang; pre-browser sync
                # stages also check event.is_set() before attaching.
                self._cancel_task()
            elif self._inflight:
                # Request currently in flight: allow TERM_INFLIGHT_GRACE_SECONDS to settle.
                self._arm_grace_timer()
            # Else (between requests / waiting for spacing): setting self.event wakes
            # the spacing wait immediately without cancelling the task.
            return
        # Second (or subsequent) signal: cancel immediately without waiting for grace.
        self._cancel_task()

    def close(self) -> None:
        self._disarm_grace_timer()
        self._cancelled = True


def _blocked_payload(
    engine: Any,
    *,
    requests_used: int,
    items_collected: int,
    fallback_fault: Fault | None = None,
) -> dict[str, Any]:
    block = engine.state.blocked() if getattr(engine, "state", None) is not None else None
    raw_cat = block.get("category") if isinstance(block, dict) else None
    raw_reason = block.get("reason") if isinstance(block, dict) else None
    if raw_cat is None and fallback_fault is not None:
        raw_cat = fallback_fault.category
    if raw_reason is None and fallback_fault is not None:
        raw_reason = fallback_fault.code
    category = clean_code(raw_cat) or "local"
    reason = clean_code(raw_reason) or "collect_blocked"
    return {
        "outcome": "blocked",
        "requests_used": requests_used,
        "items_collected": items_collected,
        "block_category": category,
        "reason": reason,
    }


async def _check_session_and_block(engine: Any) -> Fault | None:
    """Run ``engine.check_session()`` and block the province on fault (without overwriting an active block)."""
    checker = getattr(engine, "check_session", None)
    if checker is None:
        return None
    fault = await checker()
    if fault is not None and engine.state.blocked() is None:
        engine.block(fault, decide(fault, "collect"))
    return fault


def _latest_unreleased_empty_attempt(
    ledger: Ledger,
    after_id: int,
    dataset: str,
    period: str,
    scope: str = "",
) -> int | None:
    row = ledger.db.execute(
        "SELECT id FROM attempts WHERE id > ? AND dataset=? AND period=? AND scope=?"
        " AND kind='collect' AND outcome='empty'"
        " AND id NOT IN (SELECT attempt_id FROM released_attempts)"
        " ORDER BY id DESC LIMIT 1",
        (after_id, dataset, period, scope),
    ).fetchone()
    return int(row["id"]) if row is not None else None


async def collect_triggered_item(
    engine: Engine,
    spec: DatasetSpec,
    period: str,
    *,
    max_requests: int,
    deadline_seconds: int,
    budget: dict[str, Any],
    sleep_fn: Callable[[float], Any] = asyncio.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    started_at: float | None = None,
    stop_event: asyncio.Event | None = None,
    stop_controller: _StopController | None = None,
    no_settle_empty: bool = False,
    handoff_id: str | None = None,
    revision: bool = False,
) -> dict[str, Any]:
    """Default collector: run ``engine.collect`` per pending scope within request/time caps.

    ``revision``: the period was released for ``--revision``. An empty answer is left unsettled
    (no ``empty_streaks``, no hold); ``run_triggered`` then restores the previous task state.
    """
    if stop_event is None and stop_controller is not None:
        stop_event = stop_controller.event
    start_ts = float(monotonic()) if started_at is None else float(started_at)
    cap = min(max_requests, compute_request_room(budget))
    request_timeout = float(engine.province.policy.request_timeout_seconds)
    before_id = _latest_attempt_id(engine.ledger)
    lane = spec.source.get("lane")
    items_collected = 0
    any_attempted = False

    pending_scopes: list[str] = []
    for scope, _values in spec.scope_items():
        status = scope_collection_status(engine.ledger, engine.province.id, engine.account_alias, spec, period, scope)
        if status == "pending":
            pending_scopes.append(scope)

    # Seed all pending scopes up front so any uncollected scope stays pending for the daemon worker.
    for scope in pending_scopes:
        engine.ledger.seed(spec.id, [period], scope)

    def _record_saved() -> None:
        nonlocal items_collected
        items_collected += 1
        if stop_controller is not None:
            stop_controller.items_collected = items_collected

    def _check_limits(extra_wait: float = 0.0) -> dict[str, Any] | None:
        used = _count_sent_attempts_since(engine.ledger, before_id)
        if stop_event is not None and stop_event.is_set():
            return {
                "outcome": "failed",
                "requests_used": used,
                "items_collected": items_collected,
                "reason": "interrupted",
            }
        if used >= cap:
            return {
                "outcome": "partial_budget_cap",
                "requests_used": used,
                "items_collected": items_collected,
                "reason": "request_cap",
            }
        elapsed = float(monotonic()) - start_ts
        if elapsed + extra_wait + request_timeout > float(deadline_seconds):
            return {
                "outcome": "partial_budget_cap",
                "requests_used": used,
                "items_collected": items_collected,
                "reason": "deadline_reached",
            }
        return None

    async def _wait_for_spacing(seconds: float) -> None:
        if stop_event is not None and sleep_fn is asyncio.sleep:
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=seconds)
            except asyncio.TimeoutError:
                pass
            return
        await sleep_fn(seconds)

    async def _prepare_request() -> dict[str, Any] | None:
        stopped = _check_limits()
        if stopped is not None:
            return stopped
        wait = engine.spacing_wait("collect", lane)
        if wait > 0:
            stopped = _check_limits(extra_wait=wait)
            if stopped is not None:
                return stopped
            await _wait_for_spacing(wait)
            stopped = _check_limits()
            if stopped is not None:
                return stopped
        return None

    async def _collect_once_with_retry(scope: str) -> tuple[Any, dict[str, Any] | None]:
        spacing_retries = 0
        while True:
            stopped = await _prepare_request()
            if stopped is not None:
                return None, stopped
            try:
                if stop_controller is not None:
                    stop_controller.set_inflight(True)
                try:
                    if no_settle_empty or revision:
                        result = await engine.collect(spec, period, scope, settle_empty=False)
                    else:
                        result = await engine.collect(spec, period, scope)
                finally:
                    if stop_controller is not None:
                        stop_controller.set_inflight(False)
            except Fault as fault:
                task = engine.ledger.task(spec.id, period, scope) or {
                    "dataset": spec.id,
                    "period": period,
                    "scope": scope,
                }
                action = engine.handle_collect_fault(fault, task)
                await _check_session_and_block(engine)
                used = _count_sent_attempts_since(engine.ledger, before_id)
                if engine.state.blocked() is not None:
                    return None, _blocked_payload(
                        engine,
                        requests_used=used,
                        items_collected=items_collected,
                        fallback_fault=fault,
                    )
                if action == "spacing":
                    spacing_retries += 1
                    if spacing_retries >= MAX_SPACING_RETRIES:
                        return None, {
                            "outcome": "failed",
                            "requests_used": used,
                            "items_collected": items_collected,
                            "reason": "spacing_not_elapsed",
                        }
                    continue
                return None, {
                    "outcome": "failed",
                    "requests_used": used,
                    "items_collected": items_collected,
                    "reason": clean_code(fault.code) or "collect_failed",
                }
            except Exception:
                engine.block_internal_error()
                used = _count_sent_attempts_since(engine.ledger, before_id)
                return None, _blocked_payload(
                    engine,
                    requests_used=used,
                    items_collected=items_collected,
                    fallback_fault=Fault("internal_error", "local"),
                )
            if result is not None:
                engine._query_answered(spec)
            return result, None

    for scope in pending_scopes:
        if "pagination" in spec.request:
            max_pages = int(spec.request["pagination"].get("max_pages", 500))
            for _ in range(max_pages + 1):
                result, terminal = await _collect_once_with_retry(scope)
                if terminal is not None:
                    return terminal
                if result is not None:
                    any_attempted = True
                row = engine.ledger.task(spec.id, period, scope)
                if row is None or row["status"] != "pending":
                    if row is not None and row["status"] == "saved":
                        _record_saved()
                    break
        else:
            attempt_before_call = _latest_attempt_id(engine.ledger)
            result, terminal = await _collect_once_with_retry(scope)
            if terminal is not None:
                return terminal
            if result is None:
                continue
            any_attempted = True
            if result.outcome.result == "saved":
                _record_saved()
            elif no_settle_empty:
                try:
                    empty_attempt_id = _latest_unreleased_empty_attempt(
                        engine.ledger, attempt_before_call, spec.id, period, scope
                    )
                    if empty_attempt_id is None:
                        raise ValueError("empty_attempt_missing")
                    engine.ledger.release_empty_attempt(
                        spec.id,
                        period,
                        empty_attempt_id,
                        handoff_id or "",
                        verify_pending=lambda: scope_collection_status(
                            engine.ledger, engine.province.id, engine.account_alias, spec, period, scope
                        ) == "pending",
                    )
                except Exception:
                    requests_used = _count_sent_attempts_since(engine.ledger, before_id)
                    return {
                        "outcome": "failed",
                        "requests_used": requests_used,
                        "items_collected": items_collected,
                        "reason": "empty_release_failed",
                    }
                requests_used = _count_sent_attempts_since(engine.ledger, before_id)
                return {
                    "outcome": "not_yet_published",
                    "requests_used": requests_used,
                    "items_collected": items_collected,
                }

    requests_used = _count_sent_attempts_since(engine.ledger, before_id)
    if not any_attempted and requests_used == 0 and items_collected == 0:
        outcome = "already_collected"
    else:
        outcome = "collected"
    return {
        "outcome": outcome,
        "requests_used": requests_used,
        "items_collected": items_collected,
    }


async def run_triggered(
    province: Province,
    *,
    dataset: str,
    period: str,
    handoff_id: str,
    max_requests: int,
    deadline_seconds: int,
    shared_budget_file: str,
    approval: str,
    revision: bool = False,
    no_settle_empty: bool = False,
    browser_fn: Callable[..., Any],
    engine_cls: Callable[..., Any] = Engine,
    collect_fn: Callable[..., Any] = collect_triggered_item,
    lock_fn: Callable[[Path], int] = acquire_worker_lock,
    gate_fn: Callable[..., dict[str, Any]] = check_triggered_gates,
    monotonic: Callable[[], float] = time.monotonic,
) -> tuple[dict[str, Any], int]:
    """Execute one triggered collection while preserving strict lock/browser ordering."""
    started_at = float(monotonic())
    spec, err = validate_triggered_args(
        province,
        dataset=dataset,
        period=period,
        handoff_id=handoff_id,
        max_requests=max_requests,
        deadline_seconds=deadline_seconds,
        shared_budget_file=shared_budget_file,
        approval=approval,
        revision=revision,
        no_settle_empty=no_settle_empty,
    )
    if err is not None or spec is None:
        result = build_result(handoff_id, "refused", 0, 0, reason=err or "invalid_arguments")
        return result, exit_code_for_outcome("refused")

    loop = asyncio.get_running_loop()
    current_task = asyncio.current_task()
    stop_ctrl = _StopController(loop, current_task, monotonic)
    installed_signals: list[signal.Signals] = []
    if current_task is not None:
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, stop_ctrl.on_signal, sig)
                installed_signals.append(sig)
            except (NotImplementedError, RuntimeError, ValueError):
                pass

    def _teardown_signals() -> None:
        stop_ctrl.close()
        for installed in list(installed_signals):
            try:
                loop.remove_signal_handler(installed)
            except (NotImplementedError, RuntimeError, ValueError):
                pass
        installed_signals.clear()

    instance = province.instance()
    lock_fd: int | None = None
    playwright = None
    engine: Any = None
    before_attempt_id: int | None = None
    revision_previous: tuple[str, str | None] | None = None
    revision_released = False
    revision_finalized = False

    def _finalize_revision_if_needed() -> bool:
        """Restore task ``(status, reason)`` if ``--revision`` released it and did not save a new artifact."""
        nonlocal revision_finalized
        if not revision_released or revision_finalized or revision_previous is None:
            return False
        revision_finalized = True
        ledger = getattr(engine, "ledger", None)
        if ledger is None:
            return False
        row = ledger.task(spec.id, period, "")
        if row is not None and row["status"] == "saved":
            return False
        prev_status, prev_reason = revision_previous
        ledger.restore_task_status(spec.id, period, prev_status, prev_reason)
        return True

    try:
        try:
            lock_fd = lock_fn(instance)
        except WorkerLockConflict:
            result = build_result(handoff_id, "refused", 0, 0, reason="lock_conflict")
            return result, exit_code_for_outcome("refused")

        if stop_ctrl.event.is_set():
            result = build_result(handoff_id, "failed", 0, 0, reason="interrupted")
            return result, exit_code_for_outcome("failed")

        try:
            if revision:
                gate = gate_fn(province, spec, period, shared_budget_file, revision=True)
            else:
                gate = gate_fn(province, spec, period, shared_budget_file)
        except asyncio.CancelledError:
            raise
        except Exception:
            result = build_result(handoff_id, "refused", 0, 0, reason="state_unreadable")
            return result, exit_code_for_outcome("refused")

        if not gate["allowed"]:
            outcome = gate["outcome"]
            result = build_result(handoff_id, outcome, 0, 0, reason=gate.get("reason"))
            return result, exit_code_for_outcome(outcome)

        if revision:
            revision_previous = gate.get("revision_previous")

        # Let any signal queued during synchronous gates run before attaching to the browser.
        await asyncio.sleep(0)
        if stop_ctrl.event.is_set():
            result = build_result(handoff_id, "failed", 0, 0, reason="interrupted")
            return result, exit_code_for_outcome("failed")

        try:
            playwright, transport, check_session, _ = await browser_fn(province)
        except AttachError as exc:
            reason = clean_code(str(exc)) or "attach_failed"
            result = build_result(handoff_id, "failed", 0, 0, reason=reason)
            return result, exit_code_for_outcome("failed")
        except asyncio.CancelledError:
            raise
        except Exception:
            result = build_result(handoff_id, "failed", 0, 0, reason="attach_failed")
            return result, exit_code_for_outcome("failed")

        engine = engine_cls(
            province,
            transport,
            check_session,
            account_alias=gate["account_alias"],
            lock_fd=lock_fd,
        )
        lock_fd = None  # Ownership transferred to engine.release().
        if getattr(engine, "ledger", None) is not None:
            before_attempt_id = _latest_attempt_id(engine.ledger)

        session_fault = await _check_session_and_block(engine)
        if session_fault is not None or (
            getattr(engine, "state", None) is not None and engine.state.blocked() is not None
        ):
            blocked = _blocked_payload(
                engine,
                requests_used=0,
                items_collected=0,
                fallback_fault=session_fault,
            )
            result = build_result(
                handoff_id,
                blocked["outcome"],
                blocked["requests_used"],
                blocked["items_collected"],
                block_category=blocked.get("block_category"),
                reason=blocked.get("reason"),
            )
            return result, exit_code_for_outcome(result["outcome"])

        if stop_ctrl.event.is_set():
            result = build_result(handoff_id, "failed", 0, 0, reason="interrupted")
            return result, exit_code_for_outcome("failed")

        if revision and revision_previous is not None:
            try:
                prev_status, prev_reason, _ = engine.ledger.release_for_revision(
                    spec.id,
                    period,
                    approval,
                    handoff_id,
                    verify_pending=lambda: scope_collection_status(
                        engine.ledger, engine.province.id, engine.account_alias, spec, period, ""
                    ) == "pending",
                )
                revision_previous = (prev_status, prev_reason)
            except Exception:
                result = build_result(handoff_id, "refused", 0, 0, reason="revision_release_failed")
                return result, exit_code_for_outcome("refused")
            revision_released = True

        stop_ctrl.set_in_collect(True)
        try:
            collect_kwargs: dict[str, Any] = {
                "max_requests": max_requests,
                "deadline_seconds": deadline_seconds,
                "budget": gate["budget"],
                "monotonic": monotonic,
                "started_at": started_at,
                "stop_event": stop_ctrl.event,
                "stop_controller": stop_ctrl,
            }
            if no_settle_empty:
                collect_kwargs["no_settle_empty"] = True
                collect_kwargs["handoff_id"] = handoff_id
            if revision_released:
                collect_kwargs["revision"] = True
            collected = await collect_fn(
                engine,
                spec,
                period,
                **collect_kwargs,
            )
        finally:
            stop_ctrl.set_in_collect(False)

        restored = _finalize_revision_if_needed()
        if restored and collected["outcome"] == "collected" and collected.get("items_collected", 0) == 0:
            result = build_result(
                handoff_id,
                "already_collected",
                collected.get("requests_used", 0),
                0,
                reason="revision_empty_kept_previous",
            )
            return result, exit_code_for_outcome("already_collected")

        result = build_result(
            handoff_id,
            collected["outcome"],
            collected.get("requests_used", 0),
            collected.get("items_collected", 0),
            block_category=collected.get("block_category"),
            reason=collected.get("reason"),
        )
        return result, exit_code_for_outcome(result["outcome"])
    except asyncio.CancelledError:
        _teardown_signals()
        items = stop_ctrl.items_collected
        try:
            _settle_inflight_pending_attempts(engine, before_attempt_id)
            _finalize_revision_if_needed()
        except Exception:
            used = _safe_count_attempts(engine, before_attempt_id)
            result = build_result(handoff_id, "failed", used, items, reason="settle_failed")
            return result, exit_code_for_outcome("failed")
        used = _safe_count_attempts(engine, before_attempt_id)
        result = build_result(handoff_id, "failed", used, items, reason="interrupted")
        return result, exit_code_for_outcome("failed")
    except Fault as fault:
        try:
            _finalize_revision_if_needed()
        except Exception:
            pass
        used = _safe_count_attempts(engine, before_attempt_id)
        reason = clean_code(fault.code) or "collect_failed"
        result = build_result(handoff_id, "failed", used, stop_ctrl.items_collected, reason=reason)
        return result, exit_code_for_outcome("failed")
    except Exception:
        try:
            _finalize_revision_if_needed()
        except Exception:
            pass
        used = _safe_count_attempts(engine, before_attempt_id)
        result = build_result(handoff_id, "failed", used, stop_ctrl.items_collected, reason="collect_failed")
        return result, exit_code_for_outcome("failed")
    finally:
        _teardown_signals()
        if revision_released and not revision_finalized:
            try:
                _finalize_revision_if_needed()
            except Exception:
                pass
        # Iron law: ALWAYS detach browser first (bounded), then release .worker.lock.
        try:
            if playwright is not None:
                try:
                    await asyncio.wait_for(
                        playwright.stop(),
                        timeout=float(BROWSER_STOP_TIMEOUT_SECONDS),
                    )
                except asyncio.TimeoutError:
                    pass
        finally:
            if engine is not None:
                engine.release()
            elif lock_fd is not None:
                os.close(lock_fd)
                lock_fd = None
