"""Registered-province production wiring for the existing Engine, handoff and browser gate."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, closing
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import sys
import time
import uuid
from urllib.parse import urlsplit
from weakref import WeakKeyDictionary, WeakSet

from . import directory_file as files, directory_scan as directories
from . import paging, periods, platform, production_ownership as ownership, production_recheck as rechecks
from . import production_directory_empty as directory_empty
from . import production_directory_recollect as directory_recollect
from . import production_directory_snapshot as directory_snapshot
from . import production_early_recheck as early, production_reopen as reopen
from . import production_option_retry as option_retry
from . import production_unsent_retry as unsent_retry
from .archive import Archive
from .browser import directory_file as file_browser
from .browser.disclosure_navigation import LEAF_FAILURES, NEW_DIRECTORY_COLUMN
from .browser.entry_remount import (CANCELLED_BY_NAVIGATION, ENTRY_DRAIN_ABORT, ENTRY_DRAIN_TIMEOUT,
                                   STATIC_ASSETS_SLOW, EntryRemount)
from .browser.inspection import ARM_JS, DISARM_JS
from .browser.option_list_mount import OPTION_LIST_MOUNT_JS
from .browser.observation import save_bytes
from .browser.pinned_page_trace import PinnedPageTrace
from .browser.production_component import LEGACY_COMPONENT_FACTS, PINNED_PREPARE, ProductionComponent, preparation_facts
from .browser.sampling import GUARD_REQUEST_GONE, ComponentSampler, SampleGate, guard_browser
from .contracts import ParsedDirectoryEmpty, canonical
from .engine import Engine, Result, collection_page_scope
from .faults import DriverLost, Fault, decide, driver_gone
from .ledger import (CONSUMED_IDENTITY, LEGACY_DEFAULT_UNSENT_PAUSED, OPTION_LIST_EMPTY, OPTION_NOT_LISTED,
                     OPTION_NOT_LISTED_RETRY, Ledger)
from .pacing import HOUR
from .production_accounting import (
    AUTH_RECOLLECT_CATEGORIES, OPTION_LIST_DEFERRALS, OPTION_SCOPE_HOLDS,
    REQUEST_AFTER_ATTEMPT, ProductionLog,
    _unique_json_fields, completed_option_list, dated_option_list, last_response_end, option_list_reason,
    option_list_source_fields, option_list_source_reference, option_list_values, pacing_wait, request_metrics,
    retry_state, scoped_option_binding, settled_empty_option_list, unsent_target_evidence, witnessed_option_list,
    witnessed_option_list_source,
)
from .production_handoff import _read_only, ensure_receipt, validate_scope
from .production_option_lists import MULTI_OPTION_LIST_SOURCES, MultiOptionLists, dated_option_lists, missing_options
from .production_originals import decoder_original_sha, read_attempt_original
from .recon import _alarm, _background_paths, _telemetry_paths
from .sampling import _attach_or_stop, _cancel
from .province_registry import (NAVIGATION_KEY, OPTION_CONTROL_CHANGED, OPTION_LIST_EMPTY_FAULT, OPTION_NOT_LISTED_FAULT,
                                PRODUCTION_PROVINCES,
                                QUERY_HOOK_UNAVAILABLE, REQUEST_OUTSIDE_SCOPE, registration)
from .sampling_decoders import decoder_contract, load_decoder
from .spec import reviewed_component_timeout
from .state import CODE as STATE_CODE, StateError, StateStore, cursor_matches
from .validate import Response, classify_envelope, decoded_outcome, evaluate

# Only browser-confirmed terminal network failures with no HTTP headers are
# refundable. A cancelled wait or missing body after headers is still unknown.
NO_HTTP_FAILURES = {
    "net::ERR_CONNECTION_REFUSED", "net::ERR_CONNECTION_TIMED_OUT",
    "net::ERR_TIMED_OUT", "net::ERR_CONNECTION_CLOSED", "net::ERR_CONNECTION_RESET",
    "net::ERR_EMPTY_RESPONSE", "net::ERR_NAME_NOT_RESOLVED", "net::ERR_ADDRESS_UNREACHABLE",
    "net::ERR_SSL_PROTOCOL_ERROR", "net::ERR_SSL_VERSION_OR_CIPHER_MISMATCH",
    "net::ERR_NETWORK_CHANGED", "net::ERR_INTERNET_DISCONNECTED", "net::ERR_CONNECTION_FAILED",
}
DATASET_HELD = "production_dataset_held"
DEFERRED = {"production_site_unavailable", "production_pacing_wait", DATASET_HELD,
            "handoff_request_budget_exhausted", "stop_all_requested", "production_interrupted",
            option_retry.NOT_DUE, option_retry.UNPROVED, directory_snapshot.EXPIRED}
TARGET_NOT_SENT = "production_target_not_sent"
EMPTY_RESPONSE = "observation_business_json_invalid"
# GATE-93: after its one automatic retry the worker waits in-process as long as
# the unit's RestartSec used to (300 s), instead of exiting: each exit spent one
# of the unit's three starts per six hours (2026-11-30 19:03 start-limit-hit).
EMPTY_RESPONSE_RETRY_PAUSE_SECONDS = 300
LEGACY_DEFAULT_REMOUNT = "production_legacy_default_remount"
LEGACY_PREPARATION_FAILURES = frozenset({"component_ambiguous", "page_busy_timeout", "prepare_step_timeout", "prepare_wait_timeout"})
LEGACY_DEFAULT_UNSENT_DEFERRED = "production_legacy_default_unsent_deferred"
LEGACY_DEFAULT_RETRY_STATE = "production_legacy_default_unsent_retries"
LEGACY_DEFAULT_UNSENT_LIMIT = 3
DIRECTORY_PAGE_UNPROVEN = "production_directory_page_request_unproven"
GUARD_REQUEST_GONE_LIMIT = "sampling_browser_guard_request_gone_limit"
FOREIGN_DATASET_NOT_SENT = "production_foreign_dataset_not_sent"
PREPARATION_RECHECK_UNSENT = "preparation_recheck_unsent"
ANNUAL_START = date(2026, 1, 1)
DECODER_QUARANTINES_PER_HOUR = 5
DECODER_QUARANTINES = """
CREATE TABLE IF NOT EXISTS production_decoder_quarantines(
    attempt_id INTEGER PRIMARY KEY REFERENCES attempts(id), source_sha256 TEXT NOT NULL)
"""


class DecoderQuarantined(Fault):
    """The response is durable and the decoder failure has already been acted on."""


class ConsumedWithOriginal(Fault):
    """Dispatch refused and the affected dataset held for review."""


class BrowserGuardRequestGone(Fault):
    """A terminal browser request ended this operation, without a second send."""

    def __init__(self, attempt, *, unsent=False):
        super().__init__(GUARD_REQUEST_GONE, "local", unsent=unsent)
        self.attempt = attempt


class EntryDrainTimeout(Fault):
    def __init__(self):
        super().__init__(ENTRY_DRAIN_TIMEOUT, "local", unsent=True)


class _ProvenNavigationCancellation(Exception):
    pass


class NavigationRequestCancelled(Fault):
    def __init__(self, attempt, target_sent):
        super().__init__(CANCELLED_BY_NAVIGATION, "local")
        self.attempt, self.target_sent = attempt, target_sent


class OptionListDeferred(Fault):
    """A proved dated list for an operation whose target was never sent."""

    def __init__(self, code, reason, wire, target_path, payload, *, lists=(), mount=None, refresh=False, positive=False):
        super().__init__(code, "local", unsent=True)
        self.reason = reason
        self.wire, self.target_path, self.payload = wire, target_path, payload
        self.lists, self.mount = lists, mount
        self.refresh, self.positive = refresh, positive
        self.deferred = False


@dataclass(eq=False, frozen=True)
class ReportMount:
    frame: object
    epoch: str
    view: str
    menu_sha256: str
    generation: str

    def fields(self):
        return {"mount_generation": self.generation, "menu_sha256": self.menu_sha256}


@dataclass(frozen=True)
class OptionListSource:
    dataset: str
    attempt: int
    sequence: int
    mount: ReportMount
    fields: dict
    payload: bytes
    start: int
    ticket: str | None = None
    empty: bool = False


@dataclass(frozen=True)
class DirectoryConfiguration:
    request: object | None
    sequence: int
    mount: ReportMount | None
    body_sha256: str
    request_model_sha256: str | None = None
    completed: bool = False
    response_sha256: str | None = None
    attempt: int | None = None
    run: str | None = None
    navigation: str | None = None
    match_index: int | None = None
    rows: int | None = None
    document: tuple[str, str] | None = None


@dataclass
class PinnedPreparation:
    started: float = field(default_factory=time.monotonic)
    stage: str = "navigation"
    stage_started: float | None = None
    configuration_bridge_returned: bool = False
    ownership_begin_called: bool = False
    ownership_begin_accepted: bool = False
    ownership_begin_rejection: str | None = None

    def detail(self, code, mount_ready, browser):
        now = time.monotonic()
        browser = preparation_facts(browser)
        facts = {"mount_ready": mount_ready, "model_checked": False, "menu_matches_view": False,
                 "loading_mask_visible": None, **browser}
        for key in ("configuration_bridge_returned", "ownership_begin_called", "ownership_begin_accepted"):
            facts[key] = getattr(self, key) or browser.get(key, False)
        return {**facts,
                "preparation_stage": self.stage, "preparation_code": code,
                "preparation_elapsed_ms": int((now - self.started) * 1000),
                "preparation_stage_elapsed_ms": int((now - (self.stage_started or self.started)) * 1000),
                "ownership_begin_rejection": self.ownership_begin_rejection or browser.get("ownership_begin_rejection")}


@dataclass
class PinnedDirectory:
    expected_pager: dict | None = None
    configurations: dict = field(default_factory=dict)
    armed: DirectoryConfiguration | None = None
    dispatched: bool = False
    navigation: str | None = None
    preparation: PinnedPreparation = field(default_factory=PinnedPreparation)
    page_trace: PinnedPageTrace | None = None
    page_request: object | None = None
    page_body_sha256: str | None = None
    native_mount: str | None = None
    native_click: str | None = None
    configuration_trace: PinnedPageTrace | None = None
    configuration_changed: bool = False


@dataclass(frozen=True)
class PinnedContinuation:
    series: tuple[str, int | None]
    next_page: int
    previous_attempt: int
    rule: ownership.Rule
    configuration: DirectoryConfiguration


@dataclass
class LegacyDefaultRemountTrace:
    attempt: int
    planned_paths: frozenset[str]
    entry_max_seconds: int | None = None
    ended: float | None = None
    preparation_stage: str | None = None
    preparation_fault: Fault | None = None
    unplanned_requests: int = 0
    path_prefixes: set[str] = field(default_factory=set)
    first_unplanned_ms: int | None = None
    pending_scripts: WeakKeyDictionary = field(default_factory=WeakKeyDictionary)
    pending_at_failure: dict | None = None

    @property
    def preparing(self):
        return self.preparation_stage not in (None, "component_call", "target_start")

    def observe(self, path, now):
        if self.ended is None or path in self.planned_paths:
            return
        self.unplanned_requests += 1
        if self.first_unplanned_ms is None:
            self.first_unplanned_ms = max(0, int((now - self.ended) * 1000))
        # Retain at most the service and controller. Drop the endpoint and
        # anything resembling an ID, an encoded value or a free-form path.
        segments = path.split("/", 3)[1:]
        prefix = []
        if segments and re.fullmatch(r"px-[a-z-]{1,60}", segments[0]):
            prefix.append(segments[0])
            if len(segments) == 3 and re.fullmatch(r"[A-Za-z][A-Za-z_-]{0,63}", segments[1]):
                prefix.append(segments[1])
        self.path_prefixes.add("/" + "/".join([*prefix, "…"]))

    def script_started(self, request):
        path = urlsplit(request.url).path
        prefix = []
        # Keep directory names only. Stop at encoded values, parameters,
        # or names that could be opaque IDs. Never retain the filename.
        for part in path.split("/")[1:-1][:2]:
            if not re.fullmatch(r"[A-Za-z][A-Za-z_-]{0,63}", part):
                break
            prefix.append(part)
        self.pending_scripts[request] = "/" + "/".join([*prefix, "…"])

    def pending_static_facts(self):
        if self.pending_at_failure is not None:
            return self.pending_at_failure
        return {"pending_static_scripts": len(self.pending_scripts),
                "pending_static_path_prefixes": sorted(set(self.pending_scripts.values()))}

    def snapshot_pending_scripts(self):
        if self.entry_max_seconds is not None and self.pending_at_failure is None:
            self.pending_at_failure = self.pending_static_facts()


def _same_target_body(selected, incoming):
    first, second = ownership.wire_body(selected), ownership.wire_body(incoming)
    return first == second and (first is not None or (selected.post_data is None and incoming.post_data is None))


def _dataset_held(state, dataset, *, list_refresh=False):
    hold = (state.read("dataset_holds", {}) or {}).get(dataset)
    return hold is not None and (list_refresh or hold.get("source") == "operator")


def _option_list_refresh_paused(state, dataset):
    control = state.control()
    return (control.get("paused") or control.get("stop_all")
            or _dataset_held(state, dataset, list_refresh=True) or state.blocked())


def _pager_state(value):
    if (isinstance(value, dict) and value.keys() == {"page", "size"}
            and all(type(n) is int and 0 < n < 2**53 for n in value.values())):
        return dict(value)
    return None


def annual_periods(spec, day=None):
    kind = spec.period["kind"]
    return [label for label in spec.periods_to_collect(on=day) if periods.parse(kind, label) >= ANNUAL_START]


class ProductionGate(SampleGate):
    # GATE-63 binds continued pages to the native query with PinnedPageTrace.
    directory_page_continuation = "native_page_trace_v1"

    navigation_event_prefix = "production"

    def __init__(self, page, engine, log, stopped, *, dataset_paths, background_paths, telemetry_paths):
        super().__init__(page, engine.province.origin, engine.instance, max_business_requests=sys.maxsize,
                         interval=engine.policy.response_interval_seconds,
                         request_timeout=engine.policy.request_timeout_seconds, log=log,
                         background_paths=background_paths, telemetry_paths=telemetry_paths,
                         dataset_paths=dataset_paths)
        self.configure_navigation(engine, stopped)
        self._seen = WeakKeyDictionary()
        self._headers = WeakSet()
        self._business_attempts = {}
        self._option_list_routes = WeakKeyDictionary()
        self._option_list_mounts = {}
        self.option_list_sequences = set()
        self.attempt = None
        self.lane = None
        self.recheck_source_attempt = None
        self.settled_recollection = None
        self.file_paths = frozenset()
        self.file_capture = self.file_cdp = None
        self.entry_remount = self.entry_remount_cdp = None
        self.legacy_default_remount = None
        self.entry_draining = False
        self._background_requests = WeakSet()
        self._entry_wire_requests = WeakKeyDictionary()
        self._entry_cancellation = None
        self.entry_cancelled_target = False
        self.entry_document_seen = False
        self.target_start_timeout_pending = False
        self.browser_guard_redirects = 0
        self.guard_request_gone_pending = False
        self.empty_response_retry_pending = False
        self._guard_entry_unsent = False
        self._guard_entry_document = False
        self._started_business_count = self.counts["business"]
        self.option_list = self.option_list_response = self.option_list_log_start = None
        self.option_list_retry = False
        self._retry_option_list_response = None
        self._option_list_source = self.option_list_reuse = None
        self.multi_option_lists = MultiOptionLists(self)
        self._report_mount = self._query_binding = None
        self._watching_frames = False
        self._frame_changes = 0
        self.ownership_reply = None
        self._pinned_continuation = None
        self.end_query_hook()
        prior_end = last_response_end(engine.ledger)
        if prior_end:
            self.last_end = self.clock() - max(0, engine.clock() - prior_end)

    @property
    def awaiting_target_reopen(self):
        return (self.closed and not self.blocked and
                (self.target_start_timeout_pending and self.reason in (TARGET_NOT_SENT, ownership.PENDING, STATIC_ASSETS_SLOW,
                                                                      CANCELLED_BY_NAVIGATION)
                 or self.guard_request_gone_pending and self.reason == GUARD_REQUEST_GONE
                 or self.empty_response_retry_pending and self.reason == EMPTY_RESPONSE))

    def reopen_for_operation(self):
        if self.awaiting_target_reopen:
            self.closed, self.reason = False, None
            self.stopped.clear()
            self.target_start_timeout_pending = self.guard_request_gone_pending = False
            self.empty_response_retry_pending = False

    def browser_guard_request_gone(self, request_attempt, **evidence):
        if request_attempt is not None and request_attempt == self.attempt:
            if not self.closed:
                self._guard_entry_unsent = "entry_route_category" in evidence
                self._guard_entry_document = evidence.get("entry_document") is True
            self.stop(GUARD_REQUEST_GONE, block=False, source="browser_guard")
            event = GUARD_REQUEST_GONE
        else:
            event = "sampling_browser_guard_cleanup_error"
        try:
            self.record(event, request_attempt=request_attempt, **evidence)
        except ValueError:
            pass  # record() already applied the evidence-write protection.

    def note_guard_request_gone(self, attempt):
        # Count failed attempts, even if several callbacks failed together.
        # Keeping the clock and facts in the ledger also covers worker restarts.
        now = self.engine.ledger.clock()
        count, = self.engine.ledger.db.execute("SELECT COUNT(*) FROM attempts WHERE outcome IN ('failed','not_sent') AND reason=? "
                                               "AND finished_at>? AND finished_at<=?",
                                               (GUARD_REQUEST_GONE, now - HOUR, now)).fetchone()
        limit = self.navigation_registration.production_guard_request_gone_limit
        if count > limit:
            self.stop(GUARD_REQUEST_GONE_LIMIT, source="browser_guard")
        self.record("production_browser_guard_request_gone_count", attempt=attempt, failures_last_hour=count, limit=limit)

    def browser_guard_entry_idle(self):
        # ObserveGate increments this after durable admission, before
        # forwarding. A finished or refunded business request still counts.
        return not (self.target_sent or self.file_capture is not None or self.blocked or self.failed_request
                    or self.counts["business"] != self._started_business_count
                    or not self._guard_business_drained())

    def browser_guard_entry_static_idle(self, *, redirect_refusal=False):
        # Dropping an expired static pause neither reopens the attempt nor
        # settles a business request. During failRequest, exclude its own
        # refusal lock from the check, while preserving any other refusal.
        return not (self.closed or self.blocked or self.refusal or self.target_sent or self.file_capture is not None
                    or self.failed_request or self.browser_guard_redirects > int(redirect_refusal) or self.user_stop.is_set()
                    or not self._guard_business_drained())

    def browser_guard_entry_settling(self, remount):
        # Let the admitted request settle independently of a failed allow on
        # the valid reload document. This can never qualify as zero sends.
        if (self.target_sent or self.file_capture is not None or self.blocked or self.error or self.failed_request
                or self.inflight != 1 or self.counts["business"] != self._started_business_count + 1):
            return False
        return any(watch is remount and not proof.invalidated and request in self._active
                   for request, (watch, proof) in self._entry_wire_requests.items())

    def guard_entry_unsent(self):
        return self._guard_entry_unsent and self.browser_guard_entry_idle()

    def _guard_business_drained(self):
        try:
            return not (self.error is not None or self.inflight or pending_requests(self.engine.ledger)
                        or self.engine.state.blocked())
        except (OSError, ValueError, sqlite3.Error):
            return False

    def guard_request_gone_drained(self):
        drained = self._guard_business_drained()
        if not drained:
            self.stop("observation_unknown_request", source="browser_guard")
        return drained

    @property
    def awaiting_file_reopen(self):
        return self.guard_request_gone_pending and self.awaiting_target_reopen

    def _block(self, reason):
        category = {
            **AUTH_RECOLLECT_CATEGORIES,
            "observation_http_429": "rate_limit", "observation_rate_limited": "rate_limit",
            "observation_business_denied": "permission", "observation_logout": "auth", "observation_captcha": "auth",
        }.get(reason, "unknown")
        status = reason.removeprefix("observation_http_") if reason.startswith("observation_http_") else None
        target = {}
        if reason in AUTH_RECOLLECT_CATEGORIES:
            # Record explicit absence as well, so a new idle or navigation stop
            # cannot match a historical query by its timestamp.
            target = {"attempt": None}
            if (self.file_capture is None and self.attempt is not None and self.stage is None and self.target_sent
                    and not (self.operation and directories.REQUEST_KEY in self.operation[1])):
                target = {"attempt": self.attempt, "request_run": self.log.run, "request_sequence": self.target_sequence}
        self.engine.state.block(reason, category=category, keepalive_allowed=False,
                                http_status=int(status) if status else None, **target)

    def _response_event(self, response):
        self._headers.add(response.request)
        if (self.stage == "entry" and response.request.resource_type == "document"
                and response.request.frame == self.page.main_frame):
            self.entry_document_seen = True
        super()._response_event(response)

    def _request_event(self, request):
        trace = self.legacy_default_remount
        if (trace is not None and trace.entry_max_seconds is not None and trace.attempt == self.attempt
                and not self.entry_draining and request.resource_type == "script" and request.method == "GET"
                and self._category(request) == "static" and getattr(request.frame, "page", None) == self.page):
            trace.script_started(request)
        if (self.navigation_registration.production_entry_drain_seconds is not None
                and self._category(request) == "background" and getattr(request.frame, "page", None) == self.page):
            self._background_requests.add(request)
        super()._request_event(request)

    def _request_finished(self, request):
        self._background_requests.discard(request)
        if self.legacy_default_remount is not None:
            self.legacy_default_remount.pending_scripts.pop(request, None)

    def _request_failed_event(self, request):
        self._request_finished(request)
        super()._request_failed_event(request)

    def begin_entry_drain(self, *, preserve_attempt=False):
        self.entry_draining = True
        if not preserve_attempt:
            self.log.attempt = None
        for task in tuple(self._waiting_business.values()):
            task.cancel()  # No slot was charged. A queued route cannot cross the entry boundary.

    async def _wait_entry_drain(self):
        timeout = self.navigation_registration.production_entry_drain_seconds
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            if self.user_stop.is_set() or self.engine.state.control().get("stop_all"):
                raise Fault("production_interrupted", "local", unsent=True)
            if self.closed or self.engine.state.blocked():
                raise self.result_fault("province_blocked")
            pending = pending_requests(self.engine.ledger)
            background = len(self._background_requests) + len(self._background_notices)
            if not (self.inflight or pending or background or self._waiting_business):
                return
            left = deadline - loop.time()
            if left <= 0:
                self.record(ENTRY_DRAIN_TIMEOUT, attempt=self.attempt, pending_business=pending,
                            inflight_business=self.inflight, background=background, timeout_seconds=timeout)
                # A native navigator can enter this stage after earlier page
                # work. Never certify an already charged attempt as unsent.
                if self.target_sent or self.engine.ledger.db.execute(
                        "SELECT 1 FROM production_requests WHERE attempt_id=? AND charged=1 LIMIT 1", (self.attempt,)).fetchone():
                    raise Fault(ENTRY_DRAIN_TIMEOUT, "unknown")
                raise EntryDrainTimeout()
            await asyncio.sleep(min(left, .05))

    def uses_query_hook(self, request):
        return request is not None and request is self._query_request

    @property
    def response_pinned(self):
        return self._pinned is not None

    @property
    def requires_configuration_column(self):
        return bool(self._pinned and (self._ownership_rule.configuration_column or self.empty_directory_home))

    @property
    def empty_directory_home(self):
        return bool(self._pinned and self._ownership_rule.empty_listing and self._pinned.expected_pager is None)

    @property
    def member_directory(self):
        return bool(self._pinned and self._ownership_rule.member_record_key)

    @property
    def native_directory_action(self):
        return self.empty_directory_home or self.member_directory

    @property
    def empty_directory_configuration_changed(self):
        return self.empty_directory_home and self._pinned.configuration_changed

    async def trace_native_configuration(self, request):
        pinned = self._pinned
        frame = self.page.main_frame
        if (not self.native_directory_action or pinned.navigation is None or pinned.configuration_trace is not None
                or request is not self._query_request or self.stage != "leaf" or self.closed
                or not self.navigation_registration.same_route(frame.url, request["frame"], self.origin)):
            raise Fault(QUERY_HOOK_UNAVAILABLE, "local", unsent=True)
        trace = pinned.configuration_trace = PinnedPageTrace(
            self.page, frame, self.origin + self._ownership_rule.configuration_path, "POST", pinned.navigation,
            marker="pmosDirectoryLeaf_" + pinned.navigation)
        await self._start_pinned_trace(trace)
        return trace.marker

    async def read_native_mount(self, phase, expected=None):
        request, pinned = self._query_request, self._pinned
        trace = pinned.configuration_trace
        plan = request[NAVIGATION_KEY]
        binding = plan["binding"]
        config = self._ownership_config
        frame = trace.frame if trace else config.mount.frame if self.member_directory and config and config.mount else None
        if (frame is None or (phase != "cleanup" and trace and not trace.ready) or frame.is_detached() or frame is not self.page.main_frame
                or not self.navigation_registration.same_route(frame.url, request["frame"], self.origin)):
            return None
        argument = {"phase": phase, "expected": expected, "marker": pinned.native_click,
                    "plan": {"run": pinned.navigation, "origin": self.origin, "documentPath": binding["documentPath"],
                             "route": binding["route"], "component": binding["component"], "queryText": binding["queryText"],
                             "menuSha256": plan["menu_sha256"], "sizes": [request["args"][2]], "formalEmpty": True,
                             **({"formalMember": True, "member": True, "page": request["args"][1],
                                 "memberAnchorSha256": self._ownership_rule.response_sha256} if self.member_directory else {})}}
        try:
            async with asyncio.timeout(min(3, self.timeout)):
                return await frame.evaluate(directory_empty.PROBE, argument)
        except Exception as error:
            if driver_gone(error):
                raise
            return None

    async def _pin_native_configuration_mount(self, pinned):
        # Fix the Vue owner before the configuration can be applied. A later
        # component with the same menu ID is not the source of this reply.
        try:
            async with asyncio.timeout(min(1, self.timeout)):
                while self._pinned is pinned and self.stage == "leaf" and not (self.closed or self.refusal):
                    mount = await self.read_native_mount("configuration")
                    if isinstance(mount, str) and directory_empty.MOUNT.fullmatch(mount):
                        if await pinned.configuration_trace.same_document():
                            pinned.native_mount = mount
                            return True
                        return False
                    await asyncio.sleep(.05)
        except Exception:
            pass  # Without an owner, refuse this configuration before sending.
        return False

    def _native_model(self, value, *, page=1, after=False):
        rule = self._ownership_rule
        return directory_empty.model(value, self._pinned.native_mount, rule.query_model_sha256,
                                     self._query_request["args"][2], page=page,
                                     member_sha256=rule.response_sha256 if self.member_directory else None, after=after)

    async def native_directory_ready(self, frame):
        pinned = self._pinned
        config = pinned.configurations.get(frame) or self._ownership_config
        if (pinned.native_mount is None or config is None or not config.completed or config.navigation != pinned.navigation
                or config.run != self.log.run or frame.is_detached() or frame is not self.page.main_frame
                or not (pinned.configuration_trace and frame == pinned.configuration_trace.frame and config.attempt == self.attempt
                        or self.member_directory and config.mount is self._report_mount and config.mount and frame == config.mount.frame)):
            return None
        proof = await self.read_native_mount("ready", pinned.native_mount)
        page = proof.get("page") if self.member_directory and isinstance(proof, dict) else 1
        if type(page) is int and page in (1, self._query_request["args"][1] - 1):
            return self._native_model(proof, page=page)

    async def invoke_native_directory(self, frame, request):
        proof = await self.native_directory_ready(frame)
        pinned = self._pinned
        mount = self._query_mount
        if (proof is None or mount is None or proof["mount"] != mount.view or self.closed or self.refusal
                or not (config := self._pinned_configuration(mount)) or self.operation is not None):
            raise Fault(QUERY_HOOK_UNAVAILABLE, "local")
        self.expect(frame, request)
        token = uuid.uuid4().hex
        pinned.native_click = "pmosDirectoryQuery_" + token
        pinned.page_trace = PinnedPageTrace(self.page, frame, self.origin + request["path"], request["method"], token,
                                          marker=pinned.native_click)
        await self._start_pinned_trace(pinned.page_trace)
        if (pinned.page_trace.frame_id, pinned.page_trace.loader_id) != config.document:
            raise Fault(QUERY_HOOK_UNAVAILABLE, "local")
        value = {"mount": mount.view, "generation": mount.generation, "model_sha256": proof["model_sha256"],
                 "configuration_sequence": config.sequence,
                 "pager": {"page": request["args"][1], "size": proof["size"]}}
        pinned.preparation.configuration_bridge_returned = pinned.preparation.ownership_begin_called = True
        if (self.closed or self.refusal or not self._directory_query_hook("ownership_begin", value, mount, begin=pinned.preparation)
                or await self.read_native_mount("click", pinned.native_mount) is not True):
            raise Fault(QUERY_HOOK_UNAVAILABLE, "local")

    def pinned_preparation_stage(self, stage):
        if self._pinned:
            self._pinned.preparation.stage = stage
            self._pinned.preparation.stage_started = time.monotonic()

    async def trace_pinned_page(self, frame):
        pinned = self._pinned
        if pinned is None or pinned.expected_pager is None:
            return
        request = self._query_request
        if self._query_token is None or self.operation != (frame, request):
            raise Fault(QUERY_HOOK_UNAVAILABLE, "local")
        pinned.page_trace = PinnedPageTrace(self.page, frame, self.origin + request["path"],
                                            request["method"], self._query_token)
        await self._start_pinned_trace(pinned.page_trace)

    async def _start_pinned_trace(self, trace):
        try:
            async with asyncio.timeout(min(3, self.timeout)):
                await trace.start()
        except Exception:
            raise Fault(QUERY_HOOK_UNAVAILABLE, "local") from None

    def query_report_ready(self, frame, request, epoch, view, pager):
        """The registered navigator has checked the selected menu and frame."""
        if not self.uses_query_hook(request) or self.closed or self.attempt is None:
            return
        before = self._query_mount
        self._query_mount = self._bind_report_mount(frame, epoch, view, request[NAVIGATION_KEY]["menu_sha256"])
        self._query_pager = _pager_state(pager)
        if self._pinned:
            if before is not self._query_mount:
                current = self._ownership_config
                if not self.requires_configuration_column or current is None or current.mount is not self._query_mount:
                    self._ownership_config = None
                    if self.requires_configuration_column and current is not None:
                        # A continuation is only valid on the original mount.
                        self._pinned.navigation = None
            config = self._pinned.configurations.get(frame)
            self._pinned.configurations.clear()
            if config is not None and (config.completed or self.requires_configuration_column):
                self._ownership_config = replace(config, mount=self._query_mount)

    def _bind_report_mount(self, frame, epoch, view, menu_sha):
        mount = self._report_mount
        if mount is None or (mount.frame, mount.epoch, mount.view, mount.menu_sha256) != (frame, epoch, view, menu_sha):
            mount = self._report_mount = ReportMount(frame, epoch, view, menu_sha, uuid.uuid4().hex)
            self._option_list_source = self.option_list_reuse = None
        return mount

    @property
    def _list_mount(self):
        return self._query_mount or self._unhooked_list_mount

    def _watch_frames(self):
        if not self._watching_frames:
            self.page.on("framenavigated", self._invalidate_query_frame)
            self.page.on("framedetached", self._invalidate_query_frame)
            self._watching_frames = True

    def _invalidate_query_frame(self, frame):
        self._frame_changes += 1
        if self._pinned:
            if frame == self.page.main_frame:
                self._pinned.configurations.clear()
            else:
                self._pinned.configurations.pop(frame, None)
        if (continuation := self._pinned_continuation) and frame in (
                self.page.main_frame, continuation.configuration.mount.frame):
            self._pinned_continuation = None
        mount = self.multi_option_lists.mount
        if mount and frame in (self.page.main_frame, mount.frame):
            self.multi_option_lists.invalidate()
        if self._report_mount and frame in (self.page.main_frame, self._report_mount.frame):
            armed = self._query_mount is not None and self.operation is not None
            if self.requires_configuration_column and (self._query_mount is not None or self._ownership_config is not None):
                self._pinned.navigation = None
            self._report_mount = self._query_mount = self._option_list_source = None
            self._unhooked_list_mount = self.option_list_reuse = None
            if self._pinned:
                self._ownership_config = None
            if armed and not self.target_sent:
                self.stop(ownership.PENDING if self.requires_configuration_column else TARGET_NOT_SENT, block=False)

    @asynccontextmanager
    async def navigation(self, stage, request):
        self._pinned_continuation = None
        self.multi_option_lists.invalidate()
        if stage == "leaf" and self.multi_option_lists.configs:
            # Start watching before the menu click can issue a list request.
            self._watch_frames()
        if self._option_list_source is not None and self._option_list_source.empty:
            self._report_mount = self._option_list_source = self.option_list_reuse = None
        if self._pinned:
            self.pinned_preparation_stage(stage)
            self._pinned.configurations.clear()
            self._ownership_config = None
            if self.requires_configuration_column:
                self._query_mount = None
                self._pinned.navigation = uuid.uuid4().hex if stage == "leaf" and request is self._query_request else None
        if stage != "entry" or self.navigation_registration.production_entry_drain_seconds is None:
            async with super().navigation(stage, request):
                yield
            return
        managed = self.entry_remount
        self.begin_entry_drain()
        if managed is None and self.entry_remount_cdp is not None and (entry := request[NAVIGATION_KEY].get("entry")):
            url = self.origin + entry
            self.entry_remount = await self.entry_evidence(request, url, managed_reload=False)
        try:
            await self._wait_entry_drain()
            self.entry_draining = False
            self.log.attempt = self.attempt
            async with super().navigation(stage, request):
                yield
        finally:
            self.entry_remount = managed

    async def entry_evidence(self, request, url, *, managed_reload=True):
        async with asyncio.timeout(min(3, self.timeout)):
            tree = (await self.entry_remount_cdp.send("Page.getFrameTree") or {}).get("frameTree", {})
        frame_id = tree.get("frame", {}).get("id")
        excluded = (self.dataset_paths | self.file_paths | self.TELEMETRY_PATHS | self.telemetry_paths
                    | self.background_paths | platform.GATE_AUTH_PATHS | platform.NATIVE_BACKGROUND_PATHS | {request["path"]})
        return EntryRemount(url, frame_id, self.origin, excluded, self.clock, frame_tree=tree, managed_reload=managed_reload)

    async def component_steps(self, frame, request):
        self.pinned_preparation_stage("component_prepare")
        steps = await super().component_steps(frame, request)
        if self.native_directory_action:
            return []  # The observed directory action uses only the native controls.
        await self._prepare_empty_option_list(frame, request)
        lists = self.multi_option_lists
        if lists.configs:
            period = next(iter(lists.configs.values()))["period"]
            probe = await self._read_option_list_mount(frame, request, period, len(lists.configs))
            if probe is None:
                lists.invalidate()
            else:
                menu, view, date_matches = probe
                mount = self._bind_report_mount(frame, "multi-option-lists", view, menu)
                try:
                    lists.bind(mount, date_matches=date_matches)
                except (OSError, ValueError):
                    self.stop("observation_evidence_write_failed", source="request_handler")
                    raise self.result_fault("observation_evidence_write_failed") from None
                if date_matches and (sources := lists.checked_missing()):
                    raise Fault(missing_options(sources)[0], "local", unsent=True)
        if not self.uses_query_hook(request) or self.closed:
            return steps
        if self._query_mount is None or self._query_mount.frame != frame:
            raise Fault(QUERY_HOOK_UNAVAILABLE, "local")
        index = [i for i, step in enumerate(steps)
                 if step.get("script") == self.navigation_registration.production_query_hook_script]
        if len(index) != 1:
            raise Fault(QUERY_HOOK_UNAVAILABLE, "local")
        if self._query_binding is None:
            name = "__pmosQueryAudit_" + uuid.uuid4().hex
            try:
                await self.page.expose_binding(name, self._page_query_hook)
            except Exception:
                raise Fault(QUERY_HOOK_UNAVAILABLE, "local") from None
            self._query_binding = name
            self._watch_frames()
        if self.closed or self._query_mount is None:
            raise Fault(QUERY_HOOK_UNAVAILABLE, "local")
        self._query_token = uuid.uuid4().hex
        audit = {"binding": self._query_binding, "token": self._query_token, "mount": self._query_mount.view}
        if self._ownership_rule and self._ownership_rule.shared:
            audit["ownership"] = {"generation": self._query_mount.generation,
                                  "configurationPath": self._ownership_rule.configuration_path}
        if self._pinned:
            audit["ownership"]["mode"] = ownership.RESPONSE_PINNED
        i, = index
        chosen = steps[i]
        if self._pinned:
            args = {key: value for key, value in chosen["args"].items() if key not in ("directoryOwnership", "pinnedPager")}
            if self._pinned.expected_pager is not None:
                args["pinnedPager"] = self._pinned.expected_pager
            return [*steps[:i], {**chosen, "args": args}, *steps[i + 1:], {"script": PINNED_PREPARE, "args": {
                **args, "audit": audit, "modelSha256": self._ownership_rule.query_model_sha256,
                "reportComponent": args.get("component"), "match": request.get("match"),
                "component": request["component"], "call": request["call"],
            }}]
        return [*steps[:i], {**chosen, "args": {**chosen["args"], "pmosQueryAudit": audit}}, *steps[i + 1:]]

    async def current_missing_options(self, request, *, before_navigation=False):
        lists = self.multi_option_lists
        if not lists.missing():
            return ()
        if before_navigation and not all(config["accept_leaf"] for config in lists.configs.values()):
            return ()
        if not await self._current_option_list_mount(request, require_active=before_navigation):
            return ()
        return lists.checked_missing()

    async def _current_option_list_mount(self, request, *, require_active=False, require_visible=False):
        lists = self.multi_option_lists
        mount = lists.mount
        if mount is None:
            return False
        period = next(iter(lists.configs.values()))["period"]
        probe = await self._read_option_list_mount(mount.frame, request, period, len(lists.configs),
                                                   require_active=require_active, require_visible=require_visible)
        if probe != (mount.menu_sha256, mount.view, True) or lists.mount is not mount:
            lists.invalidate()
            return False
        return True

    async def _read_option_list_mount(self, frame, request, period, select_count=1, *, require_active=False,
                                      require_visible=False):
        plan = request.get(NAVIGATION_KEY) or {}
        menu, binding = plan.get("menu_sha256"), plan.get("binding", {})
        if (self.closed or self.refusal or binding.get("periodKind") != "day" or frame.page != self.page
                or not isinstance(menu, str) or not re.fullmatch(r"[a-f0-9]{64}", menu)
                or not self.navigation_registration.same_route(frame.url, request["frame"], self.origin)):
            return
        self._watch_frames()
        changes = self._frame_changes
        try:
            async with asyncio.timeout(min(3, self.timeout)):
                if require_active and not self.navigation_registration.same_route(self.page.url, plan["entry"], self.origin):
                    return None
                if require_active or require_visible:
                    if frame is not self.page.main_frame and not await (await frame.frame_element()).is_visible():
                        return None
                probe = await frame.evaluate(OPTION_LIST_MOUNT_JS, {
                    "queryText": binding.get("queryText"), "component": binding.get("component"),
                    "dateLabels": binding.get("dateLabels"), "period": period, "generation": uuid.uuid4().hex,
                    "selectCount": select_count})
        except Exception:
            probe = None  # Continue with the normal, audited preparation if the mount cannot be read.
        if (self.closed or self.refusal or changes != self._frame_changes or not isinstance(probe, dict)
                or not isinstance(view := probe.get("mount"), str) or not re.fullmatch(r"[a-f0-9]{32}", view)
                or not self.navigation_registration.same_route(frame.url, request["frame"], self.origin)
                or require_active and not self.navigation_registration.same_route(self.page.url, plan["entry"], self.origin)):
            return None
        return menu, view, probe.get("date_matches") is True

    async def _prepare_empty_option_list(self, frame, request):
        config = self.option_list
        if not self.navigation_registration.production_reuse_empty_option_list or not config or "field" not in config:
            return
        probe = await self._read_option_list_mount(frame, request, config["period"])
        if probe is None:
            if self._option_list_source is not None and self._option_list_source.empty:
                self._option_list_source = None
            return
        menu, view, date_matches = probe
        if not self.uses_query_hook(request):
            self._unhooked_list_mount = self._bind_report_mount(frame, "", view, menu)
        source = self._option_list_source
        if source is None or not source.empty:
            return
        if not date_matches or source.fields["request_period"] != config["period"]:
            self._option_list_source = None
            return
        if self._use_option_list_source(source, target_path=request["path"]):
            raise Fault(OPTION_LIST_EMPTY_FAULT, "local", unsent=True)

    async def _page_query_hook(self, source, token, action, value):
        mount = self._query_mount
        begin = (self._pinned.preparation if self._pinned and action == "ownership_begin"
                 and self._query_token is not None and token == self._query_token else None)
        if begin is not None:
            begin.ownership_begin_called = True
        if (self.closed or self.stage or self.attempt is None or self._query_token is None
                or token != self._query_token or self.user_stop.is_set() or self.refusal or mount is None
                or source.get("page") != self.page or source.get("frame") != mount.frame
                or not self.navigation_registration.same_route(mount.frame.url, self._query_request["frame"], self.origin)):
            if begin is not None:
                begin.ownership_begin_rejection = "binding_inactive"
            return None
        if action == "query":
            if self._ownership_rule and self._ownership_rule.shared:
                return None  # A click alone can never arm a shared directory query.
            if self.operation != (mount.frame, self._query_request) or self._click_stage is not None:
                return None
            pager = _pager_state(value)
            if value is not None and pager is None:
                return None
            self._query_pager = pager
            self._click_stage = self._query_stage + 1
            self.record("production_explicit_click", path=self._query_request["path"], **self._dataset_event_fields())
            return True
        if action == "ownership_configuration" and self._pinned:
            if (self.operation == (mount.frame, self._query_request) and isinstance(value, dict)
                    and value.get("generation") == mount.generation and value.get("mount") == mount.view
                    and (config := self._pinned_configuration(mount))):
                self._pinned.preparation.configuration_bridge_returned = True
                return config.sequence
            return None
        if action in ("ownership_begin", "ownership_request"):
            return self._directory_query_hook(action, value, mount, begin=begin)
        if action == "remember_list" and self.operation is None:
            # The browser may finish applying the list before our response
            # handler has written the terminal ledger row and journal entry.
            await self.wait_idle()
            if (self._query_token != token or self.closed or self._query_mount is not mount or self.operation):
                return None
            return self._remember_option_list(value)
        if action == "reuse_list" and self.operation is None:
            return self._reuse_option_list(value)
        return None

    def _pinned_configuration(self, mount):
        config = self._ownership_config
        if (config is not None and config.completed and config.mount is mount and mount is self._report_mount):
            if self.requires_configuration_column:
                matches = config.rows == 0 if self._ownership_rule.empty_listing == ownership.NO_COLUMN else config.match_index is not None
                if (not matches or config.run != self.log.run or config.navigation != self._pinned.navigation
                        or config.navigation is None or mount.frame.is_detached()):
                    return None
            return config
        return None

    def _directory_query_hook(self, action, value, mount, *, begin=None):
        rule = self._ownership_rule

        def refuse(category):
            if begin is not None:
                begin.ownership_begin_rejection = category

        if (not rule or not rule.shared or not rule.query_model_sha256 or self.target is not None
                or self.operation != (mount.frame, self._query_request)):
            return refuse("operation_inactive")
        if (not isinstance(value, dict) or value.get("generation") != mount.generation or value.get("mount") != mount.view):
            return refuse("mount_mismatch")
        if value.get("model_sha256") != rule.query_model_sha256:
            return refuse("model_mismatch")
        if action == "ownership_begin":
            if self._ownership_before is not None:
                return refuse("already_armed")
            if self._pinned:
                config = self._pinned_configuration(mount)
                if (config is None or type(value.get("configuration_sequence")) is not int
                        or value["configuration_sequence"] != config.sequence):
                    return refuse("configuration_unverified")
                if self._pinned.expected_pager is not None:
                    # This is the requested page. Only the traced query can
                    # certify the page that the component actually queried.
                    pager = _pager_state(value.get("pager"))
                    if pager != self._pinned.expected_pager:
                        return refuse("page_model_mismatch")
                self._pinned.armed = config
            self._ownership_before = mount
            self._click_stage = self._query_stage + 1
            action_pager = self._pinned.expected_pager if self._pinned else None
            self.record("production_explicit_click", path=rule.path, **self._dataset_event_fields(),
                        **({"query_action_pager": action_pager} if action_pager is not None else {}))
            if begin is not None:
                begin.ownership_begin_accepted = True
                begin.ownership_begin_rejection = None
            return True
        if self._pinned:
            return None  # This mode does not bind or verify the serialized bytes.
        config = self._ownership_config
        if (self._ownership_before is not mount or self._ownership_wire is not None or config is None
                or config.mount is not mount or not config.completed
                or value.get("configuration_body_sha256") != config.body_sha256
                or not ownership.is_digest(value.get("body_sha256")) or not ownership.is_digest(value.get("url_sha256"))):
            return None
        self._ownership_wire = {"configuration_sequence": config.sequence, "configuration_body_sha256": config.body_sha256,
                                "request_body_sha256": value["body_sha256"],
                                "request_url_sha256": value["url_sha256"], "query_model_sha256": rule.query_model_sha256,
                                **mount.fields()}
        return True

    def _ownership_ready(self):
        config, witness = self._ownership_config, self._ownership_wire
        if self._pinned:
            mount = self._query_mount
            pinned = self._pinned
            traced = (pinned.page_request is not None and pinned.page_trace.ready
                      and (pinned.expected_pager is None or self._query_pager == pinned.expected_pager))
            return bool(mount is not None and self._ownership_before is mount
                        and config and config is pinned.armed and config is self._pinned_configuration(mount)
                        and (traced or pinned.expected_pager is None and not self.native_directory_action)
                        and self.navigation_registration.same_route(
                            mount.frame.url, self._query_request["frame"], self.origin))
        return bool(witness and config and config.completed and config.mount is self._query_mount
                    and witness["configuration_sequence"] == config.sequence)

    def _target_matches(self, request, frame, bound_frame, expected):
        if not super()._target_matches(request, frame, bound_frame, expected):
            return False
        rule = self._ownership_rule
        if rule is None:
            return True
        if not rule.shared:
            return rule.request_matches(request)
        if self._pinned:
            page_matches = (request is self._pinned.page_request
                            or self._pinned.expected_pager is None and not self.native_directory_action)
            return page_matches and self._ownership_ready()
        body = ownership.wire_body(request)
        return (self._ownership_ready() and body is not None
                and ownership.sha(body) == self._ownership_wire["request_body_sha256"]
                and ownership.sha(request.url.encode()) == self._ownership_wire["request_url_sha256"])

    def _dataset_event_fields(self):
        if self._query_request is None:
            return {}
        self._query_stage += 1
        fields = (self._query_mount.fields() if self._query_mount else
                  {"mount_generation": None, "menu_sha256": self._query_request[NAVIGATION_KEY]["menu_sha256"]})
        return {**fields, "pager_state": self._query_pager, "stage_sequence": self._query_stage,
                "explicit_click_stage_sequence": self._click_stage}

    def _record_target_selected(self, sequence, path):
        if self._query_request is not None:
            self.record("production_target_selected", path=path, sequence=sequence, **self._dataset_event_fields())
        if self._ownership_wire:
            self.record("production_directory_request_bound", path=path, sequence=sequence, **self._ownership_wire)
        elif self._pinned:
            self.record("production_directory_target_selected", path=path, sequence=sequence, **self._pinned_proof())

    def _pinned_proof(self):
        config = self._pinned.armed
        rule = self._ownership_rule
        proof = {"mode": ownership.RESPONSE_PINNED, "configuration_sequence": config.sequence,
                 "configuration_body_sha256": config.body_sha256, "configuration_response_sha256": config.response_sha256,
                 "response_column_sha256": rule.response_sha256, "query_model_sha256": rule.query_model_sha256,
                 **config.mount.fields()}
        if self._pinned.expected_pager is not None:
            proof["query_action_pager"] = self._pinned.expected_pager
            proof["query_pager"] = self._pinned.expected_pager
            proof["query_page_body_sha256"] = self._pinned.page_body_sha256
        if self.native_directory_action:
            proof.update(query_pager=self._query_pager, request_body_sha256=self._pinned.page_body_sha256,
                         configuration_rows=config.rows, configuration_mount=self._pinned.native_mount)
        if self.member_directory:
            proof.update(query_page_body_sha256=self._pinned.page_body_sha256,
                         member_type_sha256=rule.response_sha256)
        column = rule.configuration_column
        if column or self.empty_directory_home:
            proof.update(configuration_path=rule.configuration_path,
                         **({"configuration_column": {"array_path": column.array_path, "field": column.field}} if column else {}),
                         configuration_attempt_id=config.attempt, configuration_run=config.run,
                         configuration_navigation=config.navigation, configuration_match_index=config.match_index)
        return proof

    def finish_configuration_pinned_target(self, request, *, empty=None):
        # Check again after the target and all observed companion work settle.
        # The armed snapshot alone is not proof if a replacement was requested.
        if (not self._pinned.dispatched or not self._ownership_ready()
                or self._pinned.armed.sequence >= self.target_sequence):
            return
        proof = self._pinned_proof()
        if empty is not None:
            proof[directory_empty.PROOF] = empty
            self.record("production_directory_empty_proved", sequence=self.target_sequence, **proof)
        self._record_ownership_reply(self.reply.body, proof)
        # For configured ordinary directories, a nonempty home probe starts
        # the ordinary binder with a new configuration on page two.
        if ((self.member_directory or not self.empty_directory_home) and not self.closed and not self.refusal
                and (page := request.get(ownership.PAGE_KEY))):
            series, number = page
            self._pinned_continuation = PinnedContinuation(
                series, number + 1, self.attempt, self._ownership_rule, replace(self._pinned.armed, request=None))

    def _pre_send_rejection(self, request, path):
        if self.option_list_retry and path in self.dataset_paths:
            return "production_option_list_retry_target_not_sent"
        wanted = self._query_request
        if self._pinned and path == self._ownership_rule.path and self.target is not None:
            return REQUEST_OUTSIDE_SCOPE  # Do not invalidate the already selected target.
        if wanted is not None and not self.target_sent:
            mount = self._query_mount
            if path == wanted["path"] and (self._click_stage is None or mount is None):
                return "production_initial_default_not_sent"
            if (path == wanted["path"] and self._pinned and (self.native_directory_action or self._pinned.expected_pager is not None)
                    and request is not self._pinned.page_request):
                return DIRECTORY_PAGE_UNPROVEN
            if (path == wanted["path"] and self._ownership_rule and self._ownership_rule.shared
                    and self.target is None and (not self._ownership_ready()
                    or self.requires_configuration_column and request.frame != mount.frame)):
                if self.requires_configuration_column:
                    self.stop(ownership.PENDING, block=False)
                    return ownership.PENDING
                return ("production_directory_configuration_pending" if not self._ownership_config or not self._ownership_config.completed
                        else "production_directory_request_unbound")
            if mount is not None and request.frame == mount.frame:
                if path != wanted["path"] and path in self.dataset_paths:
                    return FOREIGN_DATASET_NOT_SENT
                if (path == wanted["path"] and self.target is not None and request.url == self.target.url
                        and request.method == self.target.method
                        and _same_target_body(self.target, request)):
                    return "production_duplicate_target_not_sent"
        if (wanted is None and self._unhooked_target_path is not None and not self.target_sent
                and path != self._unhooked_target_path and path in self.dataset_paths):
            # SampleGate has already checked the page and origin and only calls
            # this before forwarding, outside of navigation.
            self.unhooked_foreign_rejected = True
            return FOREIGN_DATASET_NOT_SENT
        return super()._pre_send_rejection(request, path)

    def end_query_hook(self):
        self._query_request = self._query_token = self._query_mount = self._query_pager = self._click_stage = None
        self._query_stage = 0
        self._ownership_rule = self._ownership_before = self._ownership_wire = self._ownership_config = None
        self._pinned = None
        self._collecting_dataset = None
        self._unhooked_target_path = self._unhooked_list_mount = None
        self.unhooked_foreign_rejected = False

    async def __aenter__(self):
        registration = self.navigation_registration
        if (registration.production_entry_drain_seconds is None
                and registration.production_legacy_default_remount_max_seconds is None):
            return await super().__aenter__()
        self.page.context.on("requestfinished", self._request_finished)
        try:
            return await super().__aenter__()
        except BaseException:
            self.page.context.remove_listener("requestfinished", self._request_finished)
            raise

    async def __aexit__(self, *exc):
        try:
            return await super().__aexit__(*exc)
        finally:
            registration = self.navigation_registration
            if (registration.production_entry_drain_seconds is not None
                    or registration.production_legacy_default_remount_max_seconds is not None):
                self.page.context.remove_listener("requestfinished", self._request_finished)
                self._background_requests.clear()
            if self._watching_frames:
                self.page.remove_listener("framenavigated", self._invalidate_query_frame)
                self.page.remove_listener("framedetached", self._invalidate_query_frame)
                self._watching_frames = False
            self.end_query_hook()
            self._pinned_continuation = None
            self._report_mount = self._option_list_source = None
            self.multi_option_lists.invalidate()

    def _category(self, request):
        if self.file_capture is not None:
            return "business"
        if self.file_paths or self._pinned:
            url = urlsplit(request.url)
            if (url.path in self.file_paths or (self._pinned and (url.path == self._ownership_rule.path
                    or self.native_directory_action and url.path == self._ownership_rule.configuration_path)
                    and f"{url.scheme}://{url.netloc}" == self.origin and not self._worker(request))):
                return "business"
        return super()._category(request)

    async def handle(self, route):
        # Playwright's auxiliary routes normally ignore a business stop. This
        # operation is being abandoned, so do not start another page request.
        if self.reason in (GUARD_REQUEST_GONE, CANCELLED_BY_NAVIGATION) and self._category(route.request) != "business":
            return await self._abort_route(route)
        return await super().handle(route)

    async def _bind_pinned_page_request(self, request, path):
        pinned, mount, expected = self._pinned, self._query_mount, self._query_request
        if (pinned is None or pinned.page_trace is None or mount is None or expected is None or path != expected["path"]
                or self.stage or self.closed or self.refusal or self.target is not None
                or self._ownership_before is not mount or pinned.armed is None
                or self._pinned_configuration(mount) is not pinned.armed
                or not super()._target_matches(request, request.frame, mount.frame, expected)):
            return
        digest = await pinned.page_trace.claim(request)
        if digest is not None and self.native_directory_action:
            page, size = expected["args"][1:]
            if self.member_directory and not self._ownership_rule.member_wire_matches(
                    ownership.wire_body(request), {"page": page, "size": size}, mount.menu_sha256):
                return
            proof = await self.read_native_mount("wire", pinned.native_mount)
            if self._native_model(proof, page=page) is None or not await pinned.page_trace.same_document():
                return
        if (digest is None or pinned is not self._pinned or mount is not self._query_mount or self.closed or self.refusal
                or self._pinned_configuration(mount) is not pinned.armed):
            return
        pinned.page_request = request
        pinned.page_body_sha256 = digest
        if pinned.expected_pager is not None:
            self._query_pager = pinned.expected_pager

    async def _business(self, route, menu, sequence):
        if self.entry_draining:
            return await self._abort(route, menu, sequence, reason=ENTRY_DRAIN_ABORT)
        request = route.request
        path = urlsplit(request.url).path
        trace = self.legacy_default_remount
        if trace is not None and trace.attempt == self.attempt and self.stage is None:
            trace.observe(path, self.clock())
        if ((continuation := self._pinned_continuation) is not None
                and request.url == self.origin + continuation.rule.configuration_path
                and request.frame == continuation.configuration.mount.frame):
            # A callback between pages cannot become part of the next attempt;
            # it also makes the previous receipt stale, even if it was aborted.
            self._pinned_continuation = None
        if self.file_capture is not None or path in self.file_paths:
            if self.file_capture is not None and self.attempt is not None:
                task = asyncio.current_task()
                self._business_attempts[task] = self.attempt
                try:
                    return await self.file_capture.forward(route, menu, sequence)
                finally:
                    del self._business_attempts[task]
            return await self._abort(route, menu, sequence, reason="directory_file_outside_operation")
        if (self.option_list and self._list_mount and request.frame == self._list_mount.frame
                and path == self.option_list["path"]):
            self._latest_list_request = sequence
        if (source := self._option_list_source) and request.frame == source.mount.frame and path == source.fields["path"]:
            self._option_list_source = self.option_list_reuse = None
        self.multi_option_lists.track(request, path, sequence)
        if self.attempt is None:
            return await self._abort(route, menu, sequence, reason="production_outside_operation")
        # Each attempt has its own ledger ID. Keep it with this handler across
        # the slot and pacing waits rather than reading the next operation's ID.
        task = asyncio.current_task()
        self._business_attempts[task] = self.attempt
        try:
            rule, mount = self._ownership_rule, self._query_mount
            if self.native_directory_action and path == rule.configuration_path:
                pinned, leaf = self._pinned, self.disclosure_leaf
                trace = pinned.configuration_trace
                if (request.url != self.origin + path or trace is None or self.stage != "leaf"
                        or leaf is None or not leaf.clicking or leaf.request is not self._query_request
                        or self.navigation_request is not leaf.request or trace.dispatched
                        or await trace.claim(request) is None or not await self._pin_native_configuration_mount(pinned)
                        or self._pinned is not pinned or self.disclosure_leaf is not leaf
                        or self._business_attempts[task] != self.attempt or self.closed or self.refusal):
                    # Missing provenance never gets to stand in for this leaf's configuration.
                    if self.member_directory and self._pinned is pinned and request.frame is self.page.main_frame:
                        self._ownership_config = None
                        pinned.configurations.clear()
                    return await self._abort(route, menu, sequence, reason="production_directory_configuration_outside_leaf")
            if rule and rule.shared and request.url == self.origin + (rule.configuration_path or ""):
                self._track_directory_configuration(request, sequence, mount)
            self._track_option_list(request, sequence)
            await self._bind_pinned_page_request(request, path)
            if self._business_attempts[task] != self.attempt:
                return await self._abort(route, menu, sequence, reason=REQUEST_AFTER_ATTEMPT)
            await super()._business(route, menu, sequence)
        finally:
            del self._business_attempts[task]

    def _track_directory_configuration(self, request, sequence, mount):
        frame = request.frame
        live_column = self.requires_configuration_column
        if live_column and self._pinned.navigation is None:
            return  # The entry, or a view already left behind, cannot supply it.
        if self._pinned and (self.stage == "leaf" and self.navigation_request is self._query_request
                             or live_column and self.stage is None and mount is None and self._ownership_config is None):
            if frame.page != self.page or not self.navigation_registration.same_route(
                    frame.url, self._query_request["frame"], self.origin):
                return
            mount = None  # Bind only once this leaf has a confirmed report mount.
        elif (live_column and self.stage is None and mount is None and (current := self._ownership_config)
              and frame == current.mount.frame):
            # A continuation has not yet re-verified its mount. Supersede
            # the old response now; it cannot arm while the replacement settles.
            if not self.navigation_registration.same_route(frame.url, self._query_request["frame"], self.origin):
                return
            mount = current.mount
        elif (self.stage is not None or mount is None or frame != mount.frame or
              (self._pinned and not self.navigation_registration.same_route(frame.url, self._query_request["frame"], self.origin))):
            return
        raw = ownership.wire_body(request) or b""
        config = DirectoryConfiguration(request, sequence, mount, ownership.sha(raw))
        if self._pinned:
            config = replace(config, request_model_sha256=ownership.configuration_request_model(raw, self._ownership_rule))
            if live_column:
                config = replace(config, attempt=self.attempt, run=self.log.run, navigation=self._pinned.navigation)
            if trace := self._pinned.configuration_trace:
                config = replace(config, document=(trace.frame_id, trace.loader_id))
        if mount is not None:
            self._ownership_config = config
        else:
            self._pinned.configurations[frame] = config

    def _pinned_config_for(self, request):
        if not self._pinned:
            return None, None
        config = self._ownership_config
        if config is not None and request is config.request:
            return config, None
        frame = request.frame
        config = self._pinned.configurations.get(frame)
        if config is not None and request is config.request:
            return config, frame
        return None, None

    def _update_pinned_config(self, config, frame, **changes):
        updated = replace(config, **changes)
        if frame is None:
            self._ownership_config = updated
        else:
            self._pinned.configurations[frame] = updated

    def _track_option_list(self, request, sequence):
        option = self.option_list
        if (option and not self.closed and self.stage is None and self.operation is None
                and request.method == "POST" and request.url == self.origin + option["path"]):
            try:
                body = json.loads(request.post_data, object_pairs_hook=_unique_json_fields if self.option_list_retry else None)
            except (TypeError, ValueError, RecursionError):
                body = None
            if isinstance(body, dict) and body.get("date") == option["period"]:
                same_frame = "frame" in option and self.navigation_registration.same_route(
                    request.frame.url, option["frame"], self.origin)
                self._option_list_routes[request] = sequence, same_frame
                if (mount := self._list_mount) and request.frame == mount.frame and same_frame and "field" in option:
                    self._option_list_mounts[sequence] = mount
                # Track requests before the response hook, which may never run for an incomplete list.
                self.option_list_sequences.add(sequence)

    def _remember_option_list(self, names_sha256):
        source = self._option_list_source
        if (source is None or source.empty or source.attempt != self.attempt or source.mount is not self._query_mount
                or source.sequence != self._latest_list_request):
            return None
        values = option_list_values(source.payload, self.option_list["field"])
        try:
            digest = hashlib.sha256(canonical(values)).hexdigest()
        except (ValueError, UnicodeError):
            return None
        return source.ticket if names_sha256 == digest else None

    def _reuse_option_list(self, ticket):
        source = self._option_list_source
        if source is None or source.empty or ticket != source.ticket:
            return None
        return self._use_option_list_source(source)

    def _use_option_list_source(self, source, *, target_path=None):
        config = self.option_list
        dataset = self._query_request[NAVIGATION_KEY]["dataset"] if self._query_request else self._collecting_dataset
        if (self.option_list_reuse is not None or source.attempt >= self.attempt or source.dataset != dataset
                or source.mount is not self._list_mount or not config or "field" not in config
                or self._latest_list_request is not None):
            return None
        digest = source.fields["response_sha256"]
        if source.fields != option_list_source_fields(config, digest, empty=source.empty):
            return None
        try:
            wire = completed_option_list(self.engine.ledger.db, source.attempt, config["path"], self.log.run, source.sequence)
            if wire is None or not witnessed_option_list_source(
                    self.instance, wire, config, digest, start=source.start, empty=source.empty):
                return None
            if source.empty:
                body = self.instance / "evidence" / digest
                db = self.engine.ledger.db
                if (not (settled_empty_option_list(db, wire, dataset, config["period"], target_path, digest)
                         or option_retry.witnessed_source(db, wire, dataset, config["period"], target_path, digest, empty=True))
                        or body.resolve() != body or body.read_bytes() != source.payload):
                    return None
        except (OSError, ValueError, sqlite3.Error):
            return None
        self.record("production_option_list_reused", **source.fields, **source.mount.fields(),
                    **option_list_source_reference(wire))
        self.option_list_reuse = source
        return True

    def _remember_empty_option_list(self, wire, payload, digest):
        sequence, config = wire["sequence"], self.option_list
        mount = self._option_list_mounts.get(sequence)
        if (not self.navigation_registration.production_reuse_empty_option_list or mount is None
                or mount is not self._list_mount or sequence != self._latest_list_request):
            return
        fields = option_list_source_fields(config, digest, empty=True)
        self.record("production_option_list_source", sequence=sequence, **fields, **mount.fields())
        self._option_list_source = OptionListSource(self._collecting_dataset, self.attempt, sequence, mount,
                                                    fields, payload, self.option_list_log_start, empty=True)

    def begin_operation(self, request=None, *, suppress_initial_defaults=False):
        rule = request.get(ownership.REQUEST_KEY) if request else None
        pinned = rule is not None and rule.response_pinned
        continuation, self._pinned_continuation = self._pinned_continuation, None
        super().begin_operation(request, suppress_initial_defaults=suppress_initial_defaults or pinned)
        self._guard_entry_unsent = False
        self._guard_entry_document = False
        self.entry_cancelled_target = False
        self._started_business_count = self.counts["business"]
        self.end_query_hook()
        self.ownership_reply = None
        if request:
            self._ownership_rule = rule
            self._collecting_dataset = request.get("_production_collecting_dataset")
            if self._collecting_dataset and self.navigation_registration.production_reject_unhooked_foreign_datasets:
                self._unhooked_target_path = request["path"]
        if (request and (plan := request.get(NAVIGATION_KEY)) and plan.get("query_hook") is True
                and self.navigation_registration.production_query_hook_script
                and isinstance(menu := plan.get("menu_sha256"), str) and re.fullmatch(r"[a-f0-9]{64}", menu)):
            self._query_request = request
            if pinned:
                self._pinned = PinnedDirectory(expected_pager=request.get(ownership.PAGER_KEY))
                if (continuation and rule == continuation.rule and continuation.configuration.mount is self._report_mount
                        and request.get(ownership.PAGE_KEY) == (continuation.series, continuation.next_page)
                        and self.engine.ledger.db.execute("SELECT 1 FROM attempts WHERE id=? AND outcome='success'",
                                                          (continuation.previous_attempt,)).fetchone()):
                    self._ownership_config = continuation.configuration
                    self._pinned.navigation = continuation.configuration.navigation
                    if self.member_directory:
                        self._pinned.native_mount = continuation.configuration.mount.view
                self._watch_frames()
        self._option_list_routes.clear()
        self._option_list_mounts.clear()
        self.option_list_sequences.clear()
        self.option_list_response = self.option_list_log_start = self.option_list_reuse = self._latest_list_request = None
        self.option_list = request.get("_production_option_list") if request else None
        self.option_list_retry = bool(request and request.get(option_retry.REQUEST_KEY))
        self._retry_option_list_response = None
        if self.option_list_retry:
            self._report_mount = self._option_list_source = None
            self.multi_option_lists.invalidate()
        source = self._option_list_source
        if source is not None and source.empty and (source.dataset != self._collecting_dataset or not self.option_list
                or self.option_list.get("field") is None
                or source.fields != option_list_source_fields(self.option_list, source.fields["response_sha256"], empty=True)):
            self._option_list_source = None
        if self.option_list or request and request.get("_production_multi_option_lists"):
            # The worker only needs the current attempt's journal records.
            try:
                self.option_list_log_start = self.log.path.stat().st_size
            except FileNotFoundError:
                self.option_list_log_start = 0
            except OSError:
                pass  # Without the journal boundary, the old hold still applies.
        self.multi_option_lists.begin(request, self.option_list_log_start)

    def _allow_navigation_default(self):
        return (not self._pinned and not self.option_list_retry and self.recheck_source_attempt is None
                and self.settled_recollection is None and super()._allow_navigation_default())

    async def open_entry(self, page, url):
        self.entry_document_seen = False
        trace = self.legacy_default_remount
        legacy_maximum = trace.entry_max_seconds if trace is not None and self.stage == "entry" else None
        timeout = legacy_maximum if legacy_maximum is not None else self.timeout
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=timeout * 1000)
        except Exception as error:
            if legacy_maximum is not None:
                # Capture before navigation exits and drains its callbacks.
                trace.snapshot_pending_scripts()
            code = next((code for code in NO_HTTP_FAILURES if code in str(error)), None)
            if not code or self.entry_document_seen or self.blocked:
                raise
            reason = code.removeprefix("net::ERR_").lower()
            self.log.entry_unavailable(reason)
            self.record("production_entry_unavailable", reason=reason)
            self.refusal = "production_site_unavailable"
            raise Fault(self.refusal, "local", unsent=True) from None

    def _admit_business(self):
        attempt = self._business_attempts.get(asyncio.current_task())
        if attempt is None or attempt != self.attempt or self.closed or self.entry_draining or self.browser_guard_redirects:
            return False
        state, ledger = self.engine.state, self.engine.ledger
        if self.refusal:
            return False
        control = state.control()
        if self.user_stop.is_set():
            self.refusal = "production_interrupted"
        elif control.get("stop_all"):
            self.refusal = "stop_all_requested"
        elif self.option_list_retry and control.get("paused"):
            self.refusal = option_retry.NOT_DUE
        elif (block := state.blocked()) and (self.option_list_retry or not block.get("keepalive_allowed")):
            self.refusal = "province_blocked"
        elif (self._collecting_dataset and not self.target_sent
              and _dataset_held(state, self._collecting_dataset, list_refresh=self.option_list_retry)):
            self.refusal = DATASET_HELD
        elif (not self.target_sent and self._query_request and (day := self._query_request.get(directory_snapshot.REQUEST_DAY))
              and day != periods.today().isoformat()):
            self.stop(directory_snapshot.EXPIRED, block=False)
            self.refusal = directory_snapshot.EXPIRED
        elif blocker := ledger.dispatch_blocker():
            self.refusal = blocker
        elif pacing_wait(ledger, self.engine.policy, lane=self.lane, minimum_interval=(
                self.engine.file_spacing_floor(self.file_capture.rule if self.file_capture else None)
                if self.file_cdp is not None else 0)) > 0:
            self.refusal = "production_pacing_wait"
        elif (self._ownership_rule and self._ownership_rule.shared and self.target is not None
              and self._waiting_business.get(self.target) is asyncio.current_task() and not self._ownership_ready()):
            self.stop(ownership.PENDING if self.requires_configuration_column else TARGET_NOT_SENT, block=False)
            return False
        return self.refusal is None

    async def _abort(self, route, menu, sequence, *, reason=None):
        attempt = self._business_attempts.get(asyncio.current_task())
        if attempt is not None and (attempt != self.attempt or self.closed and self.reason is None):
            reason = REQUEST_AFTER_ATTEMPT
        elif self.entry_draining:
            reason = ENTRY_DRAIN_ABORT
        await super()._abort(route, menu, sequence, reason=reason or self.refusal)

    def _bind_entry_wire_request(self, request):
        if self.entry_remount and self.stage == "entry":
            if proof := self.entry_remount.bind_old_request(request, self.page):
                self._entry_wire_requests[request] = (self.entry_remount, proof)

    def _business_request_recorded(self, request):
        self._bind_entry_wire_request(request)
        if self.native_directory_action and (config := self._pinned.configurations.get(request.frame)) and request is config.request:
            self._pinned.configuration_trace.dispatched = True
        if self._pinned and request is self.target:
            self._pinned.dispatched = True
            if self._pinned.page_trace is not None:
                self._pinned.page_trace.dispatched = True
        super()._business_request_recorded(request)

    def _payload_protection(self, response, payload, text):
        media_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if media_type == "text/html":
            return "production_auth_html" if super()._payload_protection(response, payload, text) else "production_business_html"
        return super()._payload_protection(response, payload, text)

    def _business_response_recorded(self, request, response, payload):
        self.multi_option_lists.remember(request, urlsplit(request.url).path, response.status, payload)
        if self.stage:
            self.record("production_navigation_response", path=urlsplit(request.url).path, http_status=response.status,
                        sha256=hashlib.sha256(payload).hexdigest())
        elif self.option_list and not self.closed and self.operation is None and response.status == 200:
            if match := self._option_list_routes.get(request):
                sequence, same_frame = match
                option = self.option_list
                mount = self._option_list_mounts.get(sequence)
                if self._query_request is not None:
                    same_frame = mount is not None and mount is self._query_mount
                if (self._query_request is not None and mount is not None and same_frame
                        and self.option_list_log_start is not None and sequence == self._latest_list_request
                        and option_list_values(payload, option["field"])
                        and completed_option_list(self.engine.ledger.db, self.attempt, option["path"], self.log.run, sequence)):
                    fields = option_list_source_fields(option, hashlib.sha256(payload).hexdigest())
                    self.record("production_option_list_source", sequence=sequence, **fields, **mount.fields())
                    self._option_list_source = OptionListSource(
                        self._query_request[NAVIGATION_KEY]["dataset"], self.attempt, sequence, mount,
                        fields, payload, self.option_list_log_start, uuid.uuid4().hex)
                reason = option_list_reason(payload, option)
                checked = False
                if self.option_list_retry and mount is self._list_mount and mount is not None and "field" in option:
                    values = option_list_values(payload, option["field"], allow_empty=True, strict=True)
                    checked = values is not None
                    if checked:
                        self._retry_option_list_response = sequence, payload, mount, bool(values)
                absent = reason == OPTION_LIST_EMPTY or (reason == OPTION_NOT_LISTED and same_frame)
                if checked or absent:
                    self.record("production_option_list_evidence", sequence=sequence, path=option["path"],
                                request_period=option["period"], option_value_field=option.get("field"),
                                response_sha256=hashlib.sha256(payload).hexdigest())
                if absent:
                    if self.option_list_response is None or sequence > self.option_list_response[0]:
                        self.option_list_response = sequence, reason, payload
        super()._business_response_recorded(request, response, payload)
        if self._pinned and response.status == 200:
            config, frame = self._pinned_config_for(request)
            if config is not None:
                self._record_pinned_configuration(config, frame, payload)
        if request is self.target and (rule := self._ownership_rule):
            if self._pinned:
                proof = self._pinned_proof() if self._pinned.dispatched and not self.requires_configuration_column else None
            elif (rule.shared and self._ownership_ready()) or (not rule.shared and rule.request_matches(request)):
                proof = self._ownership_wire if rule.shared else {"request_column_sha256": rule.request_sha256}
            else:
                proof = None
            if proof is not None:
                self._record_ownership_reply(payload, proof)

    def _record_ownership_reply(self, payload, proof):
        self.ownership_reply = (self.attempt, ownership.sha(payload), {
            **proof, "request_run": self.log.run, "request_sequence": self.target_sequence, "path": self._ownership_rule.path})

    def _record_pinned_configuration(self, config, frame, payload):
        rule = self._ownership_rule
        if self.native_directory_action:
            value = directory_empty.envelope(payload)
            rows = value["data"] if value is not None else None
            if type(rows) is not list:
                return
            digest = ownership.sha(payload)
            index = rule.configuration_match(value) if rule.configuration_column else None
            save_bytes(self.instance / "evidence" / ownership.CONFIGURATION_EVIDENCE / digest, payload)
            self.record("production_directory_configuration_observed", sequence=config.sequence,
                        path=rule.configuration_path, configuration_navigation=config.navigation, response_sha256=digest,
                        configuration_match_index=index, configuration_rows=len(rows))
            if rule.empty_listing == ownership.NO_COLUMN and rows:
                self._pinned.configuration_changed = True
                return
            if rule.empty_listing == ownership.NO_COLUMN or (len(rows) == 1 and index == 0):
                self._update_pinned_config(config, frame, response_sha256=digest, match_index=index, rows=len(rows))
            return
        try:
            value = json.loads(payload, object_pairs_hook=_unique_json_fields)
        except (ValueError, RecursionError):
            value = None
        matches = not classify_envelope(value, 200) and ownership.configuration_response_matches(
            value, rule, config.request_model_sha256)
        digest = ownership.sha(payload)
        if rule.configuration_column:
            # Keep the wire bytes, not a re-encoded subset or the encrypted
            # request. This directory is distinct from independently reviewed sources.
            save_bytes(self.instance / "evidence" / ownership.CONFIGURATION_EVIDENCE / digest, payload)
            index = rule.configuration_match(value) if matches else None
            self.record("production_directory_configuration_observed", sequence=config.sequence,
                        path=rule.configuration_path, configuration_navigation=config.navigation,
                        response_sha256=digest, configuration_match_index=index)
            if index is not None:
                self._update_pinned_config(config, frame, response_sha256=digest, match_index=index)
        elif matches:
            self._update_pinned_config(config, frame, response_sha256=digest)

    def _business_finished(self, request, outcome, observed):
        super()._business_finished(request, outcome, observed)
        self._entry_wire_requests.pop(request, None)
        if outcome == "unavailable" and observed.reason == CANCELLED_BY_NAVIGATION:
            self.stop(CANCELLED_BY_NAVIGATION, block=False, source="browser_guard", complete_failure=True)
            self.failed_request = (CANCELLED_BY_NAVIGATION, observed)
            self.ready.set()
        if outcome == "unavailable" and observed.reason == GUARD_REQUEST_GONE:
            self.failed_request = ("stopped", observed)
            self.ready.set()
        if outcome == "finished" and observed.http_status == 200 and observed.business_status in platform.SUCCESS_STATUS:
            if self._pinned:
                config, frame = self._pinned_config_for(request)
                if config is not None and config.response_sha256 is not None:
                    self._update_pinned_config(config, frame, completed=True)
            elif (config := self._ownership_config) and request is config.request:
                self._ownership_config = replace(config, completed=True)
        if outcome == "unavailable" and observed.reason not in (GUARD_REQUEST_GONE, CANCELLED_BY_NAVIGATION):
            self.refusal = "production_site_unavailable"
            self.ready.set()
        if self.engine.ledger.dispatch_blocker() == "handoff_request_budget_exhausted":
            self.stop("handoff_request_budget_exhausted", block=False)

    async def _stage(self, observed, stage, call):
        # The serial business slot identifies this Playwright Request. The
        # CDP proof can settle it even if Playwright's response waiter hangs.
        if not self.entry_remount or not self._active:
            return await super()._stage(observed, stage, call)
        request = next(iter(self._active))
        if stage == "response" and request not in self._entry_wire_requests:
            # The separate CDP session can deliver the start after the
            # Playwright route callback. By now the continue was acknowledged.
            self._bind_entry_wire_request(request)
        if request not in self._entry_wire_requests:
            return await super()._stage(observed, stage, call)
        _, proof = self._entry_wire_requests[request]
        operation = asyncio.create_task(super()._stage(observed, stage, call))
        cancelled = asyncio.create_task(proof.cancelled.wait())
        try:
            await asyncio.wait((operation, cancelled), return_when=asyncio.FIRST_COMPLETED)
            if operation.done():
                try:
                    result = operation.result()
                except Exception as error:
                    if driver_gone(error):
                        raise
                    if not cancelled.done():
                        await asyncio.wait((cancelled,), timeout=.2)
                    if not (proof.signal and not proof.invalidated and not self.blocked):
                        raise
                else:
                    if (stage == "response" and result is None or stage == "finish" and result):
                        # Playwright can report a failed request a little before
                        # this session receives the matching terminal event.
                        if not cancelled.done():
                            await asyncio.wait((cancelled,), timeout=.2)
                        if proof.signal and not proof.invalidated and not self.blocked:
                            raise _ProvenNavigationCancellation()
                    return result
            if proof.signal and not proof.invalidated and not self.blocked:
                raise _ProvenNavigationCancellation()
            return await operation
        finally:
            for task in (operation, cancelled):
                if not task.done():
                    task.cancel()
            await asyncio.gather(operation, cancelled, return_exceptions=True)

    def _defer_business_failure(self, request, response, error):
        if (isinstance(error, _ProvenNavigationCancellation) and not (self.blocked or self.error)
                and self.reason in (None, GUARD_REQUEST_GONE, CANCELLED_BY_NAVIGATION)):
            remount, proof = self._entry_wire_requests[request]
            if proof.signal and not proof.invalidated and (response is None or 200 <= response.status < 300):
                path = urlsplit(request.url).path
                self._entry_cancellation = {"navigation_id": remount.navigation_id, "signal": proof.signal,
                                            "target": request is self.target or path in self.dataset_paths}
                self.entry_cancelled_target = self._entry_cancellation["target"]
                return CANCELLED_BY_NAVIGATION
        if (self.reason == GUARD_REQUEST_GONE and self.entry_remount is None and not self.blocked and not self.error
                and self.inflight == 1 and self.attempt == self._business_attempts.get(asyncio.current_task())
                and isinstance(error, ValueError) and str(error) in ("no_response", "response_not_finished")
                and getattr(request, "failure", None) == "net::ERR_ABORTED"
                and (response is None or response.status < 400)):
            # The routed request must have its own proof of cancellation.
            # The guard's evidence does not settle a different pending request.
            return GUARD_REQUEST_GONE
        if (self.reason == GUARD_REQUEST_GONE or self.recheck_source_attempt is not None or self.settled_recollection is not None
                or self.blocked or response is not None or request in self._headers
                or not isinstance(error, ValueError) or str(error) != "no_response"
                or getattr(request, "failure", None) not in NO_HTTP_FAILURES):
            return None
        return request.failure.removeprefix("net::ERR_").lower()

    def record(self, event, **fields):
        if event == "production_navigation_intent":
            if self.requires_configuration_column and self._pinned.navigation:
                fields["configuration_navigation"] = self._pinned.navigation
            if self.entry_remount and self.stage == "entry":
                fields["navigation_id"] = self.entry_remount.navigation_id
        elif event == "business_request":
            fields.update(self.multi_option_lists.request_fields(fields["sequence"]))
            if fields["sequence"] in self.option_list_sequences:
                fields["option_list_period"] = self.option_list["period"]
                mount = self._option_list_mounts.get(fields["sequence"])
                if mount is not None:
                    fields.update(mount.fields())
        elif event == "business_response" and fields["outcome"] == "unavailable":
            if fields.get("reason") == GUARD_REQUEST_GONE:
                fields["outcome"] = "stopped"
            elif fields.get("reason") == CANCELLED_BY_NAVIGATION:
                # The slot was charged before forwarding. A browser cancel
                # is terminal but does not refund it.
                fields.update(outcome=CANCELLED_BY_NAVIGATION, navigation_cancellation=self._entry_cancellation)
                self._entry_cancellation = None
        super().record(event, **fields)
        if event == "business_aborted":
            self.option_list_sequences.discard(fields["sequence"])
        elif event == "business_response" and fields["outcome"] in ("finished", "stopped", CANCELLED_BY_NAVIGATION):
            # Align the in-run monotonic clock with the conservative durable end.
            self.last_end = self.clock()

    def record_legacy_default_diagnostic(self, event, **fields):
        # Diagnostic writes neither reserve a request nor affect gate state.
        try:
            self.log.append({"event": event, **fields})
        except (OSError, ValueError):
            pass


class ProductionTransport:
    def __init__(self, native, gate):
        self.native, self.gate = native, gate
        # A reused browser may still have a choice from the previous worker.
        self._static_option_may_be_selected = True

    def ready(self, request):
        return request["transport"] == "component"

    async def file_frame(self, target, config, expected_view):
        gate = self.gate
        if gate.file_cdp is None or target.path not in gate.file_paths or gate.closed and not gate.awaiting_file_reopen:
            return None
        if any(page is not gate.page and page.url.startswith(target.origin + "/")
               for page in getattr(gate.page.context, "pages", ())):
            return None
        frames = [frame for frame in gate.page.frames if frame.url == target.origin + config["frame"]
                  and not frame.is_detached()]
        if len(frames) != 1:
            return None
        frame = frames[0]
        try:
            async with asyncio.timeout(min(3, gate.timeout)):
                if frame is not gate.page.main_frame and not await (await frame.frame_element()).is_visible():
                    return None
                view = await self.native.file_view(frame, config)
                frame_id = await file_browser.browser_frame(gate.file_cdp, frame)
                bound = directories.ui_proof(view, config)
                return (frame, frame_id) if bound == expected_view and frame_id and frame.url == target.origin + config["frame"] else None
        except Exception:
            return None  # No navigation, request or attempt was needed for this check.

    async def send_directory_file(self, target, config, view, mount, rule, attempt, byte_limit, lane):
        gate = self.gate
        gate._pinned_continuation = None
        capture = file_browser.Capture(gate, target, *mount, rule, byte_limit)
        gate.attempt = gate.log.attempt = attempt
        gate.file_capture, gate.lane, gate.refusal = capture, lane, None
        frame = capture.frame
        args = dict(view=config, action=rule["action"], frame_url=capture.frame_url, total=view.get("total"),
                    visible_ids=config["visible_ids"], attachment_field=config["attachment_field"],
                    row_position=target.source["coordinates"][1], reference_position=target.source["coordinates"][2],
                    parent=target.identity.dimensions["parent"], reference=target.identity.dimensions["reference"][1],
                    id_field=rule["fields"]["id"], version_field=rule["fields"].get("version"),
                    version=target.identity.dimensions["version"][1], method=target.method, path=target.path, query=target.query)
        armed_frame = False
        try:
            async with asyncio.timeout(min(3, gate.timeout)):
                await _alarm(gate.page, gate.engine.province, gate)
                if gate.closed or gate.user_stop.is_set() or gate.engine.state.control().get("stop_all"):
                    return None, gate.reason or "stop_all_requested"
                await frame.evaluate(ARM_JS)
                armed_frame = True
            capture.armed = True
            timeout = files.limits(rule)["timeout_seconds"]
            try:
                async with asyncio.timeout(timeout):
                    capture.clicked = await frame.evaluate(file_browser.CLICK, args) is True
                    capture.click_checked.set()
                    if not capture.clicked:
                        capture.reason = "directory_file_native_control_unverified"
                    else:
                        await capture.done.wait()
            except TimeoutError:
                capture.reason = capture.reason or (file_browser.UNKNOWN if capture.sequence is not None else "directory_file_target_not_sent")
            await asyncio.sleep(0)
            await gate.wait_idle()
            await _alarm(gate.page, gate.engine.province, gate)
            return capture.answer, capture.reason or gate.refusal or gate.reason
        finally:
            # With the capture still installed, drain late routes before
            # returning ownership of the request journal to ordinary work.
            capture.armed = False
            capture.click_checked.set()
            try:
                if armed_frame and not frame.is_detached():
                    await frame.evaluate(DISARM_JS)
            finally:
                await gate.wait_idle()
                gate.attempt = gate.log.attempt = gate.file_capture = None

    async def _remount_entry(self, request, event):
        """Reload the owned entry through the same navigation gate, if already there."""
        gate = self.gate
        if gate.user_stop.is_set() or gate.engine.state.control().get("stop_all"):
            gate.stop("production_interrupted", block=False)
        if gate.closed:
            return
        entry = request[NAVIGATION_KEY]["entry"]
        url = gate.page.url
        if not gate.navigation_registration.same_route(url, entry, gate.origin):
            return
        trace = gate.legacy_default_remount if event == LEGACY_DEFAULT_REMOUNT else None
        legacy_maximum = trace.entry_max_seconds if trace is not None else None
        timeout = legacy_maximum if legacy_maximum is not None else gate.timeout
        maximum = gate.navigation_registration.production_entry_remount_max_seconds
        if legacy_maximum is not None:
            maximum = legacy_maximum
        if gate.entry_remount_cdp is not None and maximum is not None:
            remount = await gate.entry_evidence(request, url)
            if gate.closed or gate.user_stop.is_set():
                return
            if gate.page.url != url:
                raise TimeoutError()  # The frame tree no longer describes the planned reload.
            gate.entry_remount = remount
        try:
            async with gate.navigation("entry", request):
                gate.record(event)
                try:
                    if gate.entry_remount is None:
                        await gate.page.reload(wait_until="domcontentloaded", timeout=timeout * 1000)
                        return
                    # An unfinished script can report no bytes until its download
                    # ends. Legacy defaults get the full budget before checking.
                    evidence = await gate.entry_remount.reload(gate.page, timeout, maximum, gate.record)
                    if evidence and not gate.closed:
                        gate.stop(STATIC_ASSETS_SLOW, block=False)
                        if legacy_maximum is not None:
                            evidence.update(trace.pending_static_facts())
                        gate.record("production_entry_static_assets_slow", reason=STATIC_ASSETS_SLOW, **evidence)
                except Exception:
                    if trace is not None:
                        trace.snapshot_pending_scripts()
                    raise
        finally:
            gate.entry_remount = None

    def _legacy_frame_snapshot(self, request):
        gate = self.gate
        plan = request[NAVIGATION_KEY]
        disclosure = plan.get("disclosure")
        try:
            matches = [frame for frame in gate.page.frames if not frame.is_detached()
                       and (disclosure is None or (frame == gate.page.main_frame) == disclosure)
                       and gate.navigation_registration.same_route(frame.url, request["frame"], gate.origin)]
        except Exception:
            return {}, None
        unique = len(matches) == 1
        return {"report_frame_exists": bool(matches), "report_frame_unique": unique}, matches[0] if unique else None

    async def _record_legacy_preparation_failure(self, trace, request):
        gate = self.gate
        fault = trace.preparation_fault
        frame_facts, frame = self._legacy_frame_snapshot(request)
        snapshot = {}
        if frame is not None:
            try:
                async with asyncio.timeout(min(1, gate.timeout)):
                    snapshot = await frame.evaluate(LEGACY_COMPONENT_FACTS, {"component": request["component"],
                        "match": request.get("match"), "menuSHA": request[NAVIGATION_KEY].get("menu_sha256")})
            except Exception:
                pass  # A read-only diagnostic must not replace the original fault.
        facts = {**preparation_facts(snapshot), **preparation_facts(fault.detail.get("pinned_preparation"))}
        safe_facts = {**frame_facts, **{key: value for key, value in facts.items() if type(value) in (bool, int)}}
        safe_facts.setdefault("model_checked", False)
        if safe_facts.get("report_frame_exists") is False:
            safe_facts.setdefault("mount_ready", False)
        if "component_view_id_matches_menu" in safe_facts:
            safe_facts.setdefault("menu_matches_view", safe_facts["component_view_id_matches_menu"])
        if trace.entry_max_seconds is not None and fault.code in ("prepare_step_timeout", "prepare_wait_timeout"):
            safe_facts.update(trace.pending_static_facts())
        gate.record_legacy_default_diagnostic("production_legacy_default_preparation_failed",
            stage=trace.preparation_stage, fault_code=fault.code, **safe_facts)

    async def _invoke_legacy_default(self, trace, request):
        gate = self.gate
        trace.preparation_stage = "prepare_component"
        gate.record_legacy_default_diagnostic("production_legacy_default_invoke_started", stage="invoke")
        try:
            await self.native.invoke(request)
        except (Exception, asyncio.CancelledError) as error:
            code = None
            if isinstance(error, Fault) and isinstance(error.code, str) and STATE_CODE.fullmatch(error.code):
                code = error.code
                if (trace.preparing
                        and (code in gate.navigation_registration.production_preparation_faults
                             or code in LEGACY_PREPARATION_FAILURES)):
                    trace.preparation_fault = error
                    if code in ("prepare_step_timeout", "prepare_wait_timeout"):
                        trace.snapshot_pending_scripts()
            elif trace.preparing and isinstance(error, TimeoutError):
                trace.preparation_fault = Fault("prepare_wait_timeout", "local")
                trace.snapshot_pending_scripts()
            outcome = "cancelled" if isinstance(error, asyncio.CancelledError) else "failed"
            gate.record_legacy_default_diagnostic("production_legacy_default_invoke_finished", stage="invoke",
                                                  outcome=outcome, fault_code=code)
            raise
        else:
            trace.preparation_stage = "target_start"
            gate.record_legacy_default_diagnostic("production_legacy_default_invoke_finished", stage="invoke",
                                                  outcome="returned", fault_code=None)

    def _record_legacy_target_not_sent(self, trace):
        self.gate.record_legacy_default_diagnostic("production_legacy_default_target_not_sent", stage="target_start",
            unplanned_requests=trace.unplanned_requests, unplanned_path_prefixes=sorted(trace.path_prefixes),
            first_unplanned_ms=trace.first_unplanned_ms,
            **(trace.pending_static_facts() if trace.entry_max_seconds is not None else {}))

    async def _directory_view(self, request):
        gate = self.gate
        config, response = request[directories.REQUEST_KEY], gate.reply
        wanted = directories.response_ids(response.body, config)
        view = {}
        try:
            async with asyncio.timeout(3):
                while True:
                    try:
                        view = directories.ui_proof(await self.native.directory_view(config), config)
                        if wanted is None or view["ids_sha256"] == wanted:
                            break
                    except directories.NativeEvidenceError as error:
                        # The page may still be applying the completed response.
                        view = {"reason": error.code}
                    await asyncio.sleep(.1)
        except Exception:
            pass  # The finished HTTP answer is still retained for review.
        await gate.wait_idle()
        self._check_guard_request_gone()
        if gate.blocked or gate.failed_request:
            raise gate.result_fault("production_gate_blocked")
        directories.native_proof(gate.engine.ledger, gate.attempt, gate.log.run, gate.target_sequence, response.body, view)

    async def _settled_native_directory(self, request, *, require_empty=False):
        gate = self.gate
        armed = gate._pinned.armed
        if gate.reply.status != 200 or armed is None or (require_empty and armed.attempt != gate.attempt):
            return None
        try:
            async with asyncio.timeout(min(5, gate.timeout)):
                while not (gate.blocked or gate.failed_request or gate.user_stop.is_set()):
                    proof = await gate.read_native_mount("after", gate._pinned.native_mount)
                    if (gate._native_model(proof, page=request["args"][1], after=True)
                            and (not require_empty or directory_empty.ui_empty(proof["empty_ui"]))
                            and await gate._pinned.page_trace.same_document()):
                        await gate.wait_idle()
                        if gate._ownership_ready():
                            return proof
                        return None
                    await asyncio.sleep(.1)
        except Exception:
            pass  # The completed body goes to quarantine if the UI cannot corroborate it.

    def _preparation_unsent(self, request, fault=None):
        gate = self.gate
        if (not request.get(NAVIGATION_KEY) or (fault is not None and (fault.category != "local"
                or fault.http_status is not None or fault.business_status is not None or fault.body is not None))
                or gate.blocked or gate.error is not None or gate.refusal or gate.stage is not None
                or gate.target_sent or gate.inflight):
            return False
        if gate._pinned and fault is not None and fault.code == QUERY_HOOK_UNAVAILABLE:
            # The mode waits inside the armed component call for its check.
            # A failed check can still settle only if the journal proves no send.
            return not gate.closed and gate.target is None and self._target_unsent_evidence(request)
        required_aborts = []
        if fault is not None and fault.code == REQUEST_OUTSIDE_SCOPE:
            if (fault.code not in gate.navigation_registration.production_preparation_faults
                    or gate.reason != REQUEST_OUTSIDE_SCOPE or gate.scope_rejection_sequence is None
                    or gate.operation is None or gate.operation[1] is not request):
                return False
            rejection = {"run": gate.log.run, "sequence": gate.scope_rejection_sequence, "reason": REQUEST_OUTSIDE_SCOPE}
            if gate.target is None:
                rejection["method"] = request["method"]
            else:
                if not gate.navigation_registration.production_suppress_initial_defaults or gate.target_sequence is None:
                    return False
                # The selected target may still be waiting for the send slot when a duplicate closes the gate.
                required_aborts.append({"run": gate.log.run, "sequence": gate.target_sequence, "method": request["method"]})
            required_aborts.append(rejection)
        elif (gate.closed or gate.operation is not None or gate.target is not None or (fault is not None
              and fault.code not in gate.navigation_registration.production_preparation_faults
              and not (directories.REQUEST_KEY in request and fault.code == directories.MODEL_MISMATCH))):
            return False
        try:
            return (not gate.engine.state.blocked() and unsent_target_evidence(
                gate.engine.ledger.db, gate.attempt, request["path"], required_target_aborts=required_aborts) is not None)
        except (OSError, ValueError, sqlite3.Error):
            return False

    def _target_start_timeout(self):
        value = getattr(self.gate.navigation_registration, "production_target_start_timeout_seconds", None)
        return value if type(value) in (int, float) and value > 0 else None

    async def _option_list_deferral(self, request, fault):
        gate = self.gate
        lists = gate.multi_option_lists
        if lists.configs:
            if fault.code not in (OPTION_LIST_EMPTY_FAULT, OPTION_NOT_LISTED_FAULT, OPTION_CONTROL_CHANGED):
                return None
            sources = await gate.current_missing_options(request)
            if (not sources or gate.user_stop.is_set() or gate.engine.state.control().get("stop_all")
                    or not self._preparation_unsent(request, fault)):
                return None
            code, reason, first = missing_options(sources)
            if reason == OPTION_NOT_LISTED and fault.code == OPTION_LIST_EMPTY_FAULT:
                return None  # Nonempty wire lists do not corroborate an empty form.
            if not lists.record_reuse(sources, request["path"]):
                return None
            return OptionListDeferred(code, reason, first.wire, request["path"], first.payload, lists=sources)
        if (source := gate.option_list_reuse) and gate._latest_list_request is None:
            config = gate.option_list
            code, reason = ((OPTION_LIST_EMPTY_FAULT, OPTION_LIST_EMPTY) if source.empty
                            else (OPTION_NOT_LISTED_FAULT, OPTION_NOT_LISTED))
            if (source.mount is not gate._list_mount or fault.code != code
                    or option_list_reason(source.payload, config) != reason):
                return None
            try:
                wire = completed_option_list(gate.engine.ledger.db, source.attempt, config["path"], gate.log.run, source.sequence)
                if wire is None or not witnessed_option_list_source(
                        gate.instance, wire, config, source.fields["response_sha256"], start=source.start, reused_by=gate.attempt,
                        empty=source.empty, target_path=request["path"]):
                    return None
            except (OSError, ValueError, sqlite3.Error):
                return None
            return OptionListDeferred(code, reason, wire, request["path"], source.payload)
        if gate.option_list_response is None or gate.option_list_log_start is None:
            return None
        sequence, reason, payload = gate.option_list_response
        # A later dated list supersedes an earlier one even if it cannot prove a deferral.
        if sequence != max(gate.option_list_sequences, default=None):
            return None
        if reason == OPTION_LIST_EMPTY and fault.code == OPTION_LIST_EMPTY_FAULT:
            code = OPTION_LIST_EMPTY_FAULT
        elif reason == OPTION_NOT_LISTED and fault.code in (OPTION_NOT_LISTED_FAULT, OPTION_CONTROL_CHANGED):
            # Older bindings use one control error for missing, duplicate, and
            # disabled options. Only the exact dated wire list proves absence.
            code = OPTION_NOT_LISTED_FAULT
        else:
            return None
        config = gate.option_list
        target_path = request["path"]
        if config["path"] == target_path:
            return None
        db = gate.engine.ledger.db
        earlier = gate.option_list_sequences - {sequence}
        try:
            wire = completed_option_list(db, gate.attempt, config["path"], gate.log.run, sequence)
            if (wire is None or any(completed_option_list(db, gate.attempt, config["path"], gate.log.run, seq) is None
                                    for seq in earlier)):
                return None
            digest = hashlib.sha256(payload).hexdigest()
            if not witnessed_option_list(gate.instance, wire, config, target_path, digest,
                                         earlier=earlier, start=gate.option_list_log_start):
                return None
        except (OSError, ValueError, sqlite3.Error):
            return None
        if reason == OPTION_LIST_EMPTY:
            gate._remember_empty_option_list(wire, payload, digest)
        return OptionListDeferred(code, reason, wire, target_path, payload)

    async def _option_list_refresh_result(self, request, fault):
        gate, target_path = self.gate, request["path"]
        code = fault.code if fault else None
        if code not in (None, OPTION_LIST_EMPTY_FAULT, OPTION_NOT_LISTED_FAULT, OPTION_CONTROL_CHANGED):
            return None

        state = gate.engine.state

        def can_settle():
            return (not gate.user_stop.is_set() and not _option_list_refresh_paused(state, gate._collecting_dataset)
                    and self._preparation_unsent(request, fault))

        if not can_settle():
            return None
        lists = gate.multi_option_lists
        if lists.configs:
            if not await gate._current_option_list_mount(request, require_visible=True) or not can_settle():
                return None
            # A missing representative does not matter if both fresh rosters
            # are nonempty. The usual collector will evaluate each choice.
            missing = lists.checked_missing()
            if missing and all(source.wire["attempt_id"] == gate.attempt for source in missing):
                _, reason, first = missing_options(missing)
                if reason == OPTION_LIST_EMPTY:
                    return OptionListDeferred(OPTION_LIST_EMPTY_FAULT, reason, first.wire, target_path,
                                              first.payload, lists=missing, refresh=True)
            if code != OPTION_LIST_EMPTY_FAULT and (code is None or missing):
                if sources := lists.checked_nonempty():
                    source = sources[0]
                    return OptionListDeferred(option_retry.FINISHED, None, source.wire, target_path,
                                              source.payload, lists=sources, refresh=True, positive=True)
            return None
        if gate._retry_option_list_response is None or gate.option_list_log_start is None:
            return None
        sequence, payload, mount, nonempty = gate._retry_option_list_response
        config = gate.option_list
        if nonempty and (code == OPTION_LIST_EMPTY_FAULT
                         or code is not None and option_list_reason(payload, config) != OPTION_NOT_LISTED):
            return None
        probe = await gate._read_option_list_mount(mount.frame, request, config["period"], require_visible=True)
        if probe != (mount.menu_sha256, mount.view, True):
            return None
        if (not can_settle() or mount is not gate._list_mount or sequence != gate._latest_list_request
                or sequence != max(gate.option_list_sequences, default=None)):
            return None
        db = gate.engine.ledger.db
        earlier = gate.option_list_sequences - {sequence}
        try:
            wire = completed_option_list(db, gate.attempt, config["path"], gate.log.run, sequence)
            if (wire is None or any(completed_option_list(db, gate.attempt, config["path"], gate.log.run, seq) is None
                                    for seq in earlier) or not witnessed_option_list(
                      gate.instance, wire, config, target_path, hashlib.sha256(payload).hexdigest(),
                      earlier=earlier, start=gate.option_list_log_start)):
                return None
        except (OSError, ValueError, sqlite3.Error):
            return None
        if nonempty:
            return OptionListDeferred(option_retry.FINISHED, None, wire, target_path, payload, mount=mount, refresh=True, positive=True)
        gate._remember_empty_option_list(wire, payload, hashlib.sha256(payload).hexdigest())
        return OptionListDeferred(OPTION_LIST_EMPTY_FAULT, OPTION_LIST_EMPTY, wire, target_path, payload, mount=mount, refresh=True)

    def _target_unsent_evidence(self, request):
        gate = self.gate
        if gate.target_sent or gate.inflight:
            return False
        try:
            return unsent_target_evidence(gate.engine.ledger.db, gate.attempt, request["path"]) is not None
        except (OSError, ValueError, sqlite3.Error):
            return False

    def _pinned_preparation_pending(self, code, browser=None):
        gate = self.gate
        detail = gate._pinned.preparation.detail(code, gate._query_mount is not None, browser)
        if gate.empty_directory_home:
            detail["directory_empty_contract"] = gate._ownership_rule.empty_listing
        try:
            gate.record("production_directory_preparation_failed", dataset=gate._collecting_dataset,
                        reason=ownership.PENDING, **detail)
        except ValueError:
            return gate.result_fault("observation_evidence_write_failed")
        return Fault(ownership.PENDING, "local", unsent=True, detail=detail)

    def _check_guard_request_gone(self):
        gate = self.gate
        if not gate.blocked and gate.reason == CANCELLED_BY_NAVIGATION:
            if not gate.guard_request_gone_drained():
                raise gate.result_fault("observation_unknown_request")
            gate.target_start_timeout_pending = True
            raise NavigationRequestCancelled(gate.attempt, gate.target_sent or gate.entry_cancelled_target)
        if gate.reason != GUARD_REQUEST_GONE or gate.blocked:
            return
        if not gate.guard_request_gone_drained():
            raise gate.result_fault("observation_unknown_request")
        gate.guard_request_gone_pending = True
        raise BrowserGuardRequestGone(gate.attempt, unsent=gate.guard_entry_unsent())

    async def _check_after_entry_stop(self):
        gate = self.gate
        # The main document can commit between reading the frame list and
        # checking it. Retry only the browser's transient context loss.
        async with asyncio.timeout(min(2, gate.timeout)):
            while True:
                try:
                    await _alarm(gate.page, gate.engine.province, gate)
                    return
                except Exception as error:
                    if "Execution context was destroyed" not in str(error):
                        raise
                    await asyncio.sleep(.05)

    async def _wait_for_target(self):
        gate = self.gate
        if gate.closed or gate.blocked or gate.failed_request is not None or gate.reply is not None:
            return
        timeout = self._target_start_timeout()
        if (timeout is None or gate.target_sent or gate._target_started.is_set()
                or gate.ready.is_set()):
            await gate.ready.wait()
            return
        try:
            await asyncio.wait_for(gate._target_started.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            # A request can win the race with the timer. Once it is admitted,
            # its normal response timeout owns the operation.
            if gate.target_sent or gate._target_started.is_set() or gate.ready.is_set():
                await gate.ready.wait()
                return
            if trace := gate.legacy_default_remount:
                trace.snapshot_pending_scripts()
            # Close before draining so a late target cannot reach the site.
            # Return without yielding: send() owns the drain and journal check.
            gate.stop(TARGET_NOT_SENT, block=False)
            return
        await gate.ready.wait()

    async def send(self, request):
        gate = self.gate
        refresh = request.get(option_retry.REQUEST_KEY)
        if refresh:
            # The normal Engine attempt has passed ownership, budget and pacing.
            # Bind it here before the first browser action. A crash cannot cause
            # a second combination to spend the same retry slot.
            if (gate.closed and not gate.awaiting_target_reopen or gate.user_stop.is_set()
                    or gate.engine.state.control().get("stop_all")):
                raise Fault(gate.reason or "production_interrupted", "local", unsent=True)
            dataset, period = request["_production_collecting_dataset"], refresh["period"]
            spec = gate.engine.province.datasets()[dataset]
            policy = option_retry.rule(gate.navigation_registration, spec)
            if (not policy or _option_list_refresh_paused(gate.engine.state, dataset)
                    or not option_retry.reserve(gate.engine.ledger, request["_pmos_attempt"], spec, period, policy)):
                raise Fault(option_retry.NOT_DUE, "local", unsent=True)
        gate.reopen_for_operation()
        if gate.closed:
            raise Fault(gate.reason or "province_blocked", "unknown", unsent=True)
        gate.begin_operation(request, suppress_initial_defaults=gate.navigation_registration.production_suppress_initial_defaults)
        gate.attempt = gate.log.attempt = request["_pmos_attempt"]
        gate.lane = request.get("_production_lane")
        gate.refusal = None
        gate.recheck_source_attempt = request.get("_pmos_sampling_recheck")
        gate.settled_recollection = request.get("_pmos_settled_recollection")
        trace = None

        async def invoke(first, dirty, pinned, event):
            if event:
                await self._remount_entry(request, event)
                if trace is not None:
                    trace.ended = gate.clock()
                    frame_facts, _ = self._legacy_frame_snapshot(request)
                    try:
                        frame_facts["same_route"] = gate.navigation_registration.same_route(gate.page.url, plan["entry"], gate.origin)
                    except Exception:
                        pass
                    gate.record_legacy_default_diagnostic("production_legacy_default_remount_returned", stage="entry",
                        closed=bool(gate.closed), refusal=bool(gate.refusal), **frame_facts)
                if gate.closed or gate.refusal:
                    return
                if not first and not dirty and not pinned:
                    self._static_option_may_be_selected = False
            if request.get("_production_static_option"):
                # The page may change selection even if the query never sends.
                self._static_option_may_be_selected = True
                if dirty:
                    gate.engine.state.remove("directory_view_dirty")  # The remount already restored the directory model.
            if directories.REQUEST_KEY in request:
                gate.engine.state.write("directory_view_dirty", True)
            if refresh:
                await self.native.prepare_component(request)
                if dirty and not (gate.closed or gate.refusal):
                    gate.engine.state.remove("directory_view_dirty")
                return  # The target stays disarmed, even if its choice now exists.
            # Avoid even entering the navigator for an already proved absent
            # choice. The ordinary drain and final evidence check still run.
            if (gate.multi_option_lists.configs and not gate.user_stop.is_set() and not gate.engine.state.control().get("stop_all")
                    and (sources := await gate.current_missing_options(request, before_navigation=True))):
                raise Fault(missing_options(sources)[0], "local", unsent=True)
            if trace is not None:
                await self._invoke_legacy_default(trace, request)
            else:
                await self.native.invoke(request)
            if dirty and not (gate.closed or gate.refusal):
                gate.engine.state.remove("directory_view_dirty")
            gate.pinned_preparation_stage("target_start")
            return await self._wait_for_target()

        resume_after_scope_rejection = False
        try:
            directory = directories.REQUEST_KEY in request
            plan = request.get(NAVIGATION_KEY)
            dirty = not directory and plan and gate.engine.state.read("directory_view_dirty")
            first = directory and request[directories.REQUEST_KEY]["page"] == 1
            # Revisit the entry so the native leaf can load this attempt's
            # configuration instead of retaining the previous selection.
            pinned = gate.response_pinned and gate._ownership_config is None
            event = None
            if refresh or first or dirty or pinned or (
                    request.get("_production_legacy_default") and self._static_option_may_be_selected):
                event = ("production_option_list_retry_remount" if refresh else "production_directory_default_remount"
                         if first or dirty else "production_directory_configuration_remount" if pinned
                         else LEGACY_DEFAULT_REMOUNT)
            legacy_maximum = None
            if event == LEGACY_DEFAULT_REMOUNT:
                paths = {request["path"], *gate.multi_option_lists.configs}
                if gate.option_list:
                    paths.add(gate.option_list["path"])
                legacy_maximum = gate.navigation_registration.production_legacy_default_remount_max_seconds
                trace = gate.legacy_default_remount = LegacyDefaultRemountTrace(
                    gate.attempt, frozenset(paths), entry_max_seconds=legacy_maximum)
            drain_seconds = gate.navigation_registration.production_entry_drain_seconds
            same_entry = event and plan and gate.navigation_registration.same_route(gate.page.url, plan["entry"], gate.origin)
            extra = (drain_seconds or 0) if same_entry or legacy_maximum is not None else 0
            if legacy_maximum is not None:
                extra += max(0, legacy_maximum - gate.timeout)
            elif (same_entry and gate.entry_remount_cdp is not None
                  and (maximum := gate.navigation_registration.production_entry_remount_max_seconds) is not None):
                extra += max(0, maximum - gate.timeout)
            if gate.recheck_source_attempt is not None:
                gate.record("production_sampling_recheck", purpose=rechecks.PURPOSE, source_attempt_id=gate.recheck_source_attempt)
            if gate.settled_recollection is not None:
                gate.record("production_settled_recollection", source_attempt_id=gate.settled_recollection)
            if same_entry and drain_seconds is not None:
                gate.begin_entry_drain()
            operation = asyncio.create_task(invoke(first, dirty, pinned, event))
            stopped = asyncio.create_task(gate.stopped.wait())
            user_stop = asyncio.create_task(gate.user_stop.wait())
            try:
                stages = gate.navigation_registration.preparation_stages(request)
                done = await gate.wait_operation(operation, stopped, user_stop, preparation_stages=stages,
                                                 extra_preparation_seconds=extra)
                if operation not in done and gate.user_stop.is_set():
                    gate.stop("production_interrupted", block=False)
                if not done and trace is not None:
                    trace.snapshot_pending_scripts()
                    if trace.preparing:
                        trace.preparation_fault = Fault("prepare_wait_timeout", "local")
                if (not done and (gate.uses_query_hook(request) or gate.unhooked_foreign_rejected)
                        and not (gate.target_sent or gate.refusal)):
                    gate.stop(TARGET_NOT_SENT, block=False)
            finally:
                # Cancel the page call and its waiters before validating evidence.
                if gate.reason == REQUEST_OUTSIDE_SCOPE:
                    await gate.wait_idle()
                await _cancel(operation)
                await _cancel(stopped)
                await _cancel(user_stop)
            if operation in done and not operation.cancelled() and isinstance(operation.exception(), EntryDrainTimeout):
                # This attempt never loaded a document. A prior request keeps
                # its existing observer and deadline; do not cancel it here.
                await operation
            await asyncio.sleep(0)
            await gate.wait_idle()
            if trace is not None and trace.preparation_fault is not None:
                await self._record_legacy_preparation_failure(trace, request)
            if gate._guard_entry_document or gate.reason == STATIC_ASSETS_SLOW:
                await self._check_after_entry_stop()
            elif gate.refusal != "production_site_unavailable":
                await _alarm(gate.page, gate.engine.province, gate)
            if gate.reason == REQUEST_OUTSIDE_SCOPE:
                await gate.wait_idle()  # Drain CDP callbacks before lifting the temporary stop.
            self._check_guard_request_gone()
            if gate.blocked or gate.failed_request:
                raise gate.result_fault("production_gate_blocked")
            if gate.reply is not None:
                if directories.REQUEST_KEY in request:
                    await self._directory_view(request)
                if gate.requires_configuration_column:
                    await gate.wait_idle()
                    mode = gate._ownership_rule.empty_listing
                    checked_empty = gate.empty_directory_home and directory_empty.shape(gate.reply.body, mode, request["args"][2]) is not None
                    checked = (await self._settled_native_directory(request, require_empty=checked_empty)
                               if checked_empty or gate.member_directory else None)
                    empty = (directory_empty.receipt(gate.reply.body, mode, checked, gate._pinned.armed.response_sha256)
                             if checked_empty and checked is not None else None)
                    self._check_guard_request_gone()
                    if gate.blocked or gate.failed_request:
                        raise gate.result_fault("production_gate_blocked")
                    if not gate.member_directory or checked is not None:
                        gate.finish_configuration_pinned_target(request, empty=empty)
                return gate.reply
            reason = gate.refusal or gate.reason
            if reason in DEFERRED:
                raise Fault(reason, "local", unsent=reason == "production_site_unavailable" or not gate.target_sent)
            if reason == REQUEST_OUTSIDE_SCOPE:
                detail = {PREPARATION_RECHECK_UNSENT: True} if gate.recheck_source_attempt is not None else None
                fault = Fault(reason, "local", unsent=True, detail=detail)
                if not self._preparation_unsent(request, fault):
                    raise Fault(reason, "unknown")
                resume_after_scope_rejection = not gate.user_stop.is_set()
                raise fault
            if reason in (TARGET_NOT_SENT, ownership.PENDING, STATIC_ASSETS_SLOW):
                if not self._target_unsent_evidence(request):
                    gate.stop("observation_unknown_request")
                    raise Fault("observation_unknown_request", "network")
                # Keep rejecting late requests until the next operation can reopen.
                gate.target_start_timeout_pending = True
                if gate._pinned and reason != STATIC_ASSETS_SLOW and (reason == ownership.PENDING
                                     or gate.requires_configuration_column and not gate._ownership_ready()):
                    raise self._pinned_preparation_pending(reason)
                raise Fault(reason, "local", unsent=True)
            if operation in done:
                try:
                    await operation
                except Fault as fault:
                    if (gate.empty_directory_configuration_changed and fault.code == NEW_DIRECTORY_COLUMN
                            and self._target_unsent_evidence(request)):
                        raise self._pinned_preparation_pending(fault.code) from fault
                    leaf_failure = fault.code in LEAF_FAILURES and gate.navigation_registration.reviewed_disclosure_navigation
                    if leaf_failure and not self._target_unsent_evidence(request):
                        gate.stop("observation_unknown_request")
                        raise gate.result_fault("observation_unknown_request") from fault
                    if (gate._pinned and not gate.refusal and (gate.requires_configuration_column
                            or gate._pinned.expected_pager is not None or fault.code == "heilongjiang_report_selection_not_ready"
                            or leaf_failure)
                            and (leaf_failure or fault.code in gate.navigation_registration.production_preparation_faults)
                            and fault.category == "local" and fault.http_status is None and fault.business_status is None
                            and fault.body is None and self._target_unsent_evidence(request)):
                        raise self._pinned_preparation_pending(fault.code, fault.detail.get("pinned_preparation")) from fault
                    if refresh:
                        if refreshed := await self._option_list_refresh_result(request, fault):
                            raise refreshed from fault
                        self._check_guard_request_gone()
                        if gate.blocked or gate.failed_request:
                            raise gate.result_fault("production_gate_blocked") from fault
                        if self._preparation_unsent(request, fault):
                            raise Fault(fault.code, "local", unsent=True, detail=fault.detail) from fault
                        raise
                    if ((not fault.unsent or gate.recheck_source_attempt is not None
                         or gate.option_list_response is not None or gate.option_list_reuse is not None
                         or gate.multi_option_lists.configs)
                            and self._preparation_unsent(request, fault)):
                        if deferral := await self._option_list_deferral(request, fault):
                            raise deferral from fault
                        self._check_guard_request_gone()
                        if gate.blocked or gate.failed_request:
                            raise gate.result_fault("production_gate_blocked") from fault
                        detail = dict(fault.detail)
                        if gate.recheck_source_attempt is not None:
                            detail[PREPARATION_RECHECK_UNSENT] = True
                        raise Fault(fault.code, "local", unsent=True, detail=detail) from fault
                    raise
                if refresh:
                    if refreshed := await self._option_list_refresh_result(request, None):
                        raise refreshed
                    self._check_guard_request_gone()
                    if gate.blocked or gate.failed_request:
                        raise gate.result_fault("production_gate_blocked")
                    if self._target_unsent_evidence(request):
                        raise Fault(option_retry.UNPROVED, "local", unsent=True)
            if gate.target_sent:
                gate.stop("observation_unknown_request")
                raise Fault("observation_unknown_request", "network")
            if gate.requires_configuration_column and not gate._ownership_ready() and self._target_unsent_evidence(request):
                raise self._pinned_preparation_pending(TARGET_NOT_SENT)
            raise Fault(gate.reason or TARGET_NOT_SENT, "local", unsent=True)
        except (Exception, asyncio.CancelledError) as error:
            if isinstance(error, Fault):
                if trace is not None and error.code == TARGET_NOT_SENT:
                    self._record_legacy_target_not_sent(trace)
                if (gate.recheck_source_attempt is not None and error.code not in DEFERRED
                        and not isinstance(error, (BrowserGuardRequestGone, NavigationRequestCancelled, EntryDrainTimeout))
                        and error.code != STATIC_ASSETS_SLOW
                        and not error.detail.get(PREPARATION_RECHECK_UNSENT)):
                    gate.stop(error.code, block=False)
                raise
            if driver_gone(error) and gate.target_sent:
                gate.stop("observation_unknown_request")
                raise DriverLost("production_driver_lost") from None
            if gate.target_sent:
                gate.stop("observation_unknown_request")
                raise Fault("observation_unknown_request", "network") from None
            if gate.reason in (GUARD_REQUEST_GONE, STATIC_ASSETS_SLOW):
                gate.stop("observation_unknown_request", source="browser_guard")
                raise gate.result_fault("observation_unknown_request") from None
            if gate.reason == REQUEST_OUTSIDE_SCOPE:
                # Failed state or page inspection cannot certify recovery.
                raise Fault(REQUEST_OUTSIDE_SCOPE, "unknown") from None
            if gate.recheck_source_attempt is not None:
                gate.stop(TARGET_NOT_SENT, block=False)
            if trace is not None:
                self._record_legacy_target_not_sent(trace)
            raise Fault(TARGET_NOT_SENT, "local", unsent=True) from None
        finally:
            traces = (gate._pinned.page_trace, gate._pinned.configuration_trace) if gate._pinned else ()
            gate.attempt = gate.log.attempt = None
            gate.legacy_default_remount = None
            gate.entry_draining = False
            gate.operation = gate.target = gate.reply = None
            gate.recheck_source_attempt = None
            gate.settled_recollection = None
            gate.option_list = gate.option_list_response = None
            gate.option_list_reuse = None
            gate.option_list_retry = False
            gate._retry_option_list_response = None
            gate.multi_option_lists.end()
            if gate.empty_directory_home and not gate.member_directory and gate._pinned.native_mount:
                try:
                    await gate.read_native_mount("cleanup")
                except Exception:
                    pass  # This document is no longer used as evidence.
            gate.end_query_hook()
            for trace in filter(None, traces):
                try:
                    await trace.close()
                except Exception as error:
                    try:
                        gate.engine.state.event("production_directory_page_trace_cleanup_error", error_type=type(error).__name__)
                    except OSError:
                        pass  # The page request has already settled.
            if resume_after_scope_rejection:
                gate.reason = None
                gate.closed = False
                gate.stopped.clear()


def _decode(module, spec, period, page, raw, *, period_bound=False, scope=None):
    contract = decoder_contract(spec, period, page, period_bound=period_bound, scope=scope)
    try:
        result = module.decode(raw, contract)
        if not callable(getattr(result, "summary", None)):
            raise ValueError("decoder_result_invalid")
        return result
    except Fault:
        raise
    except Exception:
        raise Fault("production_decode_failed", "site_data") from None


def collection_page_result(result, pagination, cursor):
    if isinstance(result.parsed, ParsedDirectoryEmpty):
        proof = result.parsed.pagination
        if (result.outcome.result != "empty" or cursor["page"] != paging.first_page(pagination)
                or cursor.get("pages") or cursor.get("records") or cursor.get("reported_total", proof["reported_total"]) != proof["reported_total"]):
            raise paging.PagingError("production_directory_empty_page_unverified")
        cursor["reported_total"] = proof["reported_total"]
        return 0, True
    parsed_paging = result.parsed.pagination if result.parsed is not None else None
    if (result.outcome.result == "empty" and parsed_paging and parsed_paging.get("total_basis") == "period_bound_null"
            and cursor["page"] == paging.first_page(pagination) and cursor.get("reported_total", 0) == 0):
        return 0, True
    count, done = paging.page_result(result.response.body, pagination, cursor["page"])
    total = paging.get_path(json.loads(result.response.body), pagination["total"])
    size = pagination.get("page_size", 20)
    index = cursor["page"] - paging.first_page(pagination)
    pages = max(1, (total + size - 1) // size) if type(total) is int and total >= 0 else 0
    if (not pages or index >= pages or count != min(size, max(0, total - index * size))
            or done != (index + 1 == pages) or cursor.get("reported_total", total) != total):
        raise paging.PagingError("production_pagination_total_inconsistent")
    cursor["reported_total"] = total
    return count, done


class ProductionEngine(Engine):
    def __init__(self, province, account_alias, decoder, **kwargs):
        super().__init__(province, None, account_alias=account_alias, decode_response=self._decode_response, **kwargs)
        self.decoder = decoder
        self.gate_registration = registration(province.id)
        self.last_scope_datasets = self.gate_registration.production_last_scope_datasets
        self.last_default_datasets = self.gate_registration.production_last_default_datasets
        self._decode_context = None
        self._directory_ownership = None
        self._directory_snapshot_prefix = None
        self._seed_plan = None
        self._recheck_scope = None
        self._recheck_schema_ready = False
        self._settled_recollection = None
        self._approved_option_scopes = None
        self._directory_context = None
        self._directory_archive = None
        self._directory_file_context = None
        self._option_list_refresh = None
        self._empty_response_resume_at = None

    def acquire(self):
        super().acquire()
        if not self._recheck_schema_ready:
            self.ledger.db.executescript(rechecks.SCHEMA)
            if self.gate_registration.production_early_rechecks:
                early.index_requests(self.ledger)
            if self.last_tier_datasets:
                self.ledger.index_pending_scopes()
            if self.gate_registration.production_option_list_retry:
                self.ledger.db.executescript(option_retry.SCHEMA)
            self._recheck_schema_ready = True

    def seed(self):
        handoff = ensure_receipt(self.ledger, self.province)
        if not self._recheck_schema_ready:
            self.acquire()
        plan = tuple(handoff["scope"]), self._seed_scope(handoff)
        if self._seed_plan != plan:
            self._seeded_on = None
        if self._recheck_scope != plan[0]:
            rechecks.reopen_old_coverage(self.ledger, self.province.datasets(), handoff["scope"])
            self._recheck_scope = plan[0]
        super().seed()
        self._seed_plan = plan

    def _seed_scope(self, handoff):
        if self.ledger.request_budget() is None:
            return set(handoff["scope"])
        return super()._seed_scope(handoff) | (self._approved_scopes().keys() & set(handoff["scope"]))

    def _approved_scopes(self):
        if not self.gate_registration.production_scoped_options:
            return {}
        if self._approved_option_scopes is None:
            from .production_scopes import approved_scopes
            # An approval holds the same owner and worker locks as collection.
            self._approved_option_scopes = approved_scopes(self.ledger)
        return self._approved_option_scopes

    def _seed_scope_items(self, spec):
        options = super()._seed_scope_items(spec)
        if not (self.gate_registration.production_scoped_options and spec.keep_unscoped_legacy):
            return options
        approved = self._approved_scopes().get(spec.id, ())
        return [(key, values) for key, values in options if key in approved]

    def _seed_legacy_periods(self):
        # A sampled period is not a completed listing. Resolve its tombstones
        # page by page through collect(), including previously unselected pages.
        return {}

    def _seed_periods(self, spec, day):
        return annual_periods(spec, day)

    def _session(self):
        session = super()._session()
        # First handoff can provide a keeper directly, or the reviewed province
        # profile can supply it when a short trial omitted those arguments.
        if not session.get("keepalive_dataset") and self.province.session.get("keepalive_dataset"):
            session = {**session, **{key: self.province.session.get(key)
                                   for key in ("keepalive_dataset", "keepalive_period")}}
        return session

    def spacing_wait(self, kind, lane=None, *, minimum_interval=0):
        if self.gate_registration.production_directory_files:
            minimum_interval = max(minimum_interval, self.file_spacing_floor())
        return pacing_wait(self.ledger, self.policy, lane=lane, minimum_interval=minimum_interval)

    def file_spacing_floor(self, rule=None):
        return max(files.last_interval(self.ledger), files.limits(rule)["interval_seconds"] if rule else 0)

    def _decode_response(self, raw):
        period_bound = isinstance(self.transport, ProductionTransport) and self.transport.gate.period_bound
        spec, period, page, scope = self._decode_context
        rule = self._directory_ownership
        if rule is not None:
            digest = ownership.sha(raw)
            proof = self.transport.gate.ownership_reply if isinstance(self.transport, ProductionTransport) else None
            if proof is None or proof[1] != digest:
                reason = "configuration_chain_unproven" if rule.configuration_column or rule.empty_listing else "request_unproven"
                raise Fault(ownership.PENDING, "site_data", detail={"ownership_reason": reason})
            ownership.retain(self.ledger, proof[0], digest, proof[2])
            if rule.empty_listing and (rule.empty_listing == ownership.NO_COLUMN
                    or directory_empty.shape(raw, rule.empty_listing, spec.request["pagination"]["page_size"]) is not None):
                return directory_empty.parse(self.ledger, self.instance, spec, rule, period, page, raw, proof[0], proof[2])
        try:
            parsed = _decode(self.decoder, spec, period, page, raw, period_bound=period_bound, scope=scope)
        except Fault as fault:
            if rule is None:
                raise
            raise Fault(ownership.PENDING, "site_data", detail={"ownership_reason": "decode_failed",
                                                                "decoder_reason": fault.code}) from fault
        if rule is not None:
            decision = None
            if rule.response_pinned:
                # Match the same source rows the normal JSON outcome uses.
                decision = evaluate(spec.response, Response(200, "application/json", raw))
            rule.check_response(raw, parsed, decision)
        return parsed

    def _quarantine_decode_failure(self, kind, attempt, dataset, period, response, outcome, fault):
        pending_ownership = fault.code == ownership.PENDING
        if self._directory_context is not None and not pending_ownership:
            return None  # Engine retains the raw refusal; the scan, not the old dataset queue, is incomplete.
        if (kind != "collect" or response.status != 200 or not response.body or response.parts
                or fault.category not in ("local", "site_data") or fault.unsent):
            return None
        record = self.quarantine.store(dataset, period, response.body, ".bin", scope=f"attempt_{attempt}",
                                       reason=fault.code, failure_stage="ownership" if pending_ownership else "decoder",
                                       **(fault.detail if pending_ownership else {}))
        db = self.ledger.db
        with db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(DECODER_QUARANTINES)
            self.ledger.finish(attempt, "failed", http_status=200, business_status=outcome.business_status,
                               reason=fault.code)
            db.execute("INSERT INTO production_decoder_quarantines VALUES (?,?)", (attempt, record["sha256"]))
            count = db.execute("SELECT COUNT(*) FROM attempts JOIN production_decoder_quarantines q ON q.attempt_id=id "
                               "WHERE finished_at>?", (self.clock() - HOUR,)).fetchone()[0]
        evidence = {"attempt": attempt} if self.gate_registration.accept_any_decoder_quarantine else {}
        self.hold_dataset(dataset, fault.code, "quarantined", **evidence)
        if count > DECODER_QUARANTINES_PER_HOUR:
            self.state.block("production_decoder_quarantine_limit", category="local", keepalive_allowed=False,
                             dataset=dataset, attempt=attempt, decoder_reason=fault.code, quarantines_last_hour=count)
        if pending_ownership:
            self.state.event(ownership.PENDING, dataset=dataset, period=period, attempt=attempt,
                             source_sha256=record["sha256"], **fault.detail)
        return DecoderQuarantined(fault.code, "site_data", http_status=200, business_status=outcome.business_status)

    def _consumed_request_fault(self, kind, request, dataset, period, scope, identity):
        refused = super()._consumed_request_fault(kind, request, dataset, period, scope, identity)
        if (kind != "collect" or identity is None or not self.gate_registration.pause_consumed_with_original
                or self.state.blocked() or self.ledger.unsettled() or pending_requests(self.ledger)):
            return refused
        db = self.ledger.db
        row = db.execute(
            "SELECT a.*,i.identity_key,i.identity_json FROM attempts a LEFT JOIN attempt_identities i ON i.attempt_id=a.id "
            "WHERE a.kind IN ('collect','sample') AND a.id IN ("
            "SELECT id FROM attempts WHERE (dataset,period,scope)=(?,?,?) "
            "UNION SELECT attempt_id FROM attempt_identities WHERE identity_key=?) ORDER BY a.id DESC LIMIT 1",
            (dataset, period, scope, identity.key)).fetchone()
        if (row is None or (row["kind"], row["dataset"], row["period"], row["scope"], row["identity_key"]) !=
                ("collect", dataset, period, scope, identity.key)
                or row["identity_json"] != canonical(identity.document()).decode()
                or row["outcome"] not in ("success", "empty", "failed") or row["http_status"] != 200
                or row["finished_at"] is None or db.execute(
                    "SELECT 1 FROM released_attempts WHERE attempt_id=?", (row["id"],)).fetchone()):
            return refused

        # A finished navigation or an HTTP header alone cannot prove that the target answered.
        sent = db.execute("SELECT * FROM production_requests WHERE attempt_id=? AND charged=1", (row["id"],)).fetchall()
        targets = [wire for wire in sent if (wire["method"], wire["path"]) ==
                   (request.get("method"), urlsplit(request["path"]).path)]
        if (len(targets) != 1 or (targets[0]["http_status"], targets[0]["reason"]) != (200, None)
                or any(wire["outcome"] != "finished" or wire["ended_at"] is None
                       or not row["started_at"] <= wire["started_at"] <= wire["ended_at"] <= row["finished_at"]
                       for wire in sent)):
            return refused

        try:
            entry = dict(row)
            quarantined = row["outcome"] == "failed"
            if quarantined:
                entry["decoder_sha256"] = decoder_original_sha(self.ledger, row["id"])
            raw, _ = read_attempt_original(self.instance.resolve(), self.province.id, entry, quarantined=quarantined)
            if quarantined and classify_envelope(json.loads(raw), 200) is not None:
                return refused
        except (OSError, ValueError, RuntimeError):
            return refused
        task_scope = scope.rpartition(".")[0] if identity.page is not None else scope
        self.hold_dataset(dataset, CONSUMED_IDENTITY, "paused", attempt=row["id"], identity_key=identity.key,
                          period=period, scope=task_scope, attempt_scope=scope, page=identity.page)
        return ConsumedWithOriginal(CONSUMED_IDENTITY, "unknown")

    async def collect(self, spec, period, scope=""):
        if directory_snapshot.registered(self.gate_registration) and scope == "":
            if recovery := directory_snapshot.dataset_plan(self.ledger, spec.id):
                if period == recovery["source_period"]:
                    raise Fault(DATASET_HELD, "local", unsent=True)
                if period == recovery["period"] and (spec.period["kind"] != "snapshot" or not spec.request.get("pagination")):
                    raise self._directory_snapshot_changed(spec, period, scope, 1, directory_recollect.SPEC_CHANGED)
        task = self.ledger.task(spec.id, period, scope) if option_retry.rule(self.gate_registration, spec) else None
        if task is not None and (task["status"], task["reason"]) == ("deferred", OPTION_LIST_EMPTY):
            if task["artifact_sha256"] is not None or self.ledger.consumed(spec.id, period, scope):
                raise Fault(option_retry.NOT_DUE, "local", unsent=True)
            if spec.id in self.dataset_holds():
                raise Fault(DATASET_HELD, "local", unsent=True)
            if not isinstance(self.transport, ProductionTransport):
                raise Fault(option_retry.NOT_DUE, "local", unsent=True)
            self._option_list_refresh = (spec.id, period, scope)
            try:
                return await super().collect(spec, period, scope)
            finally:
                self._option_list_refresh = None
        plan = reopen.plan_for(self.ledger, spec.id, period, scope)
        if (plan is None and early.rule(self.gate_registration, spec) is not None
                and spec.id not in self.dataset_holds()
                and (task := early.next_task(self.ledger, spec, period=period, scope=scope)) is not None):
            plan = early.plan_for(self.ledger, task)
        if plan is None:
            return await super().collect(spec, period, scope)
        source = plan["source_attempt_id"]
        cursor_name = self._page_cursor_name(spec.id, scope)
        cursor = self._read_page_cursor(cursor_name)
        if cursor_matches(cursor, spec.id, period, scope) and cursor.get(reopen.PURPOSE) != source:
            self.state.remove(cursor_name)
        self._settled_recollection = plan
        try:
            return await super().collect(spec, period, scope)
        except (Fault, DriverLost) as fault:
            if "early_recheck" in plan.keys():
                self._finish_early_recheck_failure(plan, fault)
            raise
        finally:
            self._settled_recollection = None

    def _finish_early_recheck_failure(self, plan, fault):
        if getattr(fault, "unsent_retry_scheduled", False):
            return
        last = self.ledger.db.execute(
            "SELECT a.outcome FROM production_settled_recollection_attempts r JOIN attempts a ON a.id=r.attempt_id "
            "WHERE r.source_attempt_id=? ORDER BY a.id DESC LIMIT 1", (plan["source_attempt_id"],)).fetchone()
        reason = fault.code if isinstance(fault, Fault) else "driver_lost"
        if last is not None and last[0] in ("not_sent", "failed", "unknown"):
            status = last[0]
        elif reason in DEFERRED or reason in ("spacing_not_elapsed", "province_blocked", "unsettled_attempt"):
            return
        elif isinstance(fault, Fault) and (fault.unsent or reason.startswith("preflight_deferred:")):
            status = "not_sent"
        elif isinstance(fault, DriverLost) or fault.category in ("network", "unknown"):
            status = "unknown"
        else:
            status = "failed"
        early.finish(self.ledger, plan, status, reason=reason)

    def _skip_consumed(self, spec, period, scope, identity):
        # This is also called by the scheduler's batch skip before collect().
        if self._settled_recollection is not None or (early.rule(self.gate_registration, spec) is not None
                and early.next_task(self.ledger, spec, period=period, scope=scope) is not None):
            return False
        return (reopen.plan_for(self.ledger, spec.id, period, scope) is None
                and super()._skip_consumed(spec, period, scope, identity))

    def _settle_from_sample(self, spec, period, scope, identity):
        return self._settled_recollection is None and super()._settle_from_sample(spec, period, scope, identity)

    def _store_collected(self, spec, period, scope, values, result, **page):
        if self._settled_recollection is not None and "early_recheck" in self._settled_recollection.keys():
            # The response spool already holds each attempt. Do not publish
            # part of a new listing over the old result if a later page fails.
            result.record = {"sha256": hashlib.sha256(result.response.body).hexdigest()}
            return result.record
        return super()._store_collected(spec, period, scope, values, result, **page)

    def _publish_early_recheck(self, plan, spec, period, scope, result, cursor):
        values = spec.scope_values(scope)
        if cursor is None:
            if result.outcome.result == "saved":
                super()._store_collected(spec, period, scope, values, result)
            return
        for page in cursor["pages"]:
            slot = collection_page_scope(scope, page["page"])
            claim = reopen.claimed_attempt(self.ledger, plan["source_attempt_id"], slot)
            if claim is None or claim["outcome"] != "success":
                raise Fault("early_recheck_page_claim_missing", "unknown")
            try:
                record, path = reopen.response_record(self.responses, spec.id, period, claim["id"], "saved")
            except ValueError as error:
                raise Fault(str(error), "unknown") from None
            if record["sha256"] != page["sha256"]:
                raise Fault("early_recheck_page_original_mismatch", "unknown")
            payload = self._verify_retained_page(path, page["sha256"])
            self.archive.store(spec.id, period, payload, ".json", scope=slot, page=page["page"], records=page["records"],
                               **({"scope_values": values} if values else {}))

    def _settle_collected(self, spec, period, scope, result, *, cursor=None, empty_reason=None):
        if isinstance(result.parsed, ParsedDirectoryEmpty):
            empty_reason = result.parsed.semantic_state
        plan = self._settled_recollection
        config = early.rule(self.gate_registration, spec) if plan is None else None
        automatic = plan is not None and "early_recheck" in plan.keys()
        reset_streak = (self.gate_registration.production_option_list_empty_limit
                        and self.ledger._table_exists("production_option_list_deferrals"))
        if plan is None and config is None and not reset_streak:
            super()._settle_collected(spec, period, scope, result, cursor=cursor, empty_reason=empty_reason)
            if (result is not None and result.outcome.result in ("saved", "empty") and scope == ""
                    and spec.id in self.gate_registration.production_legacy_default_unsent_retry_datasets):
                self._clear_legacy_default_retry(spec.id, period, scope)
            return
        with self.ledger.db:
            self.ledger.db.execute("BEGIN IMMEDIATE")
            unchanged = automatic and early.same_content(plan, result, cursor)
            if not unchanged:
                if automatic:
                    self._publish_early_recheck(plan, spec, period, scope, result, cursor)
                super()._settle_collected(spec, period, scope, result, cursor=cursor, empty_reason=empty_reason)
                if plan is not None:
                    reopen.record_replacement(self.ledger, plan)
            if automatic:
                early.finish(self.ledger, plan, "unchanged" if unchanged else "replaced",
                             sha=hashlib.sha256(result.response.body).hexdigest())
            elif config is not None:
                early.register(self.ledger, self.province, spec, period, scope, config, result, cursor)
            if reset_streak:
                self.ledger.db.execute("UPDATE production_option_list_deferrals SET in_streak=0 WHERE in_streak=1 "
                                       "AND attempt_id IN (SELECT id FROM attempts WHERE dataset=? AND reason=?)",
                                       (spec.id, OPTION_LIST_EMPTY_FAULT))
                if scope and self.gate_registration.production_scoped_options:
                    self.ledger.db.execute(
                        "UPDATE production_option_list_deferrals SET in_streak=0 WHERE in_streak=1 AND scope=? "
                        "AND attempt_id IN (SELECT id FROM attempts WHERE dataset=? AND reason=?)",
                        (scope, spec.id, OPTION_NOT_LISTED_FAULT))
                    if self.ledger._table_exists("production_option_scope_holds"):
                        self.ledger.db.execute("DELETE FROM production_option_scope_holds WHERE dataset=? AND scope=?",
                                               (spec.id, scope))
        if (result is not None and result.outcome.result in ("saved", "empty") and scope == ""
                and spec.id in self.gate_registration.production_legacy_default_unsent_retry_datasets):
            self._clear_legacy_default_retry(spec.id, period, scope)

    def _settle_unsent_attempt(self, attempt, fault, *, request, identity, **grants):
        legacy = self._legacy_default_unsent_entry(attempt, fault, request, identity)
        if legacy is not None:
            paused = legacy["streak"] >= LEGACY_DEFAULT_UNSENT_LIMIT
            self._defer_legacy_default_unsent(attempt, legacy, paused=paused)
            fault.legacy_default_unsent_status = "legacy_default_unsent_paused" if paused else "legacy_default_unsent_deferred"
            return
        elif request.get("_production_legacy_default") and identity is not None and getattr(identity, "operation", None) == "query":
            # A protected, answered, or otherwise different failure must not
            # inherit an earlier default-only streak.
            row = self.ledger.db.execute("SELECT dataset,period,scope FROM attempts WHERE id=?", (attempt,)).fetchone()
            if row is not None and row["scope"] == "":
                self._clear_legacy_default_retry(row["dataset"], row["period"], row["scope"])
        if fault.code in self.gate_registration.production_unsent_retry_faults:
            gate = self.transport.gate if isinstance(self.transport, ProductionTransport) else None
            return unsent_retry.settle(self, gate, attempt, fault, request, identity, grants, self._settled_recollection)
        if fault.code == ownership.PENDING and fault.detail.get("directory_empty_contract") in ownership.EMPTY_MODES:
            super()._settle_unsent_attempt(attempt, fault)
            dataset, = self.ledger.db.execute("SELECT dataset FROM attempts WHERE id=?", (attempt,)).fetchone()
            self.hold_dataset(dataset, "unsent:" + ownership.PENDING, "paused", attempt=attempt, **fault.detail)
            return
        limit = self.gate_registration.production_option_list_empty_limit
        if not limit or not isinstance(fault, OptionListDeferred):
            return super()._settle_unsent_attempt(attempt, fault)
        db = self.ledger.db
        row = db.execute("SELECT dataset,period,scope,kind FROM attempts WHERE id=?", (attempt,)).fetchone()
        dataset, period, scope, kind = row
        if fault.refresh and kind == "probe" and self._option_list_refresh == (dataset, period, scope):
            return self._settle_option_list_refresh(attempt, dataset, period, scope, fault)
        if self._decode_context[2] is not None:
            scope = scope.rpartition(".")[0]
        task = self.ledger.task(dataset, period, scope)
        if fault.refresh or kind != "collect" or task is None or task["status"] != "pending" or task["artifact_sha256"] is not None:
            return super()._settle_unsent_attempt(attempt, fault)
        digest = hashlib.sha256(fault.payload).hexdigest()
        if not fault.lists:
            save_bytes(self.instance / "evidence" / digest, fault.payload)
        with db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(OPTION_LIST_DEFERRALS)
            self.ledger.not_sent(attempt, fault.code)
            self.ledger.settle_task(dataset, period, "deferred", scope=scope, reason=fault.reason)
            db.execute("INSERT INTO production_option_list_deferrals "
                       "(attempt_id,scope,request_run,request_sequence,target_path,response_sha256) VALUES(?,?,?,?,?,?)",
                       (attempt, scope, fault.wire["run"], fault.wire["sequence"], fault.target_path, digest))
            if fault.lists:
                db.execute(MULTI_OPTION_LIST_SOURCES)
                db.executemany("INSERT INTO production_option_list_deferral_sources VALUES(?,?,?,?,?,?,?)", (
                    (attempt, source.config["scope_field"], source.wire["run"], source.wire["sequence"], source.digest,
                     source.mount.generation, source.mount.menu_sha256) for source in fault.lists))
            scoped = fault.reason == OPTION_NOT_LISTED
            streak = db.execute("SELECT COUNT(DISTINCT a.period) FROM production_option_list_deferrals d "
                                "JOIN attempts a ON a.id=d.attempt_id WHERE a.dataset=? AND a.reason=? AND d.in_streak=1"
                                + (" AND d.scope=?" if scoped else ""),
                                (dataset, fault.code, *((scope,) if scoped else ()))).fetchone()[0]
            if streak >= limit:
                if scoped:
                    db.execute(OPTION_SCOPE_HOLDS)
                    db.execute("INSERT OR IGNORE INTO production_option_scope_holds VALUES(?,?,?)", (dataset, scope, attempt))
                else:
                    self.hold_dataset(dataset, "option_list_empty_streak", "paused", streak=streak, attempt=attempt)
        fault.deferred = True
        self.state.event("option_list_deferred", dataset=dataset, period=period, scope=scope, attempt=attempt,
                         reason=fault.reason, response_sha256=digest, streak=streak,
                         **({"list_sources": {source.config["scope_field"]: {
                             **option_list_source_reference(source.wire), "response_sha256": source.digest
                         } for source in fault.lists}} if fault.lists else {}),
                         **(option_list_source_reference(fault.wire) if fault.wire["attempt_id"] != attempt else {}))

    def _settle_option_list_refresh(self, attempt, dataset, period, scope, fault):
        if (fault.wire["attempt_id"] != attempt or any(s.wire["attempt_id"] != attempt for s in fault.lists)
                or _option_list_refresh_paused(self.state, dataset)):
            return super()._settle_unsent_attempt(attempt, fault)
        if fault.lists:
            sources = [{**option_list_source_reference(source.wire), **source.fields(), **source.mount.fields(),
                        "scope_field": source.config["scope_field"]} for source in fault.lists]
        else:
            digest = hashlib.sha256(fault.payload).hexdigest()
            save_bytes(self.instance / "evidence" / digest, fault.payload)
            sources = [{**option_list_source_reference(fault.wire), **fault.mount.fields(), "path": fault.wire["path"],
                        "response_sha256": digest}]
        reopened = option_retry.settle(self.ledger, attempt, dataset, period, scope, code=fault.code,
                                        target_path=fault.target_path, empty=not fault.positive, sources=sources)
        if reopened is not None:
            fault.deferred = True
            self.state.event("option_list_rechecked", dataset=dataset, period=period, scope=scope, attempt=attempt,
                             result="nonempty" if fault.positive else "empty", reopened=reopened, sources=sources)

    def _legacy_default_retry_key(self, dataset, period, scope):
        return "\x1f".join((dataset, period, scope))

    def _clear_legacy_default_retry(self, dataset, period, scope):
        retries = self.state.read(LEGACY_DEFAULT_RETRY_STATE, {}) or {}
        key = self._legacy_default_retry_key(dataset, period, scope)
        if key in retries:
            retries.pop(key, None)
            if retries:
                self.state.write(LEGACY_DEFAULT_RETRY_STATE, retries)
            else:
                self.state.remove(LEGACY_DEFAULT_RETRY_STATE)

    def _legacy_default_unsent_entry(self, attempt, fault, request, identity):
        if (fault.code != TARGET_NOT_SENT or fault.category != "local" or not fault.unsent
                or fault.http_status is not None or fault.business_status is not None or fault.body is not None
                or not request.get("_production_legacy_default") or identity is None
                or getattr(identity, "operation", None) != "query"
                or not isinstance(self.transport, ProductionTransport)
                or request.get("_production_collecting_dataset") not in
                self.gate_registration.production_legacy_default_unsent_retry_datasets):
            return None
        row = self.ledger.db.execute("SELECT dataset,period,scope,started_at FROM attempts WHERE id=?", (attempt,)).fetchone()
        if row is None or row["scope"] != "":
            return None
        gate = self.transport.gate
        if (gate is None or gate.target_sent or gate.blocked or gate.error is not None or gate.refusal
                or gate.failed_request is not None or gate.browser_guard_redirects
                or self.state.blocked() or not unsent_target_evidence(
                    self.ledger.db, attempt, request["path"], window=(row["started_at"], self.clock()))):
            return None
        today = datetime.fromtimestamp(self.clock(), periods.CHINA).date()
        key = self._legacy_default_retry_key(row["dataset"], row["period"], row["scope"])
        retries = self.state.read(LEGACY_DEFAULT_RETRY_STATE, {}) or {}
        previous = retries.get(key) or {}
        previous_day = None
        try:
            previous_day = date.fromisoformat(previous.get("beijing_date", ""))
        except (TypeError, ValueError):
            pass
        if previous_day == today:
            streak = max(1, int(previous.get("streak", 1)))
        elif previous_day == today - timedelta(days=1):
            streak = max(1, int(previous.get("streak", 0))) + 1
        else:
            streak = 1
        entry = {"dataset": row["dataset"], "period": row["period"], "scope": row["scope"],
                 "attempt": attempt, "beijing_date": today.isoformat(), "streak": streak}
        if streak < LEGACY_DEFAULT_UNSENT_LIMIT:
            entry["next_beijing_date"] = (today + timedelta(days=1)).isoformat()
        self.state.write(LEGACY_DEFAULT_RETRY_STATE, {**retries, key: entry})
        return entry

    def _defer_legacy_default_unsent(self, attempt, entry, *, paused):
        reason = LEGACY_DEFAULT_UNSENT_PAUSED if paused else LEGACY_DEFAULT_UNSENT_DEFERRED
        with self.ledger.db:
            self.ledger.db.execute("BEGIN IMMEDIATE")
            self.ledger.not_sent(attempt, TARGET_NOT_SENT)
            self.ledger.settle_task(entry["dataset"], entry["period"], "deferred", scope=entry["scope"],
                                    reason=reason)
        if paused:
            self.state.event("production_legacy_default_unsent_escalated", **entry, reason=reason, alert=True)
        else:
            self.state.event(LEGACY_DEFAULT_UNSENT_DEFERRED, **entry)

    def _recollection_response(self, prior, identity, spec, period, scope, request):
        if prior["outcome"] == "not_sent":
            self.hold_dataset(spec.id, "settled_recollection_not_sent", "paused")
            raise Fault("settled_recollection_not_sent", "local", unsent=True)
        if prior["identity_key"] != identity.key or prior["outcome"] not in ("success", "empty"):
            raise self._consumed_request_fault("collect", request, spec.id, period, prior["scope"], identity)
        expected = "saved" if prior["outcome"] == "success" else "empty"
        try:
            record, path = reopen.response_record(self.responses, spec.id, period, prior["id"], expected)
            self._require_retained_ownership(spec, prior["id"], record["sha256"])
            return self._retained_page(spec, period, identity.page, path, record["sha256"], expected,
                                       period_bound=self.gate_registration.bind_empty_period and expected == "empty",
                                       scope=scope)
        except ValueError as error:
            raise Fault(str(error), "unknown") from None

    async def request(self, kind, request, response_spec, *, dataset=None, period=None, scope="", identity=None, lane=None,
                      sampling_recheck=None, directory_page_recollection=None):
        if directory_page_recollection is not None and (kind != "collect" or identity is None
                or identity.operation != "query" or identity.page is None or sampling_recheck is not None
                or self._settled_recollection is not None or not isinstance(self.transport, ProductionTransport)):
            raise Fault(directory_recollect.DENIED, "local", unsent=True)
        if kind == files.OPERATION or (identity is not None and identity.operation == files.OPERATION):
            ctx = self._directory_file_context
            if (ctx is None or kind != files.OPERATION or request is not ctx[1] or identity != request.identity
                    or dataset != identity.dataset or response_spec != {"kind": "pdf"} or sampling_recheck is not None):
                raise Fault("directory_file_operation_not_authorized", "local", unsent=True)
            return await self._request_directory_file(*ctx)
        if kind not in ("collect", "keepalive") or request.get("transport") != "component":
            raise Fault("production_operation_outside_scope", "local", unsent=True)
        specs = validate_scope(self.province, [dataset])
        spec = specs[dataset]
        if dataset not in ensure_receipt(self.ledger, self.province)["scope"]:
            raise Fault("dataset_outside_handoff_scope", "local", unsent=True)
        if kind == "collect" and (_dataset_held(self.state, dataset) or dataset in self._unsent_retry_holds()):
            raise Fault(DATASET_HELD, "local", unsent=True)
        directory_rule = ownership.rule(self.gate_registration, specs, spec) if kind == "collect" else None
        if request.keys() & {directories.REQUEST_KEY, ownership.PAGE_KEY, ownership.PAGER_KEY, directory_snapshot.REQUEST_DAY}:
            raise Fault("directory_internal_request_key", "local", unsent=True)
        if identity is not None and identity.operation == directories.OPERATION:
            ctx = self._directory_context
            if not (dataset in self.gate_registration.production_directory_scans and ctx is not None and kind == "collect"
                    and sampling_recheck is None and isinstance(self.transport, ProductionTransport)):
                raise Fault("directory_operation_not_authorized", "local", unsent=True)
            plan, scan = ctx
            page = scan["next_page"]
            expected, config = plan.request(page)
            if (dataset != plan.spec.id or period != directories.scan_period(plan)
                    or scope != directories.coordinates(scan["pass_no"], page) or request != expected
                    or response_spec != plan.spec.response or identity != plan.identity(self, scan["pass_no"], page)):
                raise Fault("directory_request_mismatch", "local", unsent=True)
            navigation = self._navigation_plan(plan.spec, directory_rule)
            pagination = plan.spec.request.get("pagination")
            pager = ownership.continuation_pager(directory_rule, pagination, page)
            self._decode_context = (plan.spec, plan.slot, page if pagination else None, {})
            try:
                self._directory_ownership = directory_rule
                return await super().request(kind, {**request, NAVIGATION_KEY: navigation, directories.REQUEST_KEY: config,
                    ownership.REQUEST_KEY: self._ownership_request(directory_rule, navigation),
                    ownership.PAGE_KEY: ownership.page_binding(directory_rule, identity),
                    **({ownership.PAGER_KEY: pager} if pager is not None else {}),
                    "_production_collecting_dataset": dataset,
                    "_production_lane": lane, "_pmos_main_timeout": reviewed_component_timeout(plan.spec.request),
                    "_pmos_main_json": True}, response_spec, dataset=dataset, period=period, scope=scope,
                    identity=identity, lane=lane)
            except BrowserGuardRequestGone as fault:
                self.transport.gate.note_guard_request_gone(fault.attempt)
                raise
            finally:
                self._decode_context = None
                self._directory_ownership = None
        pagination = spec.request.get("pagination")
        page = identity.page if identity else None
        if kind == "keepalive" and pagination:
            page = paging.first_page(pagination)
            request = paging.apply(request, pagination, page)
        elif page is not None:
            spec = self._sized(spec, identity.dimensions.get("_page_size"))
        if directory_rule and (directory_rule.empty_listing or directory_rule.member_record_key):
            if (not isinstance(self.transport, ProductionTransport) or page is None
                    or directory_rule.empty_listing == ownership.NO_COLUMN and page != 1
                    or sampling_recheck is not None or directory_page_recollection is not None
                    or self._settled_recollection is not None or scope != collection_page_scope("", page)
                    or identity != self.task_identity(spec, period, "", page=page)
                    or request != paging.apply(spec.build(period, {}), spec.request["pagination"], page)
                    or response_spec != spec.response):
                raise Fault(ownership.CONTRACT_INVALID, "local", unsent=True)
        snapshot_day = None
        if kind == "collect" and page is not None and directory_snapshot.registered(self.gate_registration):
            task_scope = scope.rpartition(".")[0]
            if recovery := directory_snapshot.plan_for(self.ledger, dataset, period, task_scope):
                task = self.ledger.task(dataset, period, task_scope)
                if period != periods.today().isoformat():
                    raise Fault(directory_snapshot.EXPIRED, "local", unsent=True)
                if (not isinstance(self.transport, ProductionTransport) or not directory_snapshot.supported(spec, directory_rule)
                        or recovery["spec_sha256"] != directory_recollect.spec_sha(spec) or self._settled_recollection is not None
                        or task is None or (task["status"], task["reason"]) != ("pending", directory_snapshot.AUTHORIZED)
                        or sampling_recheck is not None or directory_page_recollection is not None
                        or identity != self.task_identity(spec, period, task_scope, page=page)
                        or scope != collection_page_scope(task_scope, page)
                        or request != paging.apply(spec.build(period, {}), spec.request["pagination"], page)
                        or response_spec != spec.response):
                    raise Fault(directory_snapshot.UNVERIFIED, "local", unsent=True)
                snapshot_day = period
        if directory_page_recollection is not None:
            pagination = spec.request.get("pagination")
            task_scope = scope.rpartition(".")[0]
            grant = directory_recollect.plans_for(self.ledger, dataset, period, task_scope).get(page)
            if (grant is None or grant["source_attempt_id"] != directory_page_recollection
                    or not directory_recollect.supported(spec, directory_rule)
                    or grant["spec_sha256"] != directory_recollect.spec_sha(spec)
                    or request != paging.apply(spec.build(period, spec.scope_values(task_scope)), pagination, page)
                    or response_spec != spec.response):
                raise Fault(directory_recollect.DENIED, "local", unsent=True)
        plan = self._settled_recollection if kind == "collect" else None
        settled_recollection = None
        if plan is not None:
            values = spec.scope_values(plan["scope"])
            expected = spec.build(period, values)
            if pagination:
                expected = paging.apply(expected, spec.request["pagination"], page)
            if (request != expected or bool(pagination) != bool(plan["paginated"])
                    or (dataset, period) != (plan["dataset"], plan["period"])):
                raise Fault("settled_recollection_request_mismatch", "unknown")
            if "early_recheck" in plan.keys():
                identity = replace(identity, operation=reopen.EARLY_PURPOSE)
            settled_recollection = plan["source_attempt_id"]
            prior = reopen.claimed_attempt(self.ledger, settled_recollection, scope)
            if prior is not None:
                return self._recollection_response(prior, identity, spec, period, plan["scope"], request)
        if sampling_recheck is not None:
            if not rechecks.has_period_matcher(spec):
                raise Fault(rechecks.MATCHER_REQUIRED, "local", unsent=True)
            if kind != "collect" or page is None or not pagination or not isinstance(self.transport, ProductionTransport):
                raise Fault("sampling_empty_period_requires_production_gate", "local", unsent=True)
            dimensions = {key: value for key, value in identity.dimensions.items() if key != "_page_size"}
            expected = paging.apply(spec.build(period, dimensions), spec.request["pagination"], page)
            if request != expected:
                raise Fault("sampling_empty_period_request_mismatch", "local", unsent=True)
        values = {name: value for name, value in identity.dimensions.items() if name != "_page_size"} if identity else {}
        list_refresh = kind == "collect" and self._option_list_refresh == (dataset, period, scope)
        self._decode_context = (spec, period, page, values)
        try:
            template = spec.request_for_scope(values)
            navigation = self._navigation_plan(spec if template is spec.request else replace(spec, request=template), directory_rule)
            if snapshot_day is not None and (navigation or {}).get("query_hook") is not True:
                raise Fault(directory_snapshot.UNVERIFIED, "local", unsent=True)
            request = {**request, "_production_lane": lane, NAVIGATION_KEY: navigation,
                       "_pmos_period_matcher": rechecks.period_matcher(self.gate_registration, spec, period, values),
                       "_pmos_main_timeout": reviewed_component_timeout(spec.request) if kind == "collect" else None,
                       "_pmos_main_json": response_spec.get("kind", "json") == "json"}
            if snapshot_day is not None:
                request[directory_snapshot.REQUEST_DAY] = snapshot_day
            if kind == "collect":
                self._directory_ownership = directory_rule
                request[ownership.REQUEST_KEY] = self._ownership_request(directory_rule, navigation)
                request[ownership.PAGE_KEY] = ownership.page_binding(directory_rule, identity, recollection=settled_recollection)
                if pager := ownership.continuation_pager(directory_rule, spec.request.get("pagination"), page):
                    request[ownership.PAGER_KEY] = pager
                request["_production_collecting_dataset"] = dataset
            if kind == "collect" and navigation:
                binding = navigation.get("binding", {})
                path = binding.get("dateOptionListPath")
                option = None
                if self.gate_registration.production_scoped_options and spec.keep_unscoped_legacy:
                    if not values and not path and navigation.get("entry"):
                        request["_production_legacy_default"] = True
                    elif values:
                        option = scoped_option_binding(request, period, values, template=template,
                                                       multi=self.gate_registration.production_multi_field_options)
                        if option is None or not rechecks.has_period_matcher(spec, values):
                            raise Fault("production_scoped_option_binding_required", "local", unsent=True)
                        if not path:
                            request["_production_static_option"] = True
                        if len(values) > 1 or "dateOptionLists" in option:
                            try:
                                if path or pagination:
                                    raise ValueError("production_multi_option_list_binding_invalid")
                                configs = dated_option_lists(option, request["path"], period, values)
                            except ValueError as error:
                                raise Fault(str(error), "local", unsent=True) from None
                            if configs and plan is None and sampling_recheck is None:
                                request["_production_multi_option_lists"] = configs
                # Reserved one-use rechecks retain their own review rules.
                if (self.gate_registration.production_option_list_empty_limit and plan is None and sampling_recheck is None
                        and isinstance(path, str) and path.startswith("/")):
                    request["_production_option_list"] = {"path": path, "period": period}
                    dated_binding = option
                    if (not values and (list_refresh or spec.keep_unscoped_legacy)
                            and self.gate_registration.production_reuse_empty_option_list):
                        # The legacy/default task can be the first to load the
                        # empty list for the day, even without scoped tasks.
                        steps = [step["args"] for step in request.get("prepare", []) if isinstance(step.get("args"), dict)
                                 and step["args"].get("dateOptionListPath") == path
                                 and "prepareOptionValue" not in step["args"]
                                 and step["args"].get("preparePeriod") == period]
                        if len(steps) == 1:
                            dated_binding = steps[0]
                    if dated_binding and not pagination:
                        config = dated_option_list(dated_binding, request["path"], period)
                        if config and config["path"] == path:
                            request["_production_option_list"] = {**config, "frame": request["frame"]}
            if list_refresh:
                single = request.get("_production_option_list") or {}
                if (not navigation or not request.get("_pmos_period_matcher") or plan is not None or
                        not ("field" in single or request.get("_production_multi_option_lists"))):
                    raise Fault(option_retry.BINDING_REQUIRED, "local", unsent=True)
                request[option_retry.REQUEST_KEY] = {"period": period}
            # A proof-only probe uses the same navigation, ledger and pacing,
            # but a failure cannot consume the later business query identity.
            return await super().request("probe" if option_retry.REQUEST_KEY in request else kind, request, response_spec,
                                         dataset=dataset, period=period, scope=scope, identity=identity, lane=lane,
                                         sampling_recheck=sampling_recheck,
                                         **({"settled_recollection": settled_recollection} if plan is not None else {}),
                                         **({"directory_page_recollection": directory_page_recollection}
                                            if directory_page_recollection is not None else {}))
        except BrowserGuardRequestGone as fault:
            if kind == "collect" and not (fault.unsent or list_refresh or plan is not None):
                task_scope = scope.rpartition(".")[0] if page is not None else scope
                task = self.ledger.task(dataset, period, task_scope)
                if task is not None and task["status"] == "pending":
                    self.ledger.settle_task(dataset, period, "failed", scope=task_scope,
                                            reason=GUARD_REQUEST_GONE)
            self.transport.gate.note_guard_request_gone(fault.attempt)
            raise
        except NavigationRequestCancelled as fault:
            if kind == "collect" and not list_refresh:
                task_scope = scope.rpartition(".")[0] if page is not None else scope
                task = self.ledger.task(dataset, period, task_scope)
                if task is not None and task["status"] == "pending":
                    if fault.target_sent or plan is not None:
                        self.hold_dataset(dataset, fault.code, "paused", attempt=fault.attempt)
                    else:
                        self.ledger.settle_task(dataset, period, "failed", scope=task_scope, reason=f"{fault.code}:{fault.attempt}")
            raise
        except ValueError as error:
            if directory_page_recollection is not None and str(error) in (
                    directory_recollect.DENIED, directory_recollect.REPLACEMENT_SEND_LIMIT):
                raise Fault(str(error), "local", unsent=True) from None
            if plan is not None and str(error) == "settled_recollection_not_authorized":
                raise Fault(str(error), "unknown") from None
            raise
        finally:
            self._decode_context = None
            self._directory_ownership = None

    def _navigation_plan(self, spec, directory_rule):
        return ownership.navigation_plan(self.gate_registration, spec, directory_rule)

    @staticmethod
    def _ownership_request(rule, navigation):
        if rule is not None and rule.shared and (not rule.query_model_sha256 or not (navigation or {}).get("query_hook")):
            raise Fault(QUERY_HOOK_UNAVAILABLE, "local", unsent=True)
        return rule

    def _require_retained_ownership(self, spec, attempt=None, source_sha=None):
        rule = self._ownership_for(spec)
        if rule and not ownership.witnessed(self.ledger, attempt, source_sha):
            self.hold_dataset(spec.id, ownership.PENDING, "quarantined", attempt=attempt)
            raise DecoderQuarantined(ownership.PENDING, "site_data")

    def _settle_from_sample(self, spec, period, scope, identity):
        if (self.gate_registration.production_directory_ownership and spec.period["kind"] == "snapshot"
                and self.ledger.sample_outcome(identity.key) in ("success", "empty")):
            self._require_retained_ownership(spec)
        return super()._settle_from_sample(spec, period, scope, identity)

    def _ownership_for(self, spec):
        if self.gate_registration.production_directory_ownership and spec.period["kind"] == "snapshot":
            return ownership.rule(self.gate_registration, self.province.datasets(), spec)

    def _skip_page(self, spec, period, scope, page):
        # Reuse each verified consumed page in sequence, including sparse ones.
        return False

    async def _request_collection_page(self, spec, period, scope, attempt_scope, cursor, request):
        if self.gate_registration.production_directory_ownership and spec.period["kind"] == "snapshot":
            if directory_snapshot.registered(self.gate_registration) and (recovery := directory_snapshot.plan_for(
                    self.ledger, spec.id, period, scope)):
                return await self._request_recovered_directory_page(spec, period, scope, attempt_scope, cursor, request, recovery)
            rule = self._ownership_for(spec)
            if rule and rule.member_record_key:
                return await self._request_member_directory_page(spec, rule, period, scope, attempt_scope, cursor, request)
            grants = directory_recollect.plans_for(self.ledger, spec.id, period, scope)
            if grants:
                return await self._request_recollected_directory_page(spec, period, scope, attempt_scope, cursor, request, grants)
        return await self._request_regular_collection_page(spec, period, scope, attempt_scope, cursor, request)

    async def _request_recovered_directory_page(self, spec, period, scope, attempt_scope, cursor, request, recovery):
        task = self.ledger.task(spec.id, period, scope)
        if (task is None or (task["status"], task["reason"], task["artifact_sha256"]) != ("pending", directory_snapshot.AUTHORIZED, None)
                or spec.id in self.dataset_holds()):
            raise Fault(DATASET_HELD, "local", unsent=True)
        page = cursor["page"]
        spec_sha = directory_recollect.spec_sha(spec)
        identity = self.task_identity(spec, period, scope, page=page)
        try:
            rule = self._ownership_for(spec)
            if not directory_snapshot.supported(spec, rule) or self._settled_recollection is not None:
                raise ValueError(directory_recollect.SPEC_CHANGED)
            if spec_sha != recovery["spec_sha256"]:
                # A decoder-only change is usable after the exact already-sent
                # last page was accepted. A different spec cannot send a page.
                second = self.task_identity(spec, period, scope, page=2)
                accepted = ownership.reviewed_page(self.ledger, second)
                if accepted is None or accepted["spec_sha256"] != spec_sha:
                    raise ValueError(directory_recollect.SPEC_CHANGED)
            prefix = self._recollected_directory_prefix(spec, rule, period, scope, cursor, {}, {}, spec_sha, fresh=True)
            review = ownership.reviewed_page(self.ledger, identity)
            prior = directory_snapshot.page_attempt(self.ledger, identity, attempt_scope, rule.path, review=review)
            if prior is None:
                if period != periods.today().isoformat():
                    raise ValueError(directory_snapshot.EXPIRED)
                if spec_sha != recovery["spec_sha256"]:
                    raise ValueError(directory_recollect.SPEC_CHANGED)
        except (KeyError, TypeError, ValueError, OSError, RecursionError) as error:
            raise self._directory_snapshot_changed(spec, period, scope, page, str(error)) from None
        if prior is None:
            try:
                result = await super()._request_collection_page(spec, period, scope, attempt_scope, cursor, request)
            except Fault as fault:
                if fault.code == directory_snapshot.EXPIRED:
                    raise self._directory_snapshot_changed(spec, period, scope, page, fault.code) from None
                raise
        elif review is not None:
            result = self._reviewed_directory_page(spec, rule, period, scope, page, review)
        else:
            result = self._resume_recollected_directory_page(spec, rule, period, scope, identity, prior)
        try:
            self._check_directory_snapshot_page(spec, cursor, prefix, result)
        except (TypeError, ValueError, RecursionError) as error:
            raise self._directory_snapshot_changed(spec, period, scope, page, str(error),
                                                   digest=ownership.sha(result.response.body)) from None
        return result

    async def _request_member_directory_page(self, spec, rule, period, scope, attempt_scope, cursor, request):
        page = cursor["page"]
        identity = self.task_identity(spec, period, scope, page=page)
        try:
            prefix = self._recollected_directory_prefix(spec, rule, period, scope, cursor, {}, {},
                                                        directory_recollect.spec_sha(spec), fresh=True)
            review = ownership.reviewed_page(self.ledger, identity)
            prior = directory_snapshot.page_attempt(self.ledger, identity, attempt_scope, rule.path,
                                                    allow_empty=bool(rule.empty_listing and page == 1), review=review)
        except (KeyError, TypeError, ValueError, OSError, RecursionError) as error:
            raise self._directory_snapshot_changed(spec, period, scope, page, str(error)) from None
        if review is not None:
            result = self._reviewed_directory_page(spec, rule, period, scope, page, review)
        elif prior is not None and self.ledger.db.execute("SELECT outcome FROM attempts WHERE id=?", (prior,)).fetchone()[0] == "empty":
            # Reuse the empty original only with its source and UI zero receipt.
            result = await self._request_regular_collection_page(spec, period, scope, attempt_scope, cursor, request)
        elif prior is not None:
            result = self._resume_recollected_directory_page(spec, rule, period, scope, identity, prior)
        else:
            result = await super()._request_collection_page(spec, period, scope, attempt_scope, cursor, request)
        try:
            if isinstance(result.parsed, ParsedDirectoryEmpty):
                collection_page_result(result, spec.request["pagination"], cursor.copy())
            else:
                self._check_directory_snapshot_page(spec, cursor, prefix, result)
        except (TypeError, ValueError, RecursionError) as error:
            raise self._directory_snapshot_changed(spec, period, scope, page, str(error),
                                                   digest=ownership.sha(result.response.body)) from None
        return result

    def _check_directory_snapshot_page(self, spec, cursor, prefix, result, *, last_required=None):
        page = cursor["page"]
        count, done = collection_page_result(result, spec.request["pagination"], cursor.copy())
        if done and last_required is not None and page < last_required:
            raise ValueError("directory_snapshot_rejected_page_unreachable")
        prefix.add(result.response.body, page, count)
        if (done and len(prefix.guids) != prefix.total) or count != len(result.parsed.rows):
            raise ValueError("directory_snapshot_coverage_mismatch")

    def _accepted_directory_replacement(self, spec, period, scope, grant, spec_sha):
        identity = self.task_identity(spec, period, scope, page=grant["page"])
        review = directory_recollect.accepted_replacement(self.ledger, grant, spec, identity, spec_sha)
        if review is None and grant["spec_sha256"] != spec_sha:
            raise ValueError(directory_recollect.SPEC_CHANGED)
        return review

    async def _request_recollected_directory_page(self, spec, period, scope, attempt_scope, cursor, request, grants):
        task = self.ledger.task(spec.id, period, scope)
        if task is None or task["status"] != "pending" or task["artifact_sha256"] is not None or spec.id in self.dataset_holds():
            raise Fault(DATASET_HELD, "local", unsent=True)
        page = cursor["page"]
        grant = grants.get(page)
        first_gap = min(grants)
        identity = self.task_identity(spec, period, scope, page=page)
        spec_sha = directory_recollect.spec_sha(spec)
        try:
            specs = self.province.datasets()
            rule = ownership.rule(self.gate_registration, specs, spec)
            if not directory_recollect.supported(spec, rule) or self._settled_recollection is not None:
                raise ValueError(directory_recollect.SPEC_CHANGED)
            reviews = {number: review for number, authorization in grants.items() if
                       (review := self._accepted_directory_replacement(spec, period, scope, authorization, spec_sha)) is not None}
            if reviews and directory_recollect.spec_sha(specs[spec.id]) != spec_sha:
                raise ValueError(directory_recollect.SPEC_CHANGED)
            prefix = self._recollected_directory_prefix(spec, rule, period, scope, cursor, grants, reviews, spec_sha)
            if grant and grant["replacement_attempt_id"] is None:
                entry = directory_recollect.attempt_entry(self.ledger, grant["source_attempt_id"])
                if entry is None or entry["identity_key"] != identity.key:
                    raise ValueError("directory_snapshot_source_changed")
                directory_recollect.verify_original(self.ledger, self.instance.resolve(), self.province.id,
                                                     entry, grant["source_sha256"])
                directory_recollect.verify_rejected_original(self.ledger, self.instance.resolve(), self.province.id,
                                                             grant["source_attempt_id"])
        except (KeyError, TypeError, ValueError, OSError, RecursionError) as error:
            raise self._directory_snapshot_changed(spec, period, scope, page, str(error)) from None

        if grant is not None:
            if page in reviews:
                result = self._reviewed_directory_page(spec, rule, period, scope, page, reviews[page], replacement=True)
            elif grant["replacement_attempt_id"] is None:
                try:
                    result = await self.request("collect", request, spec.response, dataset=spec.id, period=period,
                                                scope=attempt_scope, identity=identity, lane=spec.source.get("lane"),
                                                directory_page_recollection=grant["source_attempt_id"])
                except Fault as fault:
                    if fault.code in (directory_recollect.DENIED, directory_recollect.REPLACEMENT_SEND_LIMIT):
                        self.hold_dataset(spec.id, directory_recollect.SPENT, "paused", period=period, scope=scope, page=page)
                        raise Fault(directory_recollect.SPENT, "local", unsent=True) from None
                    raise
            else:
                attempt = grant["replacement_attempt_id"]
                prior = directory_recollect.attempt_entry(self.ledger, attempt)
                if prior is None or prior["outcome"] != "success":
                    self.hold_dataset(spec.id, directory_recollect.SPENT, "paused", attempt=attempt,
                                      period=period, scope=scope, page=page)
                    raise Fault(directory_recollect.SPENT, "local", unsent=True)
                result = self._resume_recollected_directory_page(spec, rule, period, scope, identity, prior["id"])
        else:
            review = ownership.reviewed_page(self.ledger, identity)
            prior = rechecks.formal_page_attempt(self.ledger.db, identity.key)
            if review is not None:
                result = self._reviewed_directory_page(spec, rule, period, scope, page, review)
            elif prior is not None:
                result = self._resume_recollected_directory_page(spec, rule, period, scope, identity, prior["id"])
            elif page < first_gap:
                raise self._directory_snapshot_changed(spec, period, scope, page, "directory_snapshot_prefix_page_missing")
            else:
                result = await super()._request_collection_page(spec, period, scope, attempt_scope, cursor, request)

        try:
            self._check_directory_snapshot_page(spec, cursor, prefix, result, last_required=max(grants))
        except (TypeError, ValueError, RecursionError) as error:
            raise self._directory_snapshot_changed(spec, period, scope, page, str(error),
                                                   digest=ownership.sha(result.response.body)) from None
        return result

    def _resume_recollected_directory_page(self, spec, rule, period, scope, identity, attempt):
        page = identity.page
        slot = collection_page_scope(scope, page)
        try:
            record, path = reopen.response_record(self.responses, spec.id, period, attempt, "saved")
            self._verify_recollected_directory_source(rule, identity, period, slot, record["sha256"], attempt)
            return self._retained_page(spec, period, page, path, record["sha256"], "saved", scope=scope)
        except (OSError, ValueError, Fault):
            raise self._directory_snapshot_changed(spec, period, scope, page, "directory_snapshot_retained_response_unverified") from None

    def _recollected_directory_prefix(self, spec, rule, period, scope, cursor, grants, reviews, spec_sha, *, fresh=False):
        pagination = spec.request["pagination"]
        pages = cursor["pages"]
        start = paging.first_page(pagination)
        if (len(pages) != cursor["page"] - start
                or any(item.get("page") != page for page, item in enumerate(pages, start))):
            raise ValueError("directory_snapshot_cursor_not_contiguous")
        # An accepted replacement is still a failed attempt in the wire ledger.
        # Recheck its review and bytes before any later page can be sent, even with a warm cursor.
        reviewed_prefix = False
        for page, grant in grants.items():
            if page >= cursor["page"]:
                continue
            if (review := reviews.get(page)) is not None:
                reviewed_prefix = True
                result = self._reviewed_directory_page(spec, rule, period, scope, page, review, replacement=True)
                if pages[page - start]["sha256"] != ownership.sha(result.response.body):
                    raise ValueError("directory_snapshot_prefix_unverified")
            elif (attempt := grant["replacement_attempt_id"]) is not None:
                identity = self.task_identity(spec, period, scope, page=page)
                self._verify_recollected_directory_source(rule, identity, period, collection_page_scope(scope, page),
                                                          pages[page - start]["sha256"], attempt)
            else:
                raise ValueError("directory_snapshot_cursor_past_rejected_page")
        key = (spec.id, period, scope, spec_sha, fresh)
        cached = self._directory_snapshot_prefix
        if not fresh and not reviewed_prefix and cached and cached[0] == key and cached[1].pages == pages:
            prefix = cached[1]
        else:
            prefix = directory_recollect.SnapshotContinuity(pagination)
            for item in pages:
                page, digest = item["page"], item["sha256"]
                identity = self.task_identity(spec, period, scope, page=page)
                slot = collection_page_scope(scope, page)
                if not ownership.is_digest(digest):
                    raise ValueError("directory_snapshot_prefix_unverified")
                if page not in grants:
                    if fresh:
                        review = ownership.reviewed_page(self.ledger, identity)
                        attempt = directory_snapshot.page_attempt(self.ledger, identity, slot, rule.path, review=review)
                        if attempt is None:
                            raise ValueError("directory_snapshot_prefix_unverified")
                        if review is not None:
                            result = self._reviewed_directory_page(spec, rule, period, scope, page, review)
                            if ownership.sha(result.response.body) != digest:
                                raise ValueError("directory_snapshot_prefix_unverified")
                        else:
                            self._verify_recollected_directory_source(rule, identity, period, slot, digest, attempt)
                    elif (review := ownership.reviewed_page(self.ledger, identity)) is not None:
                        if review["decoder_sha256"] != digest or review["scope"] != slot:
                            raise ValueError("directory_snapshot_prefix_unverified")
                    else:
                        attempt = rechecks.formal_page_attempt(self.ledger.db, identity.key)
                        if attempt is None:
                            raise ValueError("directory_snapshot_prefix_unverified")
                        self._verify_recollected_directory_source(rule, identity, period, slot, digest, attempt["id"])
                path = self.archive.directory(spec.id, period, slot).resolve() / (digest + ".json")
                if path.resolve() != path or not path.is_relative_to(self.archive.root.resolve()):
                    raise ValueError("directory_snapshot_prefix_original_invalid")
                raw = path.read_bytes()
                if ownership.sha(raw) != digest:
                    raise ValueError("directory_snapshot_prefix_original_changed")
                prefix.add(raw, page, item["records"])
            if not fresh:
                self._directory_snapshot_prefix = (key, prefix)
        if sum(item["records"] for item in pages) != cursor["records"] or cursor.get("reported_total") != prefix.total:
            raise ValueError("directory_snapshot_prefix_count_changed")
        if prefix.total is not None and cursor["page"] - start >= (prefix.total + pagination.get("page_size", 20) - 1) // pagination.get("page_size", 20):
            raise ValueError("directory_snapshot_page_outside_prefix_total")
        return prefix

    def _verify_recollected_directory_source(self, rule, identity, period, slot, digest, attempt):
        entry = directory_recollect.attempt_entry(self.ledger, attempt)
        proof = ownership.wire_proof(self.ledger, attempt, digest) or {}
        if (entry is None or (entry["kind"], entry["outcome"], entry["http_status"], entry["dataset"], entry["period"],
                              entry["scope"], entry["identity_key"]) !=
                ("collect", "success", 200, identity.dataset, period, slot, identity.key)
                or entry["identity_json"] != canonical(identity.document()).decode()
                or (proof.get("mode"), proof.get("path"), proof.get("query_model_sha256"),
                    proof.get("response_column_sha256"), proof.get("configuration_path")) !=
                (ownership.RESPONSE_PINNED, rule.path, rule.query_model_sha256, rule.response_sha256, rule.configuration_path)
                or not proof.get("configuration_column")):
            raise ValueError("directory_snapshot_prefix_unverified")
        if rule.member_record_key and (not ownership._matches_fields(proof, {
                "member_type_sha256": rule.response_sha256,
                "menu_sha256": ownership.MEMBER_ANCHORS[identity.dataset][0],
                "query_pager": {"page": identity.page, "size": identity.dimensions["_page_size"]},
                "configuration_rows": 1, "configuration_match_index": 0,
                "configuration_column": {"array_path": "data", "field": "memberType"},
        }) or not ownership.is_digest(proof.get("query_page_body_sha256"))):
            raise ValueError("directory_snapshot_prefix_unverified")

    def _directory_snapshot_changed(self, spec, period, scope, page, detail, *, digest=None):
        self.ledger.settle_task(spec.id, period, "failed", scope=scope, reason=directory_recollect.DRIFT)
        # Errors from I/O or JSON parsing may contain paths or response text.
        reason = detail if detail.startswith(("directory_snapshot_", "production_pagination_", "pagination_")) else "evidence_unverified"
        self.hold_dataset(spec.id, directory_recollect.DRIFT, "paused", period=period, scope=scope, page=page,
                          continuity_reason=reason, **({"source_sha256": digest} if digest is not None else {}))
        return Fault(directory_recollect.DRIFT, "site_data")

    def _reviewed_directory_page(self, spec, rule, period, scope, page, review, *, replacement=False):
        try:
            instance = self.instance.resolve()
            raw, digest = read_attempt_original(instance, self.province.id, dict(review), quarantined=True)
            recorded = json.loads(review["receipt_json"])["result"]
            evidence = {key: recorded[key] for key in ownership.REVIEW_EVIDENCE_FIELDS if key in recorded}
            if directory_snapshot.REVIEW_KEY in recorded:
                evidence[directory_snapshot.REVIEW_KEY] = recorded[directory_snapshot.REVIEW_KEY]
            if (directory_recollect.REVIEW_KEY in recorded) != replacement:
                raise ValueError("directory_ownership_review_evidence_changed")
            if replacement:
                evidence[directory_recollect.REVIEW_KEY] = recorded[directory_recollect.REVIEW_KEY]
                archived = instance / "original" / spec.id / period / collection_page_scope(scope, page) / (digest + ".json")
                if archived.resolve() != archived or not archived.is_file() or archived.read_bytes() != raw:
                    raise ValueError("directory_snapshot_prefix_original_changed")
            if rule.response_pinned:
                if ownership.review_evidence(self.ledger, instance, self.gate_registration, spec,
                                             rule, review, digest, scope=scope, page=page, raw=raw,
                                             replacement_owner=(self.province.id, self.account_alias) if replacement else None) != evidence:
                    raise ValueError("directory_ownership_review_evidence_changed")
            elif evidence:
                raise ValueError("directory_ownership_review_evidence_changed")
            response = Response(200, "application/json", raw)
            outcome = evaluate(spec.response, response)
            parsed = _decode(self.decoder, spec, period, page, raw, scope=spec.scope_values(scope))
            rule.check_response(raw, parsed, outcome)
        except (OSError, KeyError, TypeError, ValueError, Fault):
            self.hold_dataset(spec.id, ownership.PENDING, "quarantined", attempt=review["id"])
            raise DecoderQuarantined(ownership.PENDING, "site_data") from None
        return Result(outcome, response, parsed=parsed)

    async def _request_regular_collection_page(self, spec, period, scope, attempt_scope, cursor, request):
        if self._settled_recollection is not None:
            cursor[reopen.PURPOSE] = self._settled_recollection["source_attempt_id"]
            return await super()._request_collection_page(spec, period, scope, attempt_scope, cursor, request)
        page = cursor["page"]
        identity = self.task_identity(spec, period, scope, page=page)
        if (rule := self._ownership_for(spec)) is not None and (review := ownership.reviewed_page(self.ledger, identity)):
            return self._reviewed_directory_page(spec, rule, period, scope, page, review)
        row = self.ledger.db.execute("SELECT path,sha256,state FROM production_sample_pages WHERE identity_key=?",
                                     (identity.key,)).fetchone()
        recheck = (row is not None and spec.documents is None
                   and rechecks.needs_period_recheck(identity.period["kind"], identity.operation, row["state"]))
        if recheck and not self._recheck_schema_ready:
            self.acquire()
        if row is not None and not recheck:
            self._require_retained_ownership(spec)
            path = self.samples.root / row["path"]
            return self._retained_page(spec, period, page, path, row["sha256"], row["state"], scope=scope)
        prior = rechecks.recorded_attempt(self.ledger.db, identity.key) if recheck else None
        attempt = rechecks.formal_page_attempt(self.ledger.db, identity.key)
        if attempt:
            # A registered decoder only settles a null response as empty after
            # the formal wire matcher ran. Its spooled original is reusable.
            period_bound = self.gate_registration.bind_empty_period and attempt["outcome"] == "empty"
            # An interruption between response spooling and cursor advancement
            # resumes from the already charged original.
            matches = [record for record in self.responses.records(spec.id)
                       if record["period"] == period and record.get("scope") == f"attempt_{attempt['id']}"]
            if len(matches) != 1:
                raise Fault("production_page_original_missing", "unknown")
            record = matches[0]
            self._require_retained_ownership(spec, attempt["id"], record["sha256"])
            if rule is not None and rule.empty_listing and attempt["outcome"] == "empty":
                try:
                    raw = self._verify_retained_page(self.responses.root / record["path"], record["sha256"])
                    proof = ownership.wire_proof(self.ledger, attempt["id"], record["sha256"])
                    parsed = directory_empty.parse(self.ledger, self.instance, spec, rule, period, page, raw, attempt["id"], proof)
                    response = Response(200, "application/json", raw)
                    return Result(decoded_outcome(response, evaluate(spec.response, response), parsed), response, parsed=parsed)
                except (TypeError, ValueError, Fault):
                    self.hold_dataset(spec.id, ownership.PENDING, "quarantined", attempt=attempt["id"])
                    raise DecoderQuarantined(ownership.PENDING, "site_data") from None
            if prior is not None and prior["attempt_id"] == attempt["id"]:
                cursor["period_rechecked"] = True
            return self._retained_page(spec, period, page, self.responses.root / record["path"],
                                       record["sha256"], "saved" if attempt["outcome"] == "success" else "empty",
                                       period_bound=period_bound, scope=scope)
        if recheck:
            try:
                _, source_attempt = rechecks.source_page(self.ledger, identity)
            except ValueError as error:
                raise Fault(str(error), "unknown") from None
            path = self.samples.root.resolve() / row["path"]
            if rechecks.has_sampling_period_proof(self.ledger.db, identity.key, source_attempt, row["sha256"]):
                return self._retained_page(spec, period, page, path, row["sha256"], row["state"],
                                           period_bound=True, scope=scope)
            if prior is not None:
                previous = self.ledger.db.execute("SELECT * FROM attempts WHERE id=?", (prior["attempt_id"],)).fetchone()
                if previous and previous["outcome"] == "not_sent":
                    code = previous["reason"]
                    rules = self.gate_registration
                    registered = code in rules.production_preparation_faults
                    required_aborts = ()
                    if code == REQUEST_OUTSIDE_SCOPE:
                        rejection = {"reason": code}
                        if not rules.production_suppress_initial_defaults:
                            rejection["method"] = request["method"]
                        required_aborts = (rejection,)
                    if registered and unsent_target_evidence(
                            self.ledger.db, previous["id"], request["path"],
                            window=(previous["started_at"], previous["finished_at"]), required_target_aborts=required_aborts) is not None:
                        self.hold_dataset(spec.id, "unsent:" + code, "paused")
                        raise Fault(code, "local", unsent=True)
                raise Fault(rechecks.SPENT, "unknown")
            if not rechecks.has_period_matcher(spec) or not request.get("match_request_body"):
                self._mark_period_recheck(spec.id, period, scope, rechecks.MATCHER_REQUIRED)
                self.state.remove(self._page_cursor_name(spec.id, scope))
                raise Fault(rechecks.MATCHER_REQUIRED, "local", unsent=True)
            if path.resolve() != path or not path.is_relative_to(self.samples.root.resolve()):
                raise Fault("production_page_original_mismatch", "unknown")
            self._verify_retained_page(path, row["sha256"])
            self._mark_period_recheck(spec.id, period, scope, rechecks.PURPOSE)
            try:
                result = await self.request("collect", request, spec.response, dataset=spec.id, period=period,
                                            scope=attempt_scope, identity=identity, lane=spec.source.get("lane"),
                                            sampling_recheck=source_attempt)
            except Fault as fault:
                spent = rechecks.recorded_attempt(self.ledger.db, identity.key)
                if spent is not None and fault.detail.get(PREPARATION_RECHECK_UNSENT):
                    # Keep the one-use reservation and hold this dataset for review.
                    self.hold_dataset(spec.id, "unsent:" + fault.code, "paused")
                if spent is not None and fault.code in DEFERRED:
                    raise Fault(rechecks.SPENT, "unknown") from fault
                raise
            cursor["period_rechecked"] = True
            return result
        return await super()._request_collection_page(spec, period, scope, attempt_scope, cursor, request)

    def _mark_period_recheck(self, dataset, period, scope, reason):
        self.ledger._write("UPDATE tasks SET reason=?,updated_at=? WHERE dataset=? AND period=? AND scope=? AND status='pending'",
                           (reason, self.clock(), dataset, period, scope))

    def _next_pending_task(self, spec, oldest, *, scoped=None):
        config = early.rule(self.gate_registration, spec)
        candidate = early.next_task(self.ledger, spec, scoped=scoped) if config is not None else None
        if candidate is not None and config.get("priority", "before") == "before":
            return candidate
        recovery = (directory_snapshot.dataset_plan(self.ledger, spec.id)
                    if directory_snapshot.registered(self.gate_registration) and spec.period["kind"] == "snapshot" else None)
        skip_held = (self.gate_registration.production_scoped_options and spec.keep_unscoped_legacy
                     and self.ledger._table_exists("production_option_scope_holds"))
        if rechecks.has_period_matcher(spec) and not skip_held and recovery is None:
            task = super()._next_pending_task(spec, oldest, scoped=scoped)
        else:
            task = self.ledger.next_task([spec.id], newest=spec.newest_due(), oldest=oldest, skip_held_option_scopes=skip_held,
                                        exclude_reason=None if rechecks.has_period_matcher(spec) else rechecks.MATCHER_REQUIRED,
                                        scoped=scoped, exclude_unscoped_period=recovery["source_period"] if recovery else None)
        # In "after" mode, let the scheduler's separate pass for older rows
        # take its turn before the recheck as well.
        policy = option_retry.rule(self.gate_registration, spec)
        if policy and isinstance(self.transport, ProductionTransport):
            retry = option_retry.next_task(self, spec, policy, oldest, scoped=scoped)
            if retry is not None and (task is None or retry["period"] >= task["period"]):
                return retry
        return task or (candidate if oldest is None else None)

    def _cursor_task(self, spec, cursor):
        if directory_snapshot.registered(self.gate_registration) and directory_snapshot.is_source_task(
                self.ledger, spec.id, cursor["period"], cursor["scope"]):
            return None
        if cursor.get(reopen.PURPOSE) is not None and early.rule(self.gate_registration, spec) is not None:
            task = early.next_task(self.ledger, spec, period=cursor["period"], scope=cursor["scope"])
            if task is not None and task["early_recheck_source"] == cursor[reopen.PURPOSE]:
                return task
        task = super()._cursor_task(spec, cursor)
        if task is not None and self.last_tier_datasets:
            if task["reason"] == rechecks.MATCHER_REQUIRED and not rechecks.has_period_matcher(spec):
                return None
            if (spec.keep_unscoped_legacy and self.gate_registration.production_scoped_options
                    and task["reason"] != OPTION_NOT_LISTED_RETRY and self.ledger._table_exists("production_option_scope_holds")
                    and self.ledger.db.execute("SELECT 1 FROM production_option_scope_holds WHERE (dataset,scope)=(?,?)",
                                               (task["dataset"], task["scope"])).fetchone()):
                return None
        return task

    def _isolate_item(self, fault, task):
        # Preserve the original settled result and let the normal fault
        # policy apply to the failed recheck, including province protections.
        if "early_recheck_source" in task.keys():
            return self._skip_empty_early_recheck(fault, task)
        return self._auto_retry_empty_response(fault, task) or super()._isolate_item(fault, task)

    def _empty_answer_rule(self, fault, dataset):
        rules = self.gate_registration
        return (fault.code == EMPTY_RESPONSE and fault.category == "site_data"
                and rules.production_empty_response_auto_retry_per_hour > 0
                and dataset in rules.production_empty_response_retry_datasets)

    def _pause_after_empty_answer(self, dataset, period, attempt):
        gate = getattr(self.transport, "gate", None)
        if gate is not None and gate.closed and not gate.blocked and gate.reason == EMPTY_RESPONSE:
            # GATE-93: the run goes on; the next operation reopens the gate after the pause.
            gate.empty_response_retry_pending = True
            self._empty_response_resume_at = self.clock() + EMPTY_RESPONSE_RETRY_PAUSE_SECONDS
            self.state.event("empty_response_retry_pause", dataset=dataset, period=period,
                             attempt=attempt, seconds=EMPTY_RESPONSE_RETRY_PAUSE_SECONDS)

    def _skip_empty_early_recheck(self, fault, task):
        """GATE-94: a proven 0-byte early recheck keeps its saved original and the table goes on."""
        dataset, source = task["dataset"], task["early_recheck_source"]
        if not self._empty_answer_rule(fault, dataset):
            return False
        from .production_review import auto_skip_empty_early_recheck
        attempt = None
        try:
            attempt, = self.ledger.db.execute(
                "SELECT MAX(attempt_id) FROM production_settled_recollection_attempts WHERE source_attempt_id=?",
                (source,)).fetchone()
            if attempt is None:
                raise ValueError("early_recheck_attempt_missing")
            auto_skip_empty_early_recheck(self.ledger, self.province, self.instance, self.state, attempt, source,
                                          per_hour=self.gate_registration.production_empty_response_auto_retry_per_hour)
        except (ValueError, Fault, StateError, sqlite3.Error) as error:
            self.state.event("early_recheck_empty_response_refused", dataset=dataset, period=task["period"],
                             attempt=attempt, source_attempt_id=source, reason=str(error)[:120])
            return False
        self._pause_after_empty_answer(dataset, task["period"], attempt)
        return True

    def _auto_retry_empty_response(self, fault, task):
        """GATE-92: one proven 0-byte answer re-queues its item instead of quarantining the table."""
        rules = self.gate_registration
        dataset = task["dataset"]
        if not self._empty_answer_rule(fault, dataset):
            return False
        row = self.ledger.db.execute(
            "SELECT id,outcome,http_status,business_status,reason FROM attempts WHERE kind='collect' "
            "AND dataset=? AND period=? AND scope=? ORDER BY id DESC LIMIT 1",
            (dataset, task["period"], task["scope"])).fetchone()
        if row is None or (row["outcome"], row["http_status"], row["business_status"], row["reason"]) != (
                "failed", 200, None, fault.code):
            return False
        from .production_review import auto_retry_empty_response
        try:
            auto_retry_empty_response(self.ledger, self.province, self.instance, self.state, row["id"],
                                      per_hour=rules.production_empty_response_auto_retry_per_hour)
        except (ValueError, Fault, StateError, sqlite3.Error) as error:
            self.state.event("empty_response_auto_retry_refused", dataset=dataset, period=task["period"],
                             attempt=row["id"], reason=str(error)[:120])
            return False
        self._pause_after_empty_answer(dataset, task["period"], row["id"])
        return True

    def _grows_daily(self, enabled):
        # Keep a finite run alive for a future recheck without hiding an
        # existing waiting-for-review or waiting-for-publication status.
        return super()._grows_daily(enabled) or any(early.rule(self.gate_registration, spec) is not None
            and early.next_task(self.ledger, spec, include_future=True) is not None for spec in enabled)

    def _waiting_task_review(self, enabled):
        blocked = {row[0] for row in self.ledger.db.execute(
            "SELECT DISTINCT dataset FROM tasks WHERE status='pending' AND reason='period_matcher_required'")}
        deferred = set()
        if self.gate_registration.production_option_list_empty_limit:
            deferred = {row[0] for row in self.ledger.db.execute(
                "SELECT DISTINCT dataset FROM tasks WHERE status='deferred' AND reason IN (?,?)",
                (OPTION_LIST_EMPTY, OPTION_NOT_LISTED))}
        return sorted(spec.id for spec in enabled if spec.id in deferred
                      or spec.id in blocked and not rechecks.has_period_matcher(spec))

    def _empty_listing_reason(self, cursor):
        return rechecks.EMPTY if cursor.get("period_rechecked") else super()._empty_listing_reason(cursor)

    def _verify_retained_page(self, path, sha256):
        try:
            raw = path.read_bytes()
        except OSError:
            raise Fault("production_page_original_missing", "unknown") from None
        if hashlib.sha256(raw).hexdigest() != sha256:
            raise Fault("production_page_original_mismatch", "unknown")
        return raw

    def _retained_page(self, spec, period, page, path, sha256, state, *, period_bound=False, scope=""):
        raw = self._verify_retained_page(path, sha256)
        response = Response(200, "application/json", raw)
        outcome = evaluate(spec.response, response)
        try:
            parsed = _decode(self.decoder, spec, period, page, raw, period_bound=period_bound, scope=spec.scope_values(scope))
            outcome = decoded_outcome(response, outcome, parsed)
        except Fault:
            if outcome.result != state:
                raise Fault("production_page_outcome_mismatch", "unknown") from None
            raise
        if outcome.result != state:
            raise Fault("production_page_outcome_mismatch", "unknown")
        if rule := self._ownership_for(spec):
            try:
                rule.check_response(raw, parsed, outcome)
            except Fault:
                self.hold_dataset(spec.id, ownership.PENDING, "quarantined")
                raise DecoderQuarantined(ownership.PENDING, "site_data") from None
        return Result(outcome, response, parsed=parsed)

    def _page_result(self, result, pagination, cursor):
        return collection_page_result(result, pagination, cursor)

    def _unsent_retry_holds(self):
        return unsent_retry.holds(self.state, self.clock(), self.gate_registration.production_unsent_retry_faults)

    def dataset_holds(self):
        return {**self._unsent_retry_holds(), **super().dataset_holds()}

    def _deferred_request(self, fault):
        if status := getattr(fault, "legacy_default_unsent_status", None):
            self._status(status)
            return 1
        if getattr(fault, "unsent_retry_scheduled", False):
            self._status("unsent_retry_wait")
            return 1
        if fault.code in (directory_recollect.DRIFT, directory_recollect.SPENT):
            self._status(fault.code)
            return 1
        if isinstance(fault, BrowserGuardRequestGone):
            self._status(GUARD_REQUEST_GONE)
            return 1
        if isinstance(fault, (EntryDrainTimeout, NavigationRequestCancelled)):
            self._status(fault.code)
            return 1
        if isinstance(fault, OptionListDeferred):
            if fault.deferred:
                self._status(option_retry.FINISHED if fault.positive else fault.reason)
                return 0.2
            if fault.refresh:
                self._status(option_retry.UNPROVED)
                return 1
        if isinstance(fault, (DecoderQuarantined, ConsumedWithOriginal)):
            return 1
        if fault.code == rechecks.MATCHER_REQUIRED:
            self._status(rechecks.MATCHER_REQUIRED)
            return 1
        if fault.code == STATIC_ASSETS_SLOW and fault.unsent:
            self._status(STATIC_ASSETS_SLOW)
            return 1
        if fault.code not in DEFERRED:
            return None
        if fault.code == "production_site_unavailable":
            return self._retry_wait() or 1
        self._status(fault.code)
        return 1

    def _retry_wait(self):
        if self._empty_response_resume_at is not None:
            remaining = self._empty_response_resume_at - self.clock()
            if remaining > 0:
                self._status("empty_response_retry_wait")
                return min(remaining, 30)
            self._empty_response_resume_at = None
        retry = retry_state(self.ledger.db, self.clock())
        if retry is None:
            return None
        if retry["exhausted"]:
            self._status("site_unavailable_retry_exhausted")
            return 30
        remaining = retry["retry_at"] - self.clock()
        if remaining > 0:
            self._status("site_unavailable_backoff")
            return min(remaining, 30)
        return None

    async def _idle_collection(self, enabled):
        if self.gate_registration.directory_file and self.gate_registration.production_directory_files:
            if (delay := await self._idle_directory_file(enabled)) is not None:
                return delay
        if not any(spec.id in self.gate_registration.production_directory_scans and spec.directory_scans for spec in enabled):
            return None
        if pending_requests(self.ledger):
            fault = Fault("production_unsettled_requests", "unknown")
            self.block(fault, decide(fault, "collect"))
            return 5
        directories.seed(self, enabled, periods.today())
        chosen = directories.select(self, enabled)
        if chosen is None:
            return None
        scan, plan = chosen
        lane = plan.spec.source.get("lane")
        if wait := self.spacing_wait("collect", lane):
            return min(wait, 5)
        if self._disk_low() or (self.admission is not None and not self.admission()["allowed"]):
            await self.keep_session()
            return 5
        keeper = self._keepalive_spec()
        app = self._keepalive_app(keeper) if keeper is not None else None
        if app is not None and plan.spec.id not in app:
            renewed = await self._renew(lane)
            if renewed is None or renewed:
                return 1
        return await self._collect_directory_page(plan, scan, lane)

    async def _idle_directory_file(self, enabled):
        if not isinstance(self.transport, ProductionTransport) or self._lock_fd is None:
            return None
        try:
            spec = files.approved(self, enabled)
            if spec is None or self.transport.gate.file_cdp is None:
                return None
            validate_scope(self.province, [spec.id])
            candidates = files.targets(self, spec)
        except (ValueError, OSError) as error:
            self._status("directory_file_evidence_unverified", error_type=type(error).__name__)
            return None
        for target, config, view, recheck in candidates:
            if not files.byte_allowance(self.ledger.db, spec.directory_file):
                return None
            if mount := await self.transport.file_frame(target, config, view):
                self._directory_file_context = (spec, target, config, view, recheck, mount)
                try:
                    return await self.request(files.OPERATION, target, {"kind": "pdf"}, dataset=spec.id, identity=target.identity)
                finally:
                    self._directory_file_context = None
        return None

    async def _request_directory_file(self, spec, target, config, view, recheck, mount):
        rule, gate, lane = spec.directory_file, self.transport.gate, spec.source.get("lane")
        async with self.serial:
            control = self.state.control()
            if (self._lock_fd is None or files.approved(self, [spec]) != spec or self.state.blocked()
                    or control.get("stop_all") or not control.get("collect") or control.get("paused")
                    or _dataset_held(self.state, spec.id)
                    or (gate.closed and not gate.awaiting_file_reopen) or gate.user_stop.is_set()
                    or self.ledger.dispatch_blocker() or self.ledger.unsettled() or pending_requests(self.ledger)
                    or self._disk_low() or (self.admission is not None and not self.admission()["allowed"])):
                return None
            current = self.province.datasets().get(spec.id)
            if current is None or current.to_json() != spec.to_json():
                return None
            interval = max(self.policy.response_interval_seconds, self.policy.interval(lane), files.limits(rule)["interval_seconds"])
            if wait := self.spacing_wait(files.OPERATION, lane, minimum_interval=interval):
                return min(wait, 5)
            if not (byte_limit := files.byte_allowance(self.ledger.db, rule)):
                return None
            gate.reopen_for_operation()
            attempt = self.ledger.begin("collect", spec.id, target.key, identity=target.identity,
                                        directory_file=(target, rule, recheck, byte_limit, interval))
            try:
                answer, reason = await self.transport.send_directory_file(target, config, view, mount, rule, attempt, byte_limit, lane)
            except Exception:
                answer, reason = None, file_browser.UNKNOWN
            charged = self.ledger.db.execute("SELECT outcome,http_status FROM production_requests WHERE attempt_id=? AND charged=1",
                                             (attempt,)).fetchone()
            if charged is None:
                files.finish_unsent(self.ledger, attempt, target, reason or "directory_file_target_not_sent",
                                   defer=reason in (DEFERRED | {files.BATCH_LIMIT}))
            elif answer is None or charged["outcome"] == "pending":
                if charged["outcome"] != "pending":
                    self.ledger.finish(attempt, "unknown", http_status=charged["http_status"], reason=file_browser.UNKNOWN)
                if not gate.blocked:
                    gate.stop(file_browser.UNKNOWN, source="request_handler")
            else:
                files.save_and_settle(self, attempt, answer.payload)
                if (reason == GUARD_REQUEST_GONE and gate.reason == GUARD_REQUEST_GONE
                        and gate.guard_request_gone_drained()):
                    gate.guard_request_gone_pending = True
                    gate.note_guard_request_gone(attempt)
            self._status("directory_file", last_dataset=spec.id)
            return .2

    async def _collect_directory_page(self, plan, scan, lane):
        page, pass_no = scan["next_page"], scan["pass_no"]
        identity = plan.identity(self, pass_no, page)
        request, _ = plan.request(page)
        try:
            attempt = directories.prior_attempt(self, plan, scan, identity)
        except ValueError:
            directories.incomplete(self.ledger, scan, "directory_attempt_unresolved")
            self.state.event("directory_scan_incomplete", dataset=plan.spec.id, scan=plan.key, reason="directory_attempt_unresolved")
            return 1
        if attempt is None:
            self._directory_context = (plan, scan)
            try:
                await self.request("collect", request, plan.spec.response, dataset=plan.spec.id,
                                   period=directories.scan_period(plan), scope=directories.coordinates(pass_no, page),
                                   identity=identity, lane=lane)
            except Fault as fault:
                if isinstance(fault, (BrowserGuardRequestGone, NavigationRequestCancelled)):
                    directories.incomplete(self.ledger, scan, fault.code)
                    return 1
                if fault.code in DEFERRED or fault.code in ("spacing_not_elapsed", STATIC_ASSETS_SLOW, ENTRY_DRAIN_TIMEOUT):
                    return self._deferred_request(fault) or 1
                if not (fault.category == "site_data" and fault.http_status in (None, 200)):
                    reason = fault.code if fault.unsent else "directory_attempt_unresolved"
                    directories.incomplete(self.ledger, scan, reason)
                    if not fault.unsent:
                        self.block(fault, decide(fault, "collect"), plan.spec.id)
                    return 1
            finally:
                self._directory_context = None
            try:
                attempt = directories.prior_attempt(self, plan, scan, identity)
            except ValueError:
                attempt = None
        try:
            directories.require(attempt is not None, "attempt_unresolved")
            raw, sha, proof = directories.retained(self, plan, attempt, request)
            self._require_retained_ownership(plan.spec, attempt["id"], sha)
        except DecoderQuarantined:
            directories.incomplete(self.ledger, scan, ownership.PENDING)
            return 1
        except (ValueError, OSError) as error:
            # Neither an already spent identity nor a partial receipt can be
            # reissued by moving the cursor or changing the page size.
            directories.incomplete(self.ledger, scan, "directory_attempt_unresolved")
            self.state.event("directory_scan_incomplete", dataset=plan.spec.id, scan=plan.key,
                             reason="directory_attempt_unresolved", evidence_error=type(error).__name__)
            return 1
        if self._directory_archive is None:
            self._directory_archive = Archive(self.instance / "directory_original", self.province.id)
            self._directory_archive.link_from = self.responses
        receipt = self._directory_archive.store(plan.spec.id, directories.scan_period(plan), raw, ".json",
                                                scope=directories.coordinates(pass_no, page), acquisition="directory_scan",
                                                attempt_id=attempt["id"], identity_key=identity.key, scan_key=plan.key,
                                                source_sha256=sha, request_run=proof["run"], request_sequence=proof["sequence"],
                                                ui=json.loads(proof["ui_json"]))
        total = rows = reason = None
        if attempt["outcome"] == "failed":
            reason = "directory_decoder_rejected"
        else:
            try:
                total, rows, reason = directories.inspect_page(plan, raw, receipt["ui"], page, scan["total"])
            except (ValueError, TypeError, OverflowError):
                reason = "directory_page_evidence_invalid"
        directories.save_page(self.ledger, plan, scan, attempt["id"], receipt, total, rows, reason, self._directory_archive)
        self._status("directory_scanning", last_dataset=plan.spec.id, directory_scan=plan.key,
                     directory_page=page, directory_pass=pass_no)
        return .2

    async def tick(self):
        # Read the attached page first so a login/captcha is acted on even
        # while the site is in backoff. The common loop owns actual scheduling.
        if not (self.state.blocked() or self.state.control().get("stop_all") or self.ledger.dispatch_blocker()):
            delay = self._retry_wait()
            if delay is not None:
                fault = await self.check_session() if self.check_session else None
                if fault is not None:
                    self.block(fault, decide(fault, "collect"))
                if not self.state.blocked():
                    return delay
        return await super().tick()


def pending_requests(ledger):
    return ledger.db.execute("SELECT COUNT(*) FROM production_requests WHERE outcome='pending'").fetchone()[0]


def settle_unknown(province, attempt, *, record):
    path = province.instance() / "ledger.sqlite3"
    if not path.is_file():
        raise ValueError("production_handoff_required")
    with closing(Ledger(path)) as ledger:
        ensure_receipt(ledger, province)
        record()
        try:
            ledger.db.execute("BEGIN IMMEDIATE")
            pending = ledger.db.execute("UPDATE attempts SET finished_at=MAX(started_at,?),outcome='unknown',"
                                        "reason='interrupted' WHERE id=? AND outcome='pending'", (ledger.clock(), attempt))
            requests = ledger.db.execute("UPDATE production_requests SET ended_at=MAX(started_at,?),outcome='unknown',"
                                         "reason='interrupted' WHERE attempt_id=? AND outcome='pending'", (ledger.clock(), attempt))
            if not (pending.rowcount or requests.rowcount):
                raise ValueError("attempt_not_pending")
            ledger.db.execute("COMMIT")
        except BaseException:
            if ledger.db.in_transaction:
                ledger.db.execute("ROLLBACK")
            raise
    return {"attempt": attempt, "outcome": "unknown", "requests_settled": requests.rowcount}


def production_status(instance, specs, *, recheck_items=False):
    """Read the current request count and retry window without changing the instance."""
    instance = Path(instance).resolve()
    path = instance / "ledger.sqlite3"
    if not path.is_file():
        return {}
    try:
        with closing(_read_only(path)) as db:
            from .health import _budget
            db.execute("BEGIN")
            requests = request_metrics(db, time.time())
            if not requests:
                return {}
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            budget = _budget(db, tables)
            option_status = {}
            scoped_names = [name for name, spec in specs.items() if spec.keep_unscoped_legacy]
            if scoped_names:
                counts = {}
                for name in scoped_names:
                    for scope, status, count in db.execute(
                            "SELECT scope,status,COUNT(*) FROM tasks WHERE dataset=? GROUP BY scope,status", (name,)):
                        counts.setdefault(name, {}).setdefault(scope, {})[status] = count
                option_status["tasks_by_scope"] = counts
                option_status["option_scope_holds"] = ([dict(dataset=name, scope=scope, attempt=attempt)
                    for name, scope, attempt in db.execute("SELECT dataset,scope,attempt_id FROM production_option_scope_holds "
                                                          "ORDER BY dataset,scope") if name in scoped_names]
                    if "production_option_scope_holds" in tables else [])
            directory_status = ({"directory_scans": directories.report(db, specs)} if "directory_scans" in tables else {})
            if "directory_file_refs" in tables:
                directory_status["directory_files"] = files.report(db, specs)
                directory_status["directory_file_distinct_original_sha256"] = db.execute(
                    "SELECT COUNT(DISTINCT sha256) FROM directory_file_refs").fetchone()[0]
            early_status = {}
            if "production_early_rechecks" in tables:
                counts = {}
                for name, status, count in db.execute(
                        "SELECT r.dataset,e.status,COUNT(*) FROM production_early_rechecks e "
                        "JOIN production_settled_recollections r USING(source_attempt_id) GROUP BY r.dataset,e.status"):
                    counts.setdefault(name, {})[status] = count
                early_status["early_rechecks"] = counts
            retry_status = {}
            if instance.name in PRODUCTION_PROVINCES:
                rules = registration(instance.name)
                now = time.time()
                if rules.production_option_list_retry:
                    retry_status["option_list_retries"] = option_retry.report(db, rules, specs, tables, now)
                if rules.production_unsent_retry_faults and (instance / "state").is_dir():
                    retry_status["unsent_retries"] = unsent_retry.report(
                        StateStore(instance / "state"), now, rules.production_unsent_retry_faults)
            return {**requests, **rechecks.report(db, specs, include_items=recheck_items),
                    **option_status, **directory_status, **early_status, **retry_status,
                    "request_budget": budget.get("request_budget"),
                    "budget_mode": budget.get("budget_mode") or ("finite" if "request_budget" in budget else None)}
    except (sqlite3.Error, OSError, ValueError):
        return {"production_metrics_error": "ledger_unreadable"}


async def accept(province, handoff, *, attach, stopped, decoder=None, browser_guard=guard_browser):
    from .cli import _held

    specs = validate_scope(province, handoff["scope"])
    missing = registration(province.id).production_empty_response_retry_datasets.difference(specs)
    if missing:
        raise ValueError("production_empty_response_retry_dataset_missing:" + ",".join(sorted(missing)))
    spec_paths = frozenset(spec.request["path"] for spec in specs.values() if spec.request.get("path"))
    module = decoder or load_decoder(province.id)
    background, telemetry = _background_paths(province), _telemetry_paths(province)
    auxiliary = platform.NATIVE_BACKGROUND_PATHS | platform.GATE_AUTH_PATHS | SampleGate.TELEMETRY_PATHS
    if any(specs[name].request["path"] in auxiliary | set(background) | set(telemetry) for name in handoff["scope"]):
        raise ValueError("production_target_is_auxiliary")
    engine = ProductionEngine(province, handoff["account_alias"], module)
    driver = None
    try:
        try:
            engine.acquire()
        except RuntimeError:
            raise ValueError("production_instance_worker_owned") from None
        ensure_receipt(engine.ledger, province)
        files.recover(engine)
        session = engine._session()
        keeper = session.get("keepalive_dataset")
        if keeper and (keeper not in handoff["scope"] or not session.get("keepalive_period")):
            raise ValueError("production_keepalive_outside_scope_or_period_missing")
        if engine.ledger.unsettled() or pending_requests(engine.ledger):
            engine.state.block("production_unsettled_requests", category="unknown", keepalive_allowed=False)
            raise ValueError("production_unsettled_requires_review")
        driver, page = await _attach_or_stop(attach, province, stopped)
        if driver is not None:
            log = ProductionLog(engine.ledger, uuid.uuid4().hex)
            gate = ProductionGate(page, engine, log, stopped, dataset_paths=spec_paths,
                                  background_paths=background, telemetry_paths=telemetry)
            if file_spec := files.approved(engine, specs.values()):
                gate.file_paths = frozenset({file_spec.directory_file["route"]["path"]})
            has_pins = (engine.gate_registration.production_directory_ownership
                        and any(ownership.declared_pin(spec) for spec in specs.values()))
            component = ProductionComponent if has_pins else ComponentSampler
            native = component(page, province, gate)
            native.select_frame = gate.navigation_registration.select_frame(page, province, gate)
            engine.transport = ProductionTransport(native, gate)

            async def check_session():
                if page.is_closed():
                    return Fault("browser_disconnected", "unknown")
                retry = retry_state(engine.ledger.db, engine.clock())
                if not (retry and page.url.startswith("chrome-error://")):
                    await _alarm(page, province, gate)
                return None

            engine.check_session = check_session
            result = {}

            def finished():
                blocked = not _held(engine.state)
                phase = (engine.state.read("status", {}) or {}).get("phase")
                blocker = engine.ledger.dispatch_blocker()
                soft_stopped = gate.closed and not gate.blocked and not gate.awaiting_target_reopen
                if blocker:
                    engine._status(blocker)
                elif soft_stopped and gate.reason:
                    engine._status(gate.reason)
                result.update(attempts=engine.ledger.attempts_since_handoff())
                return bool(blocker or blocked or soft_stopped or engine.state.control().get("stop_all")
                            or phase == "complete" and engine.ledger.request_budget() is not None)

            async with browser_guard(page, gate), gate:
                await engine.run(stopped, stop_when=finished, release=False)
            return {"acceptance_finished": province.id, "status": engine.state.read("status"),
                    "block": engine.state.blocked(), **result}
        return {"acceptance_finished": province.id, "status": "interrupted"}
    finally:
        engine.release()
        if driver is not None:
            await driver.stop()
