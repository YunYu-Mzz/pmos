"""Run explicitly approved fixed-day candidates without seeding production tasks."""
from __future__ import annotations

import asyncio
from contextlib import closing
from dataclasses import dataclass, replace
import hashlib
import json
import re
from types import SimpleNamespace
from urllib.parse import urlsplit
import uuid

from . import periods, platform, production_recheck as rechecks
from .archive import Archive
from .browser.observation import ensure_unblocked, province_owner
from .browser.sampling import ComponentSampler, guard_browser
from .contracts import TaskIdentity, canonical
from .engine import task_identity
from .faults import DriverLost, Fault
from .ledger import Ledger, validate_ledger_path
from .production import BrowserGuardRequestGone, ProductionGate, ProductionTransport, _decode, pending_requests
from .production_accounting import ProductionLog, pacing_wait
from .production_handoff import ensure_receipt
from .production_quarantine import _stopped_worker
from .province_registry import NAVIGATION_KEY, registration
from .recon import _alarm, _background_paths, _telemetry_paths
from .sampling import _attach_or_stop
from .sampling_decoders import load_decoder
from .spec import DatasetSpec, reviewed_component_timeout
from .state import StateStore, now_iso
from .validate import Response, evaluate

LIMIT = "candidate_request_budget_exhausted"
INSPECT_NAVIGATION = "inspect_navigation"
SCHEMA = """
CREATE TABLE IF NOT EXISTS production_candidate_runs(
    run TEXT PRIMARY KEY, receipt_json TEXT NOT NULL, receipt_sha256 TEXT NOT NULL,
    finished_at REAL, result_json TEXT)
"""


@dataclass(frozen=True)
class Candidate:
    spec: DatasetSpec
    period: str
    identity: TaskIdentity
    request: dict

    def receipt(self):
        return {"dataset": self.spec.id, "period": self.period, "identity_key": self.identity.key,
                "spec_sha256": hashlib.sha256(canonical(self.spec.to_json())).hexdigest()}


def _plan(province, ledger, handoff, names, specs, auxiliary):
    if (not names or any(not isinstance(name, str) or not name.isidentifier() for name in names)
            or len(set(names)) != len(names)):
        raise ValueError("candidate_run_datasets_invalid")
    rules = registration(province.id)
    reserved = set(handoff["scope"]) | ledger.retired_datasets()
    planned = []
    for name in names:
        spec = specs.get(name)
        if (spec is None or spec.status != "candidate" or name in reserved or spec.scopes or spec.documents is not None
                or spec.request.get("transport") != "component" or spec.request.get("capture", "response") != "response"
                or "pagination" in spec.request or spec.response.get("kind", "json") != "json"
                or any(step.get("args", {}).get("pending") is True for step in spec.request.get("prepare", [])
                       if isinstance(step.get("args"), dict))):
            raise ValueError("candidate_run_requires_unscoped_json_component:" + name)
        period = spec.period.get("start")
        if (spec.period["kind"] != "day" or not isinstance(period, str) or spec.period.get("end") != period
                or periods.parse("day", period).isoformat() != period or period > periods.today().isoformat()):
            raise ValueError("candidate_run_requires_one_fixed_day:" + name)
        contract = spec.source.get("decoder_contract")
        if not isinstance(contract, dict) or not contract or contract.get("shape") == "unreviewed":
            raise ValueError("production_decoder_contract_required")
        navigation = rules.plan(spec)
        matcher = rechecks.period_matcher(rules, spec, period, {})
        request = spec.build(period)
        path = request["path"]
        if (not navigation or not matcher or path in auxiliary or not re.fullmatch(r"/(?!/)[^?#\\\s]*", path)
                or any(key.startswith(("_pmos_", "_production_")) for key in request)):
            raise ValueError("candidate_run_requires_bound_target:" + name)
        identity = replace(task_identity(province.id, handoff["account_alias"], spec, period), operation="candidate_query")
        planned.append(Candidate(spec, period, identity, {**request, NAVIGATION_KEY: navigation,
            "_pmos_period_matcher": matcher, "_pmos_main_json": True,
            "_pmos_main_timeout": reviewed_component_timeout(spec.request)}))
    return planned


def _consumed(ledger, identity):
    return ledger.db.execute(
        "SELECT a.id FROM attempt_identities i JOIN attempts a ON a.id=i.attempt_id "
        "WHERE i.identity_key=? AND a.kind='candidate' AND a.outcome!='not_sent' ORDER BY a.id DESC LIMIT 1",
        (identity.key,)).fetchone()


def authorize_attempt(ledger, handoff, dataset, period, run, identity):
    """Called by Ledger.begin inside the transaction that reserves the target."""
    row = (ledger.db.execute("SELECT receipt_json,receipt_sha256 FROM production_candidate_runs "
                             "WHERE run=? AND finished_at IS NULL", (run,)).fetchone()
           if ledger._table_exists("production_candidate_runs") else None)
    if (row is None or identity is None or handoff is None or identity.operation != "candidate_query"
            or (identity.province, identity.account_alias) != (handoff["province"], handoff["account_alias"])
            or dataset in handoff["scope"] or dataset in ledger.retired_datasets()
            or hashlib.sha256(row["receipt_json"].encode()).hexdigest() != row["receipt_sha256"]):
        raise ValueError("candidate_run_attempt_not_authorized")
    receipt = json.loads(row["receipt_json"])
    if (receipt.get("mode") == INSPECT_NAVIGATION or receipt["handoff_receipt_sha256"] != handoff["receipt_sha256"]
            or (dataset, period, identity.key) not in
            {(item["dataset"], item["period"], item["identity_key"]) for item in receipt["targets"]}):
        raise ValueError("candidate_run_attempt_not_authorized")
    if _consumed(ledger, identity):
        raise ValueError("candidate_identity_already_consumed")


class CandidateGate(ProductionGate):
    """Share the production wire gate and count every allowed HTTP route once."""

    def __init__(self, *args, max_requests, **kwargs):
        super().__init__(*args, **kwargs)
        self.max_requests, self.reserved = max_requests, 0
        self.candidate_response = None

    def _budget_available(self):
        if self.reserved < self.max_requests:
            return True
        self.stop(LIMIT, block=False)
        return False

    def _reserve(self, category, method, path, **fields):
        self.record("candidate_request_reserved", request_number=self.reserved + 1,
                    category=category, method=method, path=path, **fields)
        self.reserved += 1

    def _admit_business(self):
        return super()._admit_business() and self._budget_available()

    def record(self, event, **fields):
        if event == "business_request":
            # There is no await between business admission, journal and forward.
            self._reserve("business", fields["method"], fields["path"], sequence=fields["sequence"])
        super().record(event, **fields)

    def _category(self, request):
        category = super()._category(request)
        if urlsplit(request.url).path in self.dataset_paths:
            return "business"  # Data paths never go through the auxiliary branch.
        return category

    async def handle(self, route):
        request = route.request
        parsed = urlsplit(request.url)
        if f"{parsed.scheme}://{parsed.netloc}" != self.origin or self._worker(request) or request.frame.page != self.page:
            return await self._abort_route(route)
        category = self._category(request)
        if category == "business":
            return await super().handle(route)

        task = asyncio.current_task()
        self._handlers.add(task)
        try:
            self._seen[request] = (category, dict(self.menu))
            if (category == "telemetry" or self.closed or self.user_stop.is_set()
                    or self.engine.state.control().get("stop_all") or self.engine.state.blocked()
                    or self.engine.ledger.dispatch_blocker() or not self._budget_available()):
                return await self._abort_route(route)
            try:
                self._reserve(category, request.method, parsed.path)
            except ValueError:
                return await self._abort_route(route)
            self._count(category, self.menu)
            try:
                async with asyncio.timeout(self.timeout):
                    await route.continue_()
                    response = await request.response()
                # Drain headers before teardown, including for the final slot.
                if response is not None and response.status in (401, 403, 412, 429):
                    self.stop(f"observation_http_{response.status}", source="request_handler")
                if not self.inflight:
                    self._budget_available()
            except (Exception, asyncio.CancelledError):
                self.stop("observation_unknown_request", source="request_handler")
        finally:
            self._handlers.discard(task)

    def _business_response_recorded(self, request, response, payload):
        if request is self.target and response.status == 200 and not self.blocked:
            self.candidate_response = Response(response.status, response.headers.get("content-type", ""), payload)
        super()._business_response_recorded(request, response, payload)

    def _business_finished(self, request, outcome, observed):
        super()._business_finished(request, outcome, observed)
        self._budget_available()


async def _one(gate, transport, archive, decoder, item, digest):
    ledger = gate.engine.ledger
    if prior := _consumed(ledger, item.identity):
        return {"dataset": item.spec.id, "period": item.period, "outcome": "already_consumed", "attempt": prior[0]}
    attempt = ledger.begin("candidate", item.spec.id, item.period, gate.log.run, identity=item.identity)
    gate.candidate_response = None
    summary = original = reason = http = business = None
    extension = ".bin"
    gone = False
    try:
        response = await transport.send({**item.request, "_pmos_attempt": attempt})
        verdict = evaluate(item.spec.response, response)
        http, business = response.status, verdict.business_status
        if not gate.period_bound:
            raise Fault("candidate_run_period_not_bound", "site_data")
        summary = _decode(decoder, item.spec, item.period, None, response.body, period_bound=True, scope={}).summary()
        extension = verdict.extension
        outcome = "empty" if verdict.result == "empty" else "success"
    except Fault as fault:
        gone = isinstance(fault, BrowserGuardRequestGone)
        reason = fault.code
        http, business = fault.http_status or http, fault.business_status or business
        if fault.category in ("auth", "permission", "rate_limit"):
            gate.stop(reason)
        outcome = ("not_sent" if fault.unsent and not gate.target_sent else
                   "unknown" if fault.category == "network" else "failed")
    except DriverLost:
        reason, outcome = "driver_lost", "unknown"
    response = gate.candidate_response
    if response is not None and response.body:
        try:
            original = archive.store(item.spec.id, item.period, response.body, extension, scope=f"attempt_{attempt}",
                                     acquisition="production_candidate", run=gate.log.run, official_attempt_id=attempt,
                                     identity_key=item.identity.key, receipt_sha256=digest, http_status=response.status,
                                     outcome=outcome, reason=reason)
        except (OSError, ValueError):
            gate.stop("observation_evidence_write_failed")
            raise
    if outcome == "not_sent":
        ledger.not_sent(attempt, reason)
    else:
        ledger.finish(attempt, outcome, reason=reason, http_status=http or (response and response.status), business_status=business)
    if gone:
        gate.note_guard_request_gone(attempt)
    return {"dataset": item.spec.id, "period": item.period, "attempt": attempt, "outcome": outcome,
            "reason": reason, "original": original, "summary": summary}


async def _collect(engine, log, planned, max_requests, paths, background, telemetry, attach, stopped, decoder, guard, digest):
    driver, page = await _attach_or_stop(attach, engine.province, stopped)
    if driver is None:
        return {"requests_reserved": 0, "items": [], "reason": "production_interrupted"}
    try:
        gate = CandidateGate(page, engine, log, stopped, max_requests=max_requests, dataset_paths=paths,
                             background_paths=background, telemetry_paths=telemetry)
        native = ComponentSampler(page, engine.province, gate)
        native.select_frame = gate.navigation_registration.select_frame(page, engine.province, gate)
        transport = ProductionTransport(native, gate)
        archive = Archive(engine.instance / "candidates" / log.run / "original", engine.province.id)
        items, reason = [], None
        async with guard(page, gate, all_redirects=True), gate:
            for item in planned:
                if (delay := pacing_wait(engine.ledger, engine.policy)) > 0 and not gate.closed and not stopped.is_set():
                    wakes = [asyncio.create_task(event.wait()) for event in (gate.stopped, stopped)]
                    try:
                        await asyncio.wait(wakes, timeout=delay, return_when=asyncio.FIRST_COMPLETED)
                    finally:
                        for task in wakes:
                            task.cancel()
                        await asyncio.gather(*wakes, return_exceptions=True)
                if stopped.is_set() or engine.state.control().get("stop_all"):
                    reason = "production_interrupted"
                    break
                if gate.closed or engine.state.blocked() or not gate._budget_available():
                    break
                await _alarm(page, engine.province, gate)
                if gate.closed or not gate._budget_available() or (reason := engine.ledger.dispatch_blocker()):
                    break
                result = await _one(gate, transport, archive, decoder, item, digest)
                items.append(result)
                if result.get("reason"):
                    reason = result["reason"]
                    break
            if gate.reserved == gate.max_requests and not gate.closed:
                gate.stop(LIMIT, block=False)
        return {"requests_reserved": gate.reserved, "items": items,
                "reason": gate.reason or reason, "block": engine.state.blocked()}
    finally:
        await driver.stop()


async def run_candidates(province, names, max_requests, approval, *, attach, stopped, record,
                         decoder=None, guard=guard_browser, inspect_navigation=False, require_ready_portal=False,
                         attachment_rows=None, attachment_click=None, directory_evidence=False):
    rules = registration(province.id)
    if not rules.production_candidate_runs:
        raise ValueError("production_candidate_runs_not_registered")
    if not isinstance(approval, str) or not approval.strip():
        raise ValueError("approval_required")
    if type(max_requests) is not int or max_requests <= 0:
        raise ValueError("candidate_run_requires_positive_request_budget")
    if directory_evidence:
        from .production_directory_evidence import run_directory_evidence

        if not rules.production_directory_evidence:
            raise ValueError("candidate_directory_evidence_not_registered")
        if inspect_navigation or attachment_rows is not None or attachment_click is not None:
            raise ValueError("candidate_directory_evidence_mode_conflict")
        return await run_directory_evidence(province, rules, names, max_requests, approval, attach=attach,
                                            stopped=stopped, require_ready_portal=require_ready_portal)
    if require_ready_portal and not inspect_navigation:
        raise ValueError("candidate_ready_portal_requires_inspect_navigation")
    if attachment_click is not None and (not inspect_navigation or attachment_rows is None):
        raise ValueError("candidate_attachment_click_requires_controls")
    if attachment_rows is not None:
        if not inspect_navigation:
            raise ValueError("candidate_attachment_controls_requires_inspect_navigation")
        if (not isinstance(attachment_rows, (list, tuple)) or not 1 <= len(attachment_rows) <= 5
                or any(type(row) is not int or not 0 <= row < 1000 for row in attachment_rows)
                or len(set(attachment_rows)) != len(attachment_rows)):
            raise ValueError("candidate_attachment_control_rows_invalid")
        if len(names) != 1 or not isinstance(names[0], str) or names[0] not in rules.production_directory_files:
            raise ValueError("candidate_attachment_controls_dataset_not_registered")
        if attachment_click is not None and (type(attachment_click) is not int or attachment_click not in attachment_rows):
            raise ValueError("candidate_attachment_click_row_not_inspected")
    if inspect_navigation and max_requests > 150:
        raise ValueError("candidate_navigation_budget_above_150")
    instance = province.instance().resolve()
    path = instance / "ledger.sqlite3"
    if not path.is_file() or path.is_symlink():
        raise ValueError("production_handoff_required")
    validate_ledger_path(path)
    with province_owner(province.id, create=False), _stopped_worker(instance), closing(Ledger(path)) as ledger:
        handoff = ensure_receipt(ledger, province)
        state = StateStore(instance / "state")
        ensure_unblocked(instance)
        if state.control().get("stop_all"):
            raise ValueError("stop_all_requested")
        if ledger.unsettled() or pending_requests(ledger):
            raise ValueError("production_unsettled_requires_review")
        if blocker := ledger.dispatch_blocker():
            raise ValueError(blocker)
        background, telemetry = _background_paths(province), _telemetry_paths(province)
        auxiliary = platform.NATIVE_BACKGROUND_PATHS | platform.GATE_AUTH_PATHS | ProductionGate.TELEMETRY_PATHS
        specs = province.datasets()
        paths = frozenset(spec.request["path"] for spec in specs.values() if spec.request.get("path"))
        if inspect_navigation:
            from .production_navigation_inspection import inspect_menus, plan_inspection

            plans, script = plan_inspection(province, rules, names, specs, attachment_rows=attachment_rows,
                                            attachment_click=attachment_click, approval=approval)
            scope = {"mode": INSPECT_NAVIGATION, "script_sha256": hashlib.sha256(script.encode()).hexdigest(),
                     "targets": [plan.receipt() for plan in plans]}
            if require_ready_portal:
                scope["require_ready_portal"] = True
        else:
            planned = _plan(province, ledger, handoff, names, specs, auxiliary | set(background) | set(telemetry))
            module = decoder or load_decoder(province.id)
            scope = {"targets": [item.receipt() for item in planned]}
        run = uuid.uuid4().hex
        receipt = canonical({"at": now_iso(), "province": province.id, "account_alias": handoff["account_alias"],
            "run": run, "handoff_receipt_sha256": handoff["receipt_sha256"], "approval": approval,
            "max_requests": max_requests, **scope})
        digest = hashlib.sha256(receipt).hexdigest()
        record()
        ledger.db.execute(SCHEMA)
        ledger._write("INSERT INTO production_candidate_runs(run,receipt_json,receipt_sha256) VALUES(?,?,?)",
                      (run, receipt.decode(), digest))
        engine = SimpleNamespace(province=province, instance=instance, state=state, ledger=ledger,
                                 policy=province.policy, clock=ledger.clock)
        log = ProductionLog(ledger, run)
        if inspect_navigation:
            result = await inspect_menus(engine, log, plans, script, max_requests, paths,
                                         background, telemetry, attach, stopped, require_ready_portal=require_ready_portal)
        else:
            result = await _collect(engine, log, planned, max_requests, paths, background, telemetry,
                                    attach, stopped, module, guard, digest)
        report = {"run": run, "receipt_sha256": digest, "max_requests": max_requests, **result}
        ledger._write("UPDATE production_candidate_runs SET finished_at=?,result_json=? WHERE run=?",
                      (ledger.clock(), canonical(report).decode(), run))
        return report
