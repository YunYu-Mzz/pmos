"""Finite foreground sampling. No worker, seeding, retry, renewal or block clearance."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
import hashlib
import json
from pathlib import Path
import re
import signal
import sqlite3
import time
import uuid

from . import platform, production_recheck as rechecks
from .browser.observation import EvidenceLog, observation_owner, save_bytes, timestamp
from .browser.sampling import ComponentSampler, SampleGate, guard_browser
from .contracts import TaskIdentity, canonical, reject_secrets
from .engine import Engine, task_identity
from .faults import Fault
from .paging import apply
from .periods import validate
from .province_registry import NAVIGATION_KEY, SAMPLING_PROVINCES, registration
from .recon import _alarm, _background_paths, _telemetry_paths, _watch
from .sampling_decoders import SampleDecoder, load_decoder
from .spec import DatasetSpec, reviewed_component_timeout, scope_key
from .state import now_iso


@dataclass(frozen=True)
class Selection:
    spec: DatasetSpec
    period: str
    dimensions_key: str
    page: int | None
    scope: str
    request: dict
    identity: TaskIdentity


@dataclass(frozen=True)
class Plan:
    sha256: str
    selections: tuple[Selection, ...]
    dataset_paths: frozenset[str]


def load_plan(province, path, expected_sha256, account_alias):
    if not isinstance(account_alias, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", account_alias):
        raise ValueError("sampling_account_alias_invalid")
    path = Path(path)
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 1024 * 1024:
        raise ValueError("sampling_tasks_regular_bounded_file_required")
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected_sha256:
        raise ValueError("sampling_tasks_sha256_mismatch")
    try:
        value = json.loads(raw)
        reject_secrets(value)
    except (ValueError, UnicodeError):
        raise ValueError("sampling_tasks_invalid") from None
    if (not isinstance(value, dict) or set(value) != {"version", "tasks"} or type(value["version"]) is not int
            or value["version"] != 1 or not isinstance(value["tasks"], list) or not 1 <= len(value["tasks"]) <= 1000):
        raise ValueError("sampling_tasks_invalid")
    specs = province.datasets()
    gate_registration = registration(province.id)
    selections, seen = [], set()
    for task in value["tasks"]:
        if not isinstance(task, dict) or set(task) != {"dataset", "period", "dimensions", "page"}:
            raise ValueError("sampling_exact_identity_required")
        if not isinstance(task["dataset"], str) or task["dataset"] not in specs:
            raise ValueError("sampling_dataset_not_found")
        spec = specs[task["dataset"]]
        if (spec.status not in ("candidate", "sampled") or spec.request["transport"] != "component"
                or spec.keepalive or spec.documents is not None or spec.request.get("action") is not None
                or spec.request.get("capture", "response") != "response"
                or any(step.get("args", {}).get("pending") is True for step in spec.request.get("prepare", [])
                       if isinstance(step.get("args"), dict))):
            raise ValueError("sampling_spec_not_eligible")
        validate("day" if spec.period["kind"] == "snapshot" else spec.period["kind"], task["period"])
        dimensions = task["dimensions"]
        if not isinstance(dimensions, dict) or dimensions not in (spec.scopes or [{}]):
            raise ValueError("sampling_dimensions_not_declared")
        key, page = scope_key(dimensions), task["page"]
        pagination = spec.request.get("pagination")
        if pagination:
            if type(page) is not int or not 1 <= page <= pagination.get("max_pages", 500):
                raise ValueError("sampling_explicit_page_required")
        elif page is not None:
            raise ValueError("sampling_unpaged_requires_null_page")
        reviewed_component_timeout(spec.request)
        request = spec.build(task["period"], dimensions)
        if pagination:
            request = apply(request, pagination, page)
        request["existing_frame_only"] = True
        if gate_registration.sampling_navigation:
            request[NAVIGATION_KEY] = gate_registration.plan(spec)
            if request[NAVIGATION_KEY] is None:
                raise ValueError("province_navigation_plan_required:" + province.id)
        identity = task_identity(province.id, account_alias, spec, task["period"], key, page=page)
        if identity.key in seen:
            raise ValueError("sampling_duplicate_identity")
        seen.add(identity.key)
        scope = ".".join(part for part in (key, f"p{page}" if page is not None else "") if part)
        selections.append(Selection(spec, task["period"], key, page, scope, request, identity))
    dataset_paths = frozenset(spec.request["path"] for spec in specs.values() if spec.request.get("path"))
    return Plan(expected_sha256, tuple(selections), dataset_paths)


SCHEMA = """
CREATE TABLE IF NOT EXISTS sampling_sessions(
 id TEXT PRIMARY KEY, plan_sha256 TEXT NOT NULL, budget INTEGER NOT NULL CHECK(budget>0),
 charged INTEGER NOT NULL DEFAULT 0, approval TEXT NOT NULL, started REAL NOT NULL, outcome TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sampling_requests(
 session_id TEXT NOT NULL, sequence INTEGER NOT NULL, official_attempt_id INTEGER, charged INTEGER NOT NULL,
 outcome TEXT NOT NULL, http_status INTEGER, reason TEXT, PRIMARY KEY(session_id,sequence));
CREATE TABLE IF NOT EXISTS sampling_events(
 id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL, official_attempt_id INTEGER, event_json TEXT NOT NULL);
"""


class SamplingLog(EvidenceLog):
    """The same FULL-synchronous SQLite ledger records every accompanying request."""
    def __init__(self, engine, session_id, plan, budget, approval):
        super().__init__(engine.instance / "evidence/sample_requests.jsonl")
        self.ledger, self.session_id, self.attempt = engine.ledger, session_id, None
        self.ledger.db.executescript(SCHEMA)
        self.ledger._write(
            "INSERT INTO sampling_sessions(id,plan_sha256,budget,approval,started,outcome) VALUES(?,?,?,?,?,?)",
            (session_id, plan.sha256, budget, approval, time.time(), "running"),
        )

    def append(self, record):
        record = {"at": timestamp(), **record, "session_id": self.session_id, "official_attempt_id": self.attempt}
        db = self.ledger.db
        try:
            db.execute("BEGIN IMMEDIATE")
            event = record["event"]
            if event == "business_request":
                if self.attempt is None:
                    raise ValueError("sampling_request_outside_operation")
                charge = db.execute("UPDATE sampling_sessions SET charged=charged+1 WHERE id=? AND charged<budget",
                                    (self.session_id,))
                if charge.rowcount != 1:
                    raise ValueError("sampling_budget_accounting_mismatch")
                db.execute("INSERT INTO sampling_requests VALUES(?,?,?,?,?,?,?)",
                           (self.session_id, record["sequence"], self.attempt, 1, "pending", None, None))
            elif event in ("business_response", "business_aborted"):
                db.execute(
                    "INSERT INTO sampling_requests VALUES(?,?,?,?,?,?,?) ON CONFLICT(session_id,sequence) DO UPDATE "
                    "SET outcome=excluded.outcome,http_status=excluded.http_status,reason=excluded.reason",
                    (self.session_id, record["sequence"], self.attempt, 0, record["outcome"],
                     record.get("http_status"), record.get("reason")),
                )
            db.execute("INSERT INTO sampling_events(session_id,official_attempt_id,event_json) VALUES(?,?,?)",
                       (self.session_id, self.attempt, json.dumps(record, ensure_ascii=False, allow_nan=False)))
            db.execute("COMMIT")
        except (sqlite3.Error, ValueError):
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise ValueError("sampling_ledger_write_failed") from None
        super().append(record)

    def finish(self, outcome):
        self.ledger._write("UPDATE sampling_sessions SET outcome=? WHERE id=?", (outcome, self.session_id))


async def _cancel(task):
    if not task.done():
        task.cancel()
    await asyncio.gather(task, return_exceptions=True)


class SamplingTransport:
    """Engine starts an official attempt before preparation or any native page call."""
    def __init__(self, native, gate, log, stopped):
        self.native, self.gate, self.log, self.stopped = native, gate, log, stopped
        self.last_attempt = None

    async def send(self, request):
        gate = self.gate
        if gate.closed or self.stopped.is_set():
            raise Fault("sampling_not_admitted", "local", unsent=True)
        self.last_attempt = self.log.attempt = request["_pmos_attempt"]
        gate.begin_operation(request)

        async def receive():
            await self.native.invoke(request)
            await gate.ready.wait()

        sending = asyncio.create_task(receive())
        gate_stop = asyncio.create_task(gate.stopped.wait())
        user_stop = asyncio.create_task(self.stopped.wait())
        try:
            stages = gate.navigation_registration.preparation_stages(request) if gate.navigation_registration else 3
            done = await gate.wait_operation(sending, gate_stop, user_stop, preparation_stages=stages)
            if self.stopped.is_set():
                gate.interrupt()
            elif not done:
                gate.stop("sampling_operation_timeout", block=False)
            elif sending in done:
                await sending
            await asyncio.sleep(0)  # let callbacks already emitted by the page enter the gate
            await gate.wait_idle()
            if gate.blocked or gate.failed_request:
                raise gate.result_fault("sampling_gate_blocked")
            if gate.reply is not None:
                return gate.reply
            if self.stopped.is_set():
                raise Fault("sampling_interrupted", "network", unsent=not gate.target_sent)
            if gate.reason == "observation_budget_exhausted":
                raise Fault("sampling_budget_exhausted", "local", unsent=True)
            raise Fault(gate.reason or "sampling_target_response_missing", "network", unsent=not gate.target_sent)
        except (Exception, asyncio.CancelledError) as error:
            if not gate.closed and not gate.target_sent:
                # Fence any delayed page requests before draining or detaching.
                gate.stop("sampling_target_not_sent", block=False)
            elif not gate.blocked and gate.target_sent and not (gate.failed_request or gate.reply):
                gate.stop("observation_unknown_request")
            await gate.wait_idle()
            if isinstance(error, Fault):
                if not gate.target_sent and not error.unsent:
                    raise Fault(error.code, "local", unsent=True) from None
                raise
            if not gate.target_sent:
                raise Fault("sampling_target_not_sent", "local", unsent=True) from None
            raise Fault("sampling_operation_unknown", "network") from None
        finally:
            gate.passive = True
            await _cancel(sending)
            await _cancel(gate_stop)
            await _cancel(user_stop)
            self.log.attempt = None


def _review_pending(engine):
    table = engine.ledger.db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sampling_requests'"
    ).fetchone()
    request_pending = table and engine.ledger.db.execute(
        "SELECT 1 FROM sampling_requests WHERE outcome='pending' LIMIT 1"
    ).fetchone()
    if engine.ledger.unsettled() or request_pending:
        engine.state.block("sampling_unsettled_request", category="sampling", keepalive_allowed=False)
        raise ValueError("sampling_unsettled_requires_review")


async def _attach_or_stop(attach, province, stopped):
    attached = asyncio.create_task(attach(province))
    interrupt = asyncio.create_task(stopped.wait())
    try:
        done, _ = await asyncio.wait((attached, interrupt), return_when=asyncio.FIRST_COMPLETED)
        return await attached if attached in done else (None, None)
    finally:
        await _cancel(attached)
        await _cancel(interrupt)


def _save_result(engine, item, result, attempt, decoded_pages):
    parsed = result.parsed
    identity_key = item.identity.key
    receipt = engine.samples.store(item.spec.id, item.period, result.response.body, result.outcome.extension,
                                   scope=item.scope, official_attempt_id=attempt, identity_key=identity_key,
                                   acquisition="bounded_sampling", page=item.page)
    summary = parsed.summary()
    if decoded_pages is not None:
        summary["page_set"] = decoded_pages
    save_bytes(engine.instance / f"samples/parsed/attempt_{attempt}.json", canonical({
        "official_attempt_id": attempt, "identity_key": identity_key,
        "source_sha256": receipt["sha256"], "summary": summary, "rows": parsed.rows}) + b"\n")
    status = item.spec.status
    if status == "candidate" and result.outcome.result == "saved" and not parsed.empty:
        status = "sampled"
    lifecycle = {"dataset": item.spec.id, "status": status, "official_attempt_id": attempt,
                 "identity_key": identity_key, "sha256": receipt["sha256"]}
    note = {"at": now_iso(), "event": "sample_ok", "period": item.period, "page": item.page,
            "official_attempt_id": attempt, "identity_key": identity_key,
            "result": result.outcome.result, "sha256": receipt["sha256"], "coverage": "selected_page_only"}
    save_bytes(engine.instance / f"samples/lifecycle/attempt_{attempt}.json", canonical({
        **lifecycle, "note": note,
    }) + b"\n")
    return {**lifecycle, "period": item.period, "page": item.page, **summary}


async def run_session(province, plan, budget, approval, account_alias, *, attach, stopped=None,
                      record_intent, transport_factory=ComponentSampler, gate_factory=SampleGate,
                      browser_guard=guard_browser, decoder_module=None, install_signals=True):
    if province.id not in SAMPLING_PROVINCES:
        raise ValueError("sampling_province_not_allowed")
    gate_registration = registration(province.id)
    profile = json.loads((province.directory / "province.json").read_text(encoding="utf-8"))
    release = profile.get("release")
    if not isinstance(release, dict) or release.get("mode") != "sampling":
        raise ValueError("sampling_release_mode_required")
    if not isinstance(approval, str) or not approval.strip():
        raise ValueError("approval_required")
    if type(budget) is not int or not 0 < budget < 2**63:
        raise ValueError("sampling_positive_budget_required")
    if not plan.selections or any(item.identity.province != province.id or item.identity.account_alias != account_alias
                                  for item in plan.selections):
        raise ValueError("sampling_identity_context_mismatch")
    instance = province.instance().resolve()
    profiles_root = province.directory.parent.resolve()
    release_root = profiles_root.parent
    packaged = any((release_root / name).exists() for name in ("RELEASE.json", "SHA256SUMS"))
    if instance.is_relative_to(profiles_root) or (packaged and instance.is_relative_to(release_root)):
        raise ValueError("sampling_instance_inside_release")
    stopped = stopped if stopped is not None else asyncio.Event()
    loop, installed = asyncio.get_running_loop(), []
    engine = driver = gate = log = None
    completed, reason, session_id = [], None, uuid.uuid4().hex
    with observation_owner(instance):
        try:
            if install_signals:
                for signum in (signal.SIGINT, signal.SIGTERM):
                    loop.add_signal_handler(signum, stopped.set)
                    installed.append(signum)
            decoder = SampleDecoder(decoder_module or load_decoder(province.id), plan.selections,
                                    period_bound=lambda: gate is not None and gate.period_bound)
            for item in plan.selections:
                decoder.validate_contract(item)
            background = _background_paths(province)
            telemetry = _telemetry_paths(province)
            auxiliary = platform.NATIVE_BACKGROUND_PATHS | platform.GATE_AUTH_PATHS | SampleGate.TELEMETRY_PATHS
            if any(item.request["path"] in auxiliary or item.request["path"] in background or item.request["path"] in telemetry
                   for item in plan.selections):
                raise ValueError("sampling_target_is_auxiliary")
            record_intent()
            engine = Engine(province, None, instance=instance, decode_response=decoder.decode, account_alias=account_alias)
            try:
                engine.acquire()
            except RuntimeError:
                raise ValueError("sampling_instance_worker_owned") from None
            _review_pending(engine)
            owner = engine.ledger.db.execute("SELECT province,account_alias FROM migration_owner").fetchone()
            if owner and tuple(owner) != (province.id, account_alias):
                raise ValueError("ledger_province_account_mismatch")
            blocker = engine.ledger.dispatch_blocker()
            if blocker:
                raise ValueError(blocker)
            for item in plan.selections:
                if (engine.ledger.consumed_identity(item.identity.key)
                        or engine.ledger.consumed(item.spec.id, item.period, item.scope)):
                    raise ValueError("sampling_identity_already_consumed")
            log = SamplingLog(engine, session_id, plan, budget, approval)
            if stopped.is_set():
                reason = "sampling_interrupted"
            else:
                driver, page = await _attach_or_stop(attach, province, stopped)
            if driver is not None:
                gate = gate_factory(page, province.origin, instance, max_business_requests=budget,
                                    interval=province.policy.response_interval_seconds,
                                    request_timeout=province.policy.request_timeout_seconds,
                                    background_paths=background, telemetry_paths=telemetry,
                                    dataset_paths=plan.dataset_paths, log=log, passive=True)
                native = transport_factory(page, province, gate)
                if gate_registration.sampling_navigation:
                    gate.configure_navigation(engine, stopped)
                    native.select_frame = gate_registration.select_frame(page, province, gate)
                transport = SamplingTransport(native, gate, log, stopped)
                engine.transport = transport
                # The per-request gate owns the interval in this session; keep the Engine caps.
                prior_end = engine.ledger.last_response_end()
                if prior_end:
                    gate.last_end = gate.clock() - max(0, time.time() - prior_end)
                engine.policy = replace(province.policy, response_interval_seconds=0, lane_intervals={})
                async with browser_guard(page, gate), gate:
                    watch = asyncio.create_task(_watch(page, province, gate))
                    try:
                        for item in plan.selections:
                            await asyncio.wait_for(_alarm(page, province, gate), gate.timeout)
                            if gate.closed or stopped.is_set():
                                break
                            if engine.spacing_wait("sample") > 0:
                                reason = "sampling_policy_wait_required"
                                break
                            gate.select_menu({"id": item.identity.key, "path": []})
                            decoder.select(item)
                            request = {**item.request,
                                       "_pmos_period_matcher": rechecks.period_matcher(gate_registration, item.spec, item.period,
                                                                                  item.spec.scope_values(item.dimensions_key)),
                                       "_pmos_main_timeout": reviewed_component_timeout(item.spec.request),
                                       "_pmos_main_json": item.spec.response.get("kind", "json") == "json"}
                            result = await engine.request("sample", request, item.spec.response,
                                                          dataset=item.spec.id, period=item.period, scope=item.scope,
                                                          identity=item.identity)
                            await asyncio.wait_for(_alarm(page, province, gate), gate.timeout)
                            if gate.blocked:
                                raise Fault("sampling_gate_blocked", "unknown")
                            completed.append(_save_result(engine, item, result, transport.last_attempt, decoder.aggregate))
                    except (Fault, asyncio.CancelledError) as fault:
                        reason = "sampling_interrupted" if isinstance(fault, asyncio.CancelledError) else fault.code
                        if (isinstance(fault, Fault) and not fault.unsent
                                and fault.category in ("auth", "permission", "rate_limit", "network", "unknown")):
                            gate.stop(fault.code)
                    except Exception:
                        reason = "sampling_local_failure"
                        gate.stop(reason)
                    finally:
                        watch.cancel()
                        await asyncio.gather(watch, return_exceptions=True)
                reason = (gate.reason if gate.blocked or reason in (None, "sampling_budget_exhausted")
                          else reason)
                if stopped.is_set() and not gate.blocked:
                    reason = "sampling_interrupted"
            completed_all = len(completed) == len(plan.selections)
            if reason is None and not completed_all:
                reason = "sampling_interrupted"
            if log:
                log.finish(reason or "completed")
            return {"ok": completed_all and reason in (None, "observation_budget_exhausted"),
                    "reason": reason, "session_id": session_id, "completed_all": completed_all,
                    "completed": completed, "requested": len(plan.selections), "requests": gate.summary() if gate else {}}
        finally:
            try:
                if driver is not None:
                    await driver.stop()  # Disconnect this driver; leave the owner browser open.
            finally:
                if engine is not None:
                    engine.release()
                for signum in installed:
                    loop.remove_signal_handler(signum)
