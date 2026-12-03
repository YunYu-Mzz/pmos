"""吉林 production wiring for the existing Engine, handoff and browser gate."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, closing, suppress
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import date, datetime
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

from . import paging, periods, platform, production_recheck as rechecks
from . import production_jilin_attachment as attachment_preflight
from . import production_jilin_empty_recheck as empty_rechecks
from . import production_jilin_recollect as day_recollects
from . import production_jilin_filter_coverage as filter_coverage
from . import production_jilin_filter_trial as filter_trials
from . import production_jilin_list_retry as list_retry
from . import production_jilin_service_unavailable as service_unavailable
from .browser.observation import request_structure
from .browser.sampling import ComponentSampler, SampleGate, _matches, guard_browser
from .browser.jilin_leaf_verify import arm_leaf_render, verify_leaf_reply
from .browser.jilin_menu_schema import menu_tree_key_skeleton, validate_menu_tree_response
from .browser.jilin_navigation import (
    COMPREHENSIVE, COMPREHENSIVE_HOME, COMPREHENSIVE_DATA as JILIN_COMPREHENSIVE_DATA, COMPREHENSIVE_LEAF_PATHS,
    COMPREHENSIVE_MEMBER_DATA as JILIN_COMPREHENSIVE_MEMBER_DATA, DISPATCH_DIAGNOSTICS, LEAF_QUERY_MISSING,
    LEAF_QUERY_UNPROVEN, MEMBER_CONFIG, MEMBER_LISTS, MEMBER_TABS, MENU_LEAF_NOT_LOADED, PAGE_PERIOD_REVIEW, JilinNavigation,
    comprehensive_snapshot_page, navigation_plan, same_route,
)
from .browser.transport import SITE_SERVICE_UNAVAILABLE, ObserveGate
from .contracts import TaskIdentity, canonical, period_matches
from .engine import Engine, Result, collection_page_scope, store_collection_result, task_identity
from .faults import DriverLost, Fault, decide, driver_gone
from .ledger import Ledger
from .production_accounting import (
    ProductionLog, last_response_end, pacing_wait, request_metrics, retry_state,
)
from .production_handoff import SOURCE, _read_only, ensure_receipt, validate_scope
from .recon import _alarm, _background_paths, _telemetry_paths
from .sampling import _attach_or_stop, _cancel
from .sampling_decoders import load_decoder
from .spec import reviewed_component_timeout, scope_key
from .validate import Response, evaluate

# Only browser-confirmed terminal network failures with no HTTP headers are
# refundable. A cancelled wait or missing body after headers is still unknown.
NO_HTTP_FAILURES = {
    "net::ERR_CONNECTION_REFUSED", "net::ERR_CONNECTION_TIMED_OUT",
    "net::ERR_TIMED_OUT", "net::ERR_CONNECTION_CLOSED", "net::ERR_CONNECTION_RESET",
    "net::ERR_EMPTY_RESPONSE", "net::ERR_NAME_NOT_RESOLVED", "net::ERR_ADDRESS_UNREACHABLE",
    "net::ERR_SSL_PROTOCOL_ERROR", "net::ERR_SSL_VERSION_OR_CIPHER_MISMATCH",
    "net::ERR_NETWORK_CHANGED", "net::ERR_INTERNET_DISCONNECTED", "net::ERR_CONNECTION_FAILED",
}
DEFERRED = {"production_site_unavailable", SITE_SERVICE_UNAVAILABLE, "production_pacing_wait",
            "handoff_request_budget_exhausted", "stop_all_requested", "production_interrupted"}
JILIN_MEMBER_SCOPE_MISSING = "jilin_native_member_scope_missing"
JILIN_PREPARATION_FAULTS = {
    "jilin_date_form_changed", "jilin_date_form_range_not_blank", "jilin_date_input_changed",
    "jilin_date_range_requires_preselected_bounds", "jilin_native_control_event_unbound",
    "jilin_native_date_model_changed", "jilin_native_date_model_not_stable", "jilin_native_date_picker_missing",
    "jilin_native_date_picker_disabled", "jilin_native_date_picker_readonly",
    "jilin_native_date_view_not_ready", "jilin_native_page_control_missing", "jilin_native_page_info_missing",
    "jilin_native_page_size_unlisted", "jilin_native_page_target_unavailable", "jilin_native_pager_state_changed",
    JILIN_MEMBER_SCOPE_MISSING,
    "jilin_page_size_requires_preselection", "jilin_unique_pager_required", "jilin_unique_query_button_required",
}
JILIN_PREPARATION_RECHECK_UNSENT = "jilin_preparation_recheck_unsent"
JILIN_PERIOD_REVIEW_ATTEMPT = "jilin_page_period_review_attempt"
JILIN_PERIOD_ISOLATED = f"isolated:{PAGE_PERIOD_REVIEW}"
JILIN_SAME_PAGE_SCOPE_STOPS = {"sampling_data_before_call", "sampling_request_outside_scope"}
JILIN_UNSENT_SCOPE_STOPS = JILIN_SAME_PAGE_SCOPE_STOPS | {"sampling_other_page_request"}
JILIN_SCOPE_HOLD_ATTEMPT = "jilin_scope_hold_attempt"
JILIN_MENU_HOLD_ATTEMPT = "jilin_menu_hold_attempt"
JILIN_MENU_COOLDOWN_SECONDS = 30 * 60
JILIN_MENU_HOLDS_TO_STOP = 3
CONSUMED_QUERY = "consumed_identity_requires_review"
CONSUMED_FILE = "consumed_file_requires_review"
ANNUAL_START = date(2026, 1, 1)
_JILIN_COMPREHENSIVE_PREFIX = "/px-settlement-infpubquery/"
JILIN_COMPREHENSIVE_NAVIGATION_POSTS = frozenset(_JILIN_COMPREHENSIVE_PREFIX + name for name in (
    "ipProvinceUrl/queryProvinceUrlList", "pSysparamConfig/getFootContact", "ipHomeMenu/queryParent",
    "pSysparamConfig/getFootProg", "ipHomeMenu/changeInformationTypeIdNew", "ipNoticeApply/getRollNoticeApplyData",
    "ipDisclosureApply/getHot", "ipDisclosureApply/getLatest",
))
JILIN_COMPREHENSIVE_PUBLISH_TYPE = _JILIN_COMPREHENSIVE_PREFIX + "ipParameterConfiguration/getByConditionByPublishType"
# Grid overview and standards already use this config on section switches;
# JL450 uses the same endpoint (observed on its policy leaf).
JILIN_COMPREHENSIVE_SECTION_POSTS = {
    section: frozenset({JILIN_COMPREHENSIVE_PUBLISH_TYPE}) for section in ("政策规则", "标准规范", "电网概况", "市场运营")
}
JILIN_COMPREHENSIVE_OPTIONAL_POSTS = frozenset(_JILIN_COMPREHENSIVE_PREFIX + name for name in (
    "ipMemberFolder/queryMemberFolders", "ipMemberFolder/queryMemberFoldersAndMenus", "pSysparamConfig/getZxMenuConfig",
))
JILIN_OPTIONAL_SECTION_POSTS = frozenset(_JILIN_COMPREHENSIVE_PREFIX + name for name in (
    "intelligentRecommend/getRecommendDatas", "pSysparamConfig/getMemberNewInfoCode",
    "intelligentRecommend/getTzggFwznDatas",
))
JILIN_MEMBER_LIST_PATH = _JILIN_COMPREHENSIVE_PREFIX + "ipMembersDisclosureNew/queryMembersDisApply"
JILIN_MEMBER_INIT_PATHS = frozenset({MEMBER_CONFIG, MEMBER_TABS})
JILIN_COMPREHENSIVE_UNPROVEN = "jilin_comprehensive_navigation_unproven"
JILIN_COMPREHENSIVE_AMBIGUOUS = "jilin_comprehensive_target_origin_ambiguous"
JILIN_LEAF_RENDER_MISMATCH = "jilin_comprehensive_leaf_render_mismatch"
JILIN_SNAPSHOT_PROOF = "jilin_snapshot_page"
JILIN_BEFORE_LEAF_CLICK = "jilin_comprehensive_before_click_not_sent"
JILIN_LEAF_DUPLICATE = "jilin_comprehensive_duplicate_click_request_not_sent"
JILIN_SNAPSHOT_COMPANION_UNPROVEN = "jilin_snapshot_companion_not_sent"
JILIN_COMPREHENSIVE_UNREADY = frozenset({
    "jilin_category_missing", "jilin_category_tree_not_loaded", MENU_LEAF_NOT_LOADED,
    "jilin_report_view_not_ready", LEAF_QUERY_MISSING, LEAF_QUERY_UNPROVEN, "jilin_report_selection_changed",
    "jilin_page_period_not_set",
    "jilin_snapshot_native_page_not_ready",
})
JILIN_MENU_TREE_INVALID = "jilin_menu_tree_response_invalid"
JILIN_CROSS_PAGE_REVIEW = "isolated:jilin_cross_page_duplicates"
JILIN_MONTH_PICKER_MISSING = "jilin_native_date_picker_missing"
JILIN_COLD_MENU_DATASETS = frozenset({"JL450", "JL596"})
JILIN_RECHECK_PREPARATION_FAULTS = JILIN_PREPARATION_FAULTS | JILIN_COMPREHENSIVE_UNREADY | {JILIN_COMPREHENSIVE_UNPROVEN}
JILIN_OPTIONAL_TICKET_MENU = "/px-gateway/GatewayConfig/getMenuListByTicket"
JILIN_PAGE_VIEW_STATISTICS = "/px-gateway/GatewayConfig/recordPageViews"
JILIN_OPTIONAL_COMPANION_POSTS = frozenset({
    "/px-service-imembershare/configRegister/queryConfigByCode",
    "/px-service-omemberregister/getApplication/queryMarketId",
})
JILIN_OPTIONAL_COMPANION_NOT_SENT = "jilin_optional_companion_not_sent"
JILIN_SPOT_PRICE_INIT_LIST = "/px-spottrade-sn-out/spottradeGeneral/queryList3"
JILIN_WATCH_DEFAULT_RESET_UNVERIFIED = "jilin_watch_default_reset_unverified"


def _jilin_continuation(request):
    args = request.get("args", ())
    return (request.get("_jilin_page_identity") is not None and len(args) > 1
            and type(args[1]) is int and args[1] > 1)


def _jilin_page_requests_unsent(ledger, attempt, path):
    """The report route must not have been sent, even as a default query."""
    return ledger.db.execute(
        "SELECT 1 FROM production_requests r JOIN attempts a ON a.id=r.attempt_id WHERE a.id=? "
        "AND NOT COALESCE(r.started_at>=a.started_at AND r.ended_at>=r.started_at "
        "AND (a.finished_at IS NULL OR r.ended_at<=a.finished_at) AND "
        "((r.outcome='not_sent' AND r.charged=0 AND r.http_status IS NULL) OR "
        "(r.outcome='finished' AND r.charged=1 AND r.http_status=200 AND r.reason IS NULL AND r.path<>?)), 0) LIMIT 1",
        (attempt, path),
    ).fetchone() is None


def annual_periods(spec, day=None):
    kind = spec.period["kind"]
    return [label for label in spec.periods_to_collect(on=day) if periods.parse(kind, label) >= ANNUAL_START]


def _legacy_tombstone(ledger, identity, code, snapshots):
    key = identity.key
    file = None
    if code == CONSUMED_FILE:
        if not identity.file_key:
            return None
        file = ledger.db.execute("SELECT identity_key,source_ref FROM file_tombstones WHERE file_key=?",
                                 (identity.file_key,)).fetchone()
        if file is None:
            return None
        key = file["identity_key"]
    rows = ledger.db.execute("SELECT * FROM legacy_records WHERE consumed=1 AND identity_key=?", (key,)).fetchall()
    if len(rows) != 1:
        return None
    row = rows[0]
    if (row["source_id"] != SOURCE or row["snapshot_sha256"] not in snapshots
            or rechecks._source_attempt(row["legacy_key"]) is None
            or row["state"] not in ("saved", "empty", "failed", "unknown")):
        return None
    if file:
        if file["source_ref"] != f"{SOURCE}:{row['snapshot_sha256']}":
            return None
        try:
            value = json.loads(row["identity_json"])
            original = TaskIdentity(**{key: field for key, field in value.items() if key != "version"})
            if (row["identity_json"] != canonical(original.document()).decode() or original.key != key
                    or original.file_key != identity.file_key):
                return None
        except (ValueError, TypeError, KeyError, AttributeError):
            return None
    elif row["identity_json"] != canonical(identity.document()).decode():
        return None
    return row


def _task_attempts_allow_isolation(ledger, identity, period, scope):
    """Only previously completed earlier pages may have been charged for this task."""
    db = ledger.db
    prefix = f"{scope}.p" if scope else "p"
    identity_key, file_key = identity.key, identity.file_key
    same_file_sql = ("json_extract(i.identity_json,'$.operation')='attachment' "
                     "AND json_extract(i.identity_json,'$.dimensions.file_id')=? "
                     "AND json_extract(i.identity_json,'$.province')=? AND json_extract(i.identity_json,'$.account_alias')=?"
                     if file_key else "0")
    file_args = (identity.dimensions["file_id"], identity.province, identity.account_alias) if file_key else ()
    attempts = db.execute(
        f"SELECT a.*,i.identity_key,i.identity_json,({same_file_sql}) AS same_file, "
        "a.id IN (SELECT attempt_id FROM released_attempts) AS released "
        "FROM attempts a LEFT JOIN attempt_identities i ON i.attempt_id=a.id "
        f"WHERE a.kind IN ('collect','sample') AND ((a.dataset=? AND a.period=?) OR i.identity_key=? OR ({same_file_sql}))",
        (*file_args, identity.dataset, period, identity_key, *file_args)).fetchall()
    for attempt in attempts:
        same_task = (attempt["dataset"], attempt["period"]) == (identity.dataset, period)
        page_suffix = attempt["scope"][len(prefix):] if attempt["scope"].startswith(prefix) else ""
        page = int(page_suffix) if (identity.page is not None and page_suffix.isascii()
                                    and page_suffix.isdigit() and len(page_suffix) <= 10) else None
        if page is not None and collection_page_scope(scope, page) != attempt["scope"]:
            page = None
        same_identity = attempt["identity_key"] == identity_key or attempt["same_file"]
        if not same_identity and not (same_task and (attempt["scope"] == scope or page is not None)):
            continue
        requests = db.execute("SELECT * FROM production_requests WHERE attempt_id=?", (attempt["id"],)).fetchall()
        if attempt["finished_at"] is None or any(
            row["ended_at"] is None or not attempt["started_at"] <= row["started_at"] <= row["ended_at"] <= attempt["finished_at"]
            for row in requests
        ):
            return False
        facts = [(row["outcome"], row["charged"], row["http_status"]) for row in requests]
        if attempt["outcome"] == "not_sent" and all(fact == ("not_sent", 0, None) for fact in facts):
            continue
        if (same_identity or not same_task or page is None or not 1 <= page < identity.page or attempt["kind"] != "collect"
                or attempt["released"] or attempt["outcome"] not in ("success", "empty")
                or not (200 <= (attempt["http_status"] or 0) < 300)):
            return False
        expected = TaskIdentity(identity.province, identity.account_alias, identity.dataset, identity.period,
                                identity.dimensions, page, identity.operation)
        if (attempt["identity_key"] != expected.key or attempt["identity_json"] != canonical(expected.document()).decode()
                or not any(fact[0] == "finished" and fact[1] == 1 for fact in facts)
                or any(not (outcome == "not_sent" and charged == 0 and status is None
                            or outcome == "finished" and charged == 1 and 200 <= (status or 0) < 300)
                       for outcome, charged, status in facts)):
            return False
    return True


def legacy_conflict(ledger, identity, *, period, scope, code):
    """Read the exact approved sampling conflict and rule out an unresolved production send."""
    if identity.province != "jilin" or code not in (CONSUMED_QUERY, CONSUMED_FILE):
        return None
    handoff = ledger.handoff() or {}
    if ((handoff.get("province"), handoff.get("account_alias")) != (identity.province, identity.account_alias)
            or identity.dataset not in handoff.get("scope", ())):
        return None
    if identity.operation in ("attachment", "article"):
        item = ledger.item(identity.dataset, period, scope) or {}
        dimension = ({"file_id": (item.get("attachment") or {}).get("id")} if identity.operation == "attachment"
                     else {"record_id": item.get("record_id")})
        if (not item or identity.dimensions != dimension
                or identity.document()["period"] != {"kind": "snapshot", "anchor": "undated"}):
            return None
    else:
        dimensions = {key: value for key, value in identity.dimensions.items() if key != "_page_size"}
        if (scope != scope_key(dimensions)
                or not period_matches(period, identity.period["kind"], identity.document()["period"])):
            return None
    task = ledger.task(identity.dataset, period, scope)
    if task is None or task["status"] != "pending" or ledger.unsettled() or pending_requests(ledger):
        return None
    snapshots = {row["snapshot_sha256"] for row in handoff["snapshots"] if row["source_id"] == SOURCE}
    tombstone = _legacy_tombstone(ledger, identity, code, snapshots)
    if tombstone is None or not _task_attempts_allow_isolation(ledger, identity, period, scope):
        return None
    return {"dataset": identity.dataset, "period": period, "scope": scope, "page": identity.page,
            "legacy_key": tombstone["legacy_key"], "state": tombstone["state"], "code": code,
            "reason": "isolated:" + code}


class _TaskIsolated(Exception):
    """The exact task settled before a new request was begun."""


def _has_snapshot_leaf(spec):
    return (spec.period["kind"] == "snapshot" and not spec.scopes and spec.documents is None
            and spec.request.get("path") in COMPREHENSIVE_LEAF_PATHS
            and (spec.source.get("menu_path") or [None])[0] == "综合查询"
            and comprehensive_snapshot_page({**spec.request, "_jilin_navigation": navigation_plan(spec),
                                             "_jilin_page_identity": True}))


def _snapshot_response_spec(spec):
    return {**spec.response, "data_field": spec.request["pagination"]["records"]}


@dataclass
class _ComprehensiveLeaf:
    frame: object
    request: dict
    menu_id: str
    click_id: str | None = None
    clicked: bool = False
    candidate: int | None = None
    render: dict | None = None


class ProductionGate(SampleGate):
    def _extended_jilin_list_wait(self, request):
        return (self.engine.province.id == "jilin" and request is self.target and self.operation is not None
                and self.operation[1].get("_jilin_collect_list") is True)

    def _request_timeout(self, request):
        return 90 if self._extended_jilin_list_wait(request) else super()._request_timeout(request)

    def _response_body_timeout(self, request):
        return 120 if self._extended_jilin_list_wait(request) else super()._response_body_timeout(request)

    def __init__(self, page, engine, log, stopped, *, dataset_paths, background_paths, telemetry_paths):
        super().__init__(page, engine.province.origin, engine.instance, max_business_requests=sys.maxsize,
                         interval=engine.policy.response_interval_seconds,
                         request_timeout=engine.policy.request_timeout_seconds, log=log,
                         background_paths=background_paths, telemetry_paths=telemetry_paths,
                         dataset_paths=dataset_paths, classify_service_unavailable=engine.province.id == "jilin")
        self.engine, self.user_stop = engine, stopped
        self._seen = WeakKeyDictionary()
        self._headers = WeakSet()
        self._terminal_failures = WeakSet()
        self._list_abort_start = None
        self._list_abort_finished = None
        self._list_frame_epoch = 0
        self._list_frame_tracking = False
        self.before_header_failure = None
        self.retry_guard = None
        self.attempt = None
        self.lane = None
        self.refusal = None
        self.stage = None
        self.navigation_request = None
        self.prepared_jilin_frame = None
        self.recheck_source_attempt = None
        self.entry_document_seen = False
        self.operation_path = None
        self.request_sequences = WeakKeyDictionary()
        self.business_handlers = {}
        self.stop_trigger_sequence = None
        self.finished_target_sequence = self.stopping_companion_sequence = None
        self.day_recollect = False
        self.comprehensive_refusal_sequence = None
        self.comprehensive_query = self.comprehensive_native_phase = self.comprehensive_first_match = None
        self.comprehensive_sent_conflict = None
        self.comprehensive_leaf = None
        self.snapshot_operation = False
        self.member_leaf_dataset = None
        self.member_type = None
        self.member_config_finished = self.member_tabs_finished = False
        self.dataset_scope_stop = None
        self.attachment_detail_capture = None
        self.attachment_home_paths = set()
        prior_end = last_response_end(engine.ledger)
        if prior_end:
            self.last_end = self.clock() - max(0, engine.clock() - prior_end)

    def _block(self, reason):
        category = {
            "observation_http_401": "auth", "observation_http_403": "permission",
            "observation_http_429": "rate_limit", "observation_rate_limited": "rate_limit",
            "observation_business_unauthenticated": "auth", "observation_business_denied": "permission",
            "observation_login_route": "auth", "observation_login_form": "auth", "observation_logout": "auth",
            "observation_captcha": "auth", "production_auth_html": "auth",
        }.get(reason, "unknown")
        status = reason.removeprefix("observation_http_") if reason.startswith("observation_http_") else None
        self.engine.state.block(reason, category=category, keepalive_allowed=False,
                                http_status=int(status) if status else None)

    def _rate_limit_evidence(self, category):
        return {"rate_limit_trigger": category} if self.engine.province.id == "jilin" else {}

    @asynccontextmanager
    async def attachment_detail_probe(self, listing_attempt):
        await self.wait_idle()
        if (self.engine.province.id != "jilin" or self.closed or self.user_stop.is_set()
                or self.engine.state.control().get("stop_all") or self.engine.state.blocked()
                or self.attempt is not None or self.operation is not None or self.inflight
                or self.attachment_detail_capture is not None):
            raise Fault("jilin_attachment_detail_probe_unavailable", "local", unsent=True)
        requests = []
        self.attachment_detail_capture = (listing_attempt, requests)
        try:
            self.record("jilin_attachment_detail_probe_armed", listing_attempt=listing_attempt)
            yield requests
        finally:
            try:
                await self.wait_idle()
            finally:
                self.attachment_detail_capture = None

    async def handle(self, route):
        if self.attachment_detail_capture is None:
            return await super().handle(route)
        listing_attempt, requests = self.attachment_detail_capture
        task = asyncio.current_task()
        self._handlers.add(task)
        try:
            request = route.request
            parsed = urlsplit(request.url)
            same_origin = f"{parsed.scheme}://{parsed.netloc}" == self.origin
            main_frame = not self._worker(request) and request.frame == self.page.main_frame
            if len(requests) <= 16:
                detail = {"same_origin": same_origin, "main_frame": main_frame,
                          "resource_type": request.resource_type, "method": request.method,
                          "outcome": "not_sent"}
                if (same_origin and main_frame and request.resource_type in ("xhr", "fetch")
                        and re.fullmatch(r"/px-[A-Za-z0-9/_-]{1,160}", parsed.path)):
                    detail.update(request_structure(request))
                self.record("jilin_attachment_detail_probe_not_sent", listing_attempt=listing_attempt, **detail)
                requests.append(detail)
        finally:
            try:
                await self._abort_route(route)
            finally:
                self._handlers.discard(task)

    def _category(self, request):
        category = super()._category(request)
        if self.snapshot_operation and urlsplit(request.url).path in COMPREHENSIVE_LEAF_PATHS:
            # A report path cannot escape the click guard by changing frame,
            # origin, method or Playwright resource classification.
            return "business"
        return category

    def _response_event(self, response):
        self._headers.add(response.request)
        if not self.closed and response.status in (401, 403, 412, 429) and response.request in self._active:
            self.stop_trigger_sequence = self.request_sequences.get(response.request)
        if (self.stage == "entry" and response.request.resource_type == "document"
                and response.request.frame == self.page.main_frame):
            self.entry_document_seen = True
        super()._response_event(response)

    def _request_failed_event(self, request):
        if request in self._active:
            self._terminal_failures.add(request)
            if self._list_abort_start is not None and self._list_abort_start[0] is request:
                self._list_abort_finished = self.clock()
        super()._request_failed_event(request)

    async def __aenter__(self):
        result = await super().__aenter__()
        if self.engine.province.id == "jilin" and hasattr(self.page, "on"):
            self.page.on("framenavigated", self._list_frame_changed)
            self.page.on("framedetached", self._list_frame_changed)
            self._list_frame_tracking = True
        return result

    async def __aexit__(self, *exc):
        try:
            return await super().__aexit__(*exc)
        finally:
            if self._list_frame_tracking:
                self._list_frame_tracking = False
                self.page.remove_listener("framenavigated", self._list_frame_changed)
                self.page.remove_listener("framedetached", self._list_frame_changed)

    def _list_frame_changed(self, frame):
        start = self._list_abort_start
        if start is not None and (frame is start[1] or frame is self.page.main_frame):
            self._list_frame_epoch += 1

    def _business_request_recorded(self, request):
        super()._business_request_recorded(request)
        if (self._list_frame_tracking and self._extended_jilin_list_wait(request)
                and self.operation[1].get("_jilin_in_place_list_retry") is True):
            self._list_abort_finished = None
            self._list_abort_start = (request, request.frame, request.frame.url, self.page.url,
                                      self._list_frame_epoch, self.clock())

    def _page_timeout_aborted(self, request):
        start = self._list_abort_start
        finished = self._list_abort_finished
        if (not self._list_frame_tracking or start is None or start[0] is not request or finished is None
                or self.user_stop.is_set()):
            return False
        _, frame, frame_url, page_url, frame_epoch, started = start
        return (frame is request.frame and not frame.is_detached() and frame.url == frame_url
                and self.page.url == page_url and self._list_frame_epoch == frame_epoch and finished - started >= 55)

    def _hold_before_header_failure(self, request, observed, sequence, failure):
        bound = self.operation[1] if self.operation is not None else {}
        if (self.closed or self.refusal or self.before_header_failure or self.stage is not None
                or self.retry_guard is not None or not self._extended_jilin_list_wait(request)
                or bound.get("_jilin_in_place_list_retry") is not True or request not in self._terminal_failures
                or observed.finish_confirmed or observed.response_complete or request in self._headers
                or request.method != "POST" or urlsplit(request.url).path != list_retry.LIST_QUERY):
            return False
        error_code = getattr(request, "failure", None)
        page_timeout = (failure == "failed" and error_code == "net::ERR_ABORTED" and self._page_timeout_aborted(request))
        if error_code not in NO_HTTP_FAILURES and not page_timeout:
            return False
        self.before_header_failure = (self.attempt, sequence, failure)
        return "page_timeout_aborted" if page_timeout else True

    def _cleanup_is_settled(self):
        if super()._cleanup_is_settled():
            return True
        if (not isinstance(self.log, ProductionLog) or self.blocked or self.error or self.inflight
                or self._serial.locked() or self._active or self._waiting_business):
            return False
        ledger = self.engine.ledger
        try:
            return not ledger.unsettled() and all(
                row["outcome"] == "unknown" and list_retry.resolved(ledger.db, row["attempt_id"])
                == (self.log.run, row["sequence"], row["attempt_id"])
                for row in ledger.db.execute("SELECT attempt_id,sequence,outcome FROM production_requests "
                                             "WHERE run=? AND outcome IN ('pending','unknown')", (self.log.run,)))
        except (ValueError, sqlite3.Error):
            return False

    def stop(self, reason, *, block=True, source="page_guard", complete_failure=False):
        # The synchronous SampleGate rejection runs inside the exact route
        # handler. Capture the boundary now: draining later cannot prove that
        # nothing was in flight when the scope guard stopped the operation.
        if (self.engine.province.id == "jilin" and not (self.closed or block or complete_failure)
                and reason in JILIN_SAME_PAGE_SCOPE_STOPS and self.attempt is not None and self.operation_path
                and not (self.target_sent or self.inflight or self._active or self.refusal)
                and self.recheck_source_attempt is None and not self.day_recollect
                and (actual := self.business_handlers.get(asyncio.current_task())) is not None):
            self.dataset_scope_stop = (self.attempt, self.operation_path, reason, self.request_sequences.get(actual))
        # The common stop annotates every in-flight request. Only the handler
        # actually raising it (or the exact response event above) is proof.
        if self.finished_target_sequence is not None and not self.closed and source == "request_handler":
            current = self.business_handlers.get(asyncio.current_task())
            observed = self._active.get(current)
            if observed is not None and (not reason.startswith("observation_http_")
                                         or reason == f"observation_http_{observed.http_status}"):
                self.stop_trigger_sequence = self.request_sequences.get(current)
        super().stop(reason, block=block, source=source, complete_failure=complete_failure)

    def mark_prepared_jilin_frame(self, frame, request):
        self.prepared_jilin_frame = (frame, request)

    def resume_after_jilin_page_isolation(self, entry):
        reason = entry["refusal_reason"]
        if (self.engine.province.id != "jilin" or reason not in JILIN_SAME_PAGE_SCOPE_STOPS
                or self.reason != reason or not self.closed or not self.stopped.is_set()
                or self.target_sent or self._handlers or self._tasks or self.user_stop.is_set()
                or self.page.is_closed()
                or self.engine.state.blocked() or self.engine.state.control().get("stop_all")
                or not self._cleanup_is_settled()):
            return
        if any(value is not None for value in (self.attempt, self.log.attempt, self.stage, self.navigation_request,
                                                self.operation, self.target, self.reply, self.prepared_jilin_frame,
                                                self.failed_request, self.refusal, self.recheck_source_attempt)):
            return
        # Both reasons come from the same-page branch of SampleGate. Tie the
        # soft stop to the audited refusal in this settled continuation.
        refused = self.engine.ledger.db.execute(
            "SELECT 1 FROM production_requests WHERE run=? AND attempt_id=? AND reason=? "
            "AND outcome='not_sent' AND charged=0 AND http_status IS NULL LIMIT 1",
            (self.log.run, entry["attempt"], reason),
        ).fetchone()
        if refused is None:
            return
        self.record("production_jilin_page_gate_resumed", isolated_attempt_id=entry["attempt"],
                    dataset=entry["dataset"], page_number=entry["next_page"], reason=reason)
        # This task is already isolated. The next task must obtain its own
        # attempt and binding. The gate's request budget and spacing still apply.
        self.closed = False
        self.reason = None
        self.stopped.clear()

    def _dataset_scope_unsent(self, attempt):
        if (self.dataset_scope_stop is None or self.dataset_scope_stop[0] != attempt
                or self.reason != self.dataset_scope_stop[2] or not self.closed or not self.stopped.is_set()
                or self.blocked or self.error is not None or self.failed_request or self.refusal or self.target_sent
                or self.inflight or self._active or self._waiting_business or self._serial.locked()
                or self._handlers or self._tasks or self.business_handlers or self.user_stop.is_set()
                or self.page.is_closed() or self.engine.state.blocked() or self.engine.state.control().get("stop_all")):
            return False
        _, path, reason, sequence = self.dataset_scope_stop
        ledger = self.engine.ledger
        if pending_requests(ledger) or not _jilin_page_requests_unsent(ledger, attempt, path):
            return False
        # Finished 200 companions may be charged, but no target-path request
        # was sent, and the actual refusal must be in this run and attempt.
        return ledger.db.execute(
            "SELECT 1 FROM production_requests WHERE attempt_id=? AND run=? AND sequence=? AND reason=? "
            "AND outcome='not_sent' AND charged=0 AND http_status IS NULL "
            "AND NOT EXISTS (SELECT 1 FROM production_requests WHERE attempt_id=? AND run<>?) LIMIT 1",
            (attempt, self.log.run, sequence, reason, attempt, self.log.run),
        ).fetchone() is not None

    def resume_after_jilin_dataset_hold(self, dataset, attempt, reason):
        if (not self._dataset_scope_unsent(attempt) or self.reason != reason or not self._cleanup_is_settled()
                or any(value is not None for value in (self.attempt, self.log.attempt, self.stage,
                                                       self.navigation_request, self.operation, self.target, self.reply,
                                                       self.prepared_jilin_frame, self.recheck_source_attempt))):
            return
        hold = (self.engine.state.read("dataset_holds", {}) or {}).get(dataset, {})
        if (hold.get("reason") != "unsent:" + reason or hold.get("status") != "paused"
                or hold.get("until") is not None):
            return
        settled = self.engine.ledger.db.execute(
            "SELECT 1 FROM attempts WHERE id=? AND dataset=? AND kind='collect' AND outcome='not_sent' AND reason=? "
            "AND finished_at>=started_at AND http_status IS NULL AND business_status IS NULL "
            "AND id NOT IN (SELECT attempt_id FROM released_attempts)", (attempt, dataset, reason),
        ).fetchone()
        if settled is None:
            return
        self.record("production_jilin_dataset_gate_resumed", held_attempt_id=attempt, dataset=dataset, reason=reason)
        self.dataset_scope_stop = None
        self.closed = False
        self.reason = None
        self.stopped.clear()

    def expect(self, frame, request):
        self.prepared_jilin_frame = None
        super().expect(frame, request)
        if self.comprehensive_query:
            self.comprehensive_native_phase = "native_call"
            self.record("jilin_comprehensive_native_action", action_phase=self.comprehensive_native_phase,
                        dataset=request["_jilin_navigation"]["dataset"], action="component_query",
                        frame_role="bound_main" if frame == self.page.main_frame else "bound_report")

    def native_call_returned(self, request):
        if self.comprehensive_native_phase != "native_call":
            return
        self.comprehensive_native_phase = "native_returned"
        self.record("jilin_comprehensive_native_action", action_phase=self.comprehensive_native_phase,
                    dataset=request["_jilin_navigation"]["dataset"], action="component_query",
                    first_match_sequence=self.comprehensive_first_match, target_sent=self.target_sent)

    def begin_operation(self, request=None):
        super().begin_operation(request)
        self.comprehensive_refusal_sequence = None
        self.day_recollect = bool(request and request.get("_jilin_day_recollect"))
        self.operation_path = request.get("path") if request else None
        plan = (request and request.get("_jilin_navigation")) or {}
        self.comprehensive_query = (self.operation_path if self.engine.province.id == "jilin"
                                    and plan.get("entry") == COMPREHENSIVE and plan["binding"].get("component") else None)
        self.comprehensive_native_phase = self.comprehensive_first_match = None
        self.comprehensive_sent_conflict = None
        self.comprehensive_leaf = None
        self.snapshot_operation = (self.engine.province.id == "jilin" and comprehensive_snapshot_page(request))
        self.member_leaf_dataset = plan.get("dataset") if self.comprehensive_query else None
        self.member_type = None
        self.member_config_finished = self.member_tabs_finished = False
        self.dataset_scope_stop = None
        self.request_sequences.clear()
        self.stop_trigger_sequence = None
        self.finished_target_sequence = self.stopping_companion_sequence = None

    def _optional_companion_frame(self, request, path):
        if (self.engine.province.id != "jilin" or self.closed or self.passive or self.refusal
                or request.method != "POST" or request.resource_type not in ("xhr", "fetch")
                or path in self.dataset_paths or path == self.operation_path):
            return None
        parsed = urlsplit(request.url)
        if parsed.path != path or f"{parsed.scheme}://{parsed.netloc}" != self.origin:
            return None
        binding = self.operation or self.prepared_jilin_frame
        frame = request.frame
        frame_url = urlsplit(frame.url)
        if (frame.page != self.page or frame.is_detached()
                or f"{frame_url.scheme}://{frame_url.netloc}" != self.origin):
            return None
        if frame == self.page.main_frame:
            return "main"
        if binding and frame == binding[0]:
            return "report"
        if self.stage and same_route(frame.url, self.navigation_request["frame"], self.origin):
            return "report"
        return "same_origin_sibling"

    def _optional_ticket_menu_frame(self, request):
        return self._optional_companion_frame(request, JILIN_OPTIONAL_TICKET_MENU)

    async def _business(self, route, menu, sequence):
        if self.attempt is None:
            return await self._abort(route, menu, sequence, reason="production_outside_operation")
        actual = route.request
        if self.before_header_failure is not None or self.retry_guard is not None and (
                self.operation is None or self.attempt == self.retry_guard
                or not _matches(actual, actual.frame, *self.operation)):
            return await self._abort(route, menu, sequence, reason="jilin_list_retry_companion_not_sent")
        if self.comprehensive_query:
            try:
                self._record_comprehensive_candidate(actual, sequence)
            except Exception:
                self.stop("observation_evidence_write_failed")
                return await self._abort(route, menu, sequence)
        strict_navigation = (self.engine.province.id == "jilin" and self.stage in (
            "entry", "section", "attachment_home", "attachment_home_search")
                             and self.navigation_request["_jilin_navigation"].get("entry") == COMPREHENSIVE)
        if not strict_navigation and self.refusal == JILIN_COMPREHENSIVE_UNPROVEN:
            # Late default queries can arrive as the navigation context exits.
            # They belong to the refused attempt and must not soft-stop the owner.
            return await self._abort(route, menu, sequence, reason=self.reason or self.refusal)
        if (self.engine.province.id == "jilin" and self.stage == "entry"
                and self.navigation_request["_jilin_navigation"]["dataset"] == "JL245"
                and self._optional_companion_frame(actual, JILIN_PAGE_VIEW_STATISTICS) == "main"
                and not urlsplit(actual.url).query):
            try:
                self.record("production_jilin_optional_companion", sequence=sequence, path=JILIN_PAGE_VIEW_STATISTICS,
                            frame_role="main", phase=self.stage)
            finally:
                await self._abort(route, menu, sequence, reason=JILIN_OPTIONAL_COMPANION_NOT_SENT)
            return
        if not strict_navigation and (role := self._optional_ticket_menu_frame(actual)):
            try:
                self.record("production_jilin_optional_ticket_menu", sequence=sequence, frame_role=role,
                            phase=self.stage or ("bound" if self.operation else "preparation"))
            finally:
                await self._abort(route, menu, sequence, reason="jilin_optional_ticket_menu_not_sent")
            return
        if self.engine.province.id == "jilin":
            for path in JILIN_OPTIONAL_COMPANION_POSTS:
                role = self._optional_companion_frame(actual, path)
                if role is None:
                    continue
                try:
                    self.record("production_jilin_optional_companion", sequence=sequence, path=path,
                                frame_role=role, phase=self.stage or ("bound" if self.operation else "preparation"))
                finally:
                    await self._abort(route, menu, sequence, reason=JILIN_OPTIONAL_COMPANION_NOT_SENT)
                return
        if self.engine.province.id == "jilin":
            self.request_sequences[actual] = sequence
            task = asyncio.current_task()
            self.business_handlers[task] = actual
            try:
                if strict_navigation:
                    return await self._comprehensive_navigation_business(route, menu, sequence)
                return await self._operation_business(route, menu, sequence)
            finally:
                self.business_handlers.pop(task, None)
        return await self._operation_business(route, menu, sequence)

    def _record_comprehensive_candidate(self, request, sequence):
        path = urlsplit(request.url).path
        if path not in (self.comprehensive_query, JILIN_COMPREHENSIVE_DATA, JILIN_COMPREHENSIVE_MEMBER_DATA):
            return
        frame = request.frame
        bound = self.operation[0] if self.operation else None
        parsed = urlsplit(frame.url if frame is not None else "")
        if (frame is None or frame.page != self.page or frame.is_detached()
                or f"{parsed.scheme}://{parsed.netloc}" != self.origin):
            role = "other_frame"
        elif frame == bound:
            role = "bound_main" if frame == self.page.main_frame else "bound_report"
        else:
            role = "main" if frame == self.page.main_frame else "same_origin_sibling"
        if (self.comprehensive_leaf is not None and self.comprehensive_leaf.candidate is not None
                and request is not self.target):
            state = "one_click_candidate_already_bound"
        elif (path == self.comprehensive_query and self.target_sent and self.operation and request is not self.target
                and role in ("bound_main", "bound_report") and _matches(request, frame, bound, self.operation[1])):
            state = "duplicate_after_send"
            self.comprehensive_sent_conflict = sequence
        elif self.closed or self.passive or self.refusal:
            state = "gate_closed"
        elif path != self.comprehensive_query:
            state = "other_report_path"
        elif not self.operation:
            state = "before_binding"
        elif frame != bound or role == "other_frame":
            state = "frame_mismatch"
        elif not _matches(request, frame, bound, self.operation[1]):
            state = "request_mismatch"
        elif self.target is not None:
            state = "overlapping_match"
        else:
            state = "first_match"
            self.comprehensive_first_match = sequence
        # Action phase and first match describe timing, not the JS initiator.
        self.record("jilin_comprehensive_query_candidate", sequence=sequence, path=path, method=request.method,
                    frame_role=role, action_phase=self.stage or self.comprehensive_native_phase or "before_native_call",
                    match_state=state, first_match_sequence=self.comprehensive_first_match, target_sent=self.target_sent)

    async def _comprehensive_navigation_business(self, route, menu, sequence):
        actual = route.request
        if self.closed or self.passive or (self.refusal and self.refusal != JILIN_COMPREHENSIVE_UNPROVEN):
            return await ObserveGate._business(self, route, menu, sequence)
        frame = actual.frame
        parsed = urlsplit(actual.url)
        path = parsed.path
        if self.stage == "attachment_home_search":
            title = self.navigation_request.get(attachment_preflight.HOME_SEARCH)
            if (isinstance(title, str) and title and path == attachment_preflight.HOME_LATEST_PATH
                    and not self.attachment_home_paths and not parsed.query and actual.method == "POST"
                    and actual.resource_type in ("xhr", "fetch") and frame == self.page.main_frame
                    and frame.page == self.page and not frame.is_detached()
                    and f"{parsed.scheme}://{parsed.netloc}" == self.origin
                    and any(same_route(frame.url, route, self.origin) for route in (COMPREHENSIVE, COMPREHENSIVE_HOME))):
                try:
                    body = actual.post_data_json
                except (ValueError, TypeError):
                    body = None
                if isinstance(body, dict):
                    data = body.get("data")
                    titles = [group["title"] for group in (body, data) if isinstance(group, dict) and "title" in group]
                    if titles == [title]:
                        self.attachment_home_paths.add(path)
                        return await ObserveGate._business(self, route, menu, sequence)
            if f"{parsed.scheme}://{parsed.netloc}" == self.origin:
                self.record("jilin_attachment_home_search_not_sent", sequence=sequence, **request_structure(actual))
            return await self._abort(route, menu, sequence, reason="jilin_attachment_home_search_unmatched")
        if self.stage == "attachment_home":
            allowed = {attachment_preflight.HOME_INITIALIZE_PATH, _JILIN_COMPREHENSIVE_PREFIX + "ipDisclosureApply/getLatest"}
            if (self.navigation_request.get(attachment_preflight.HOME_PREPARE) is True
                    and path in allowed and path not in self.attachment_home_paths and not parsed.query
                    and f"{parsed.scheme}://{parsed.netloc}" == self.origin and actual.method == "POST"
                    and actual.resource_type in ("xhr", "fetch") and frame == self.page.main_frame
                    and frame.page == self.page and not frame.is_detached()
                    and any(same_route(frame.url, route, self.origin) for route in (COMPREHENSIVE, COMPREHENSIVE_HOME))):
                self.attachment_home_paths.add(path)
                return await ObserveGate._business(self, route, menu, sequence)
            return await self._abort(route, menu, sequence, reason="jilin_attachment_home_outside_initialization_not_sent")
        main = (frame.page == self.page and frame == self.page.main_frame and not frame.is_detached()
                and same_route(frame.url, COMPREHENSIVE, self.origin))
        section = self.navigation_request["_jilin_navigation"].get("section")
        section_path = self.stage == "section" and path in JILIN_COMPREHENSIVE_SECTION_POSTS.get(section, ())
        optional_stage = self.stage in ("entry", "section")
        if main and actual.method == "POST" and (actual.resource_type in ("xhr", "fetch") or section_path):
            if path in COMPREHENSIVE_LEAF_PATHS:
                return await self._abort(route, menu, sequence, reason="production_navigation_default_not_sent")
            if path not in self.dataset_paths and path != self.navigation_request["path"]:
                if (self.stage == "section" and path == filter_trials.JL577_OPTIONAL_ENTRY and not parsed.query
                        and f"{parsed.scheme}://{parsed.netloc}" == self.origin and actual.resource_type in ("xhr", "fetch")
                        and self.navigation_request["_jilin_navigation"].get("dataset") == "JL577"
                        and self.navigation_request.get("_jilin_filter_inventory") is True
                        and self.navigation_request.get("_jilin_market_inventory_companion_review") == 43118):
                    return await self._abort(route, menu, sequence, reason=JILIN_OPTIONAL_COMPANION_NOT_SENT)
                if (optional_stage and not parsed.query
                        and f"{parsed.scheme}://{parsed.netloc}" == self.origin
                        and actual.resource_type in ("xhr", "fetch") and path in JILIN_OPTIONAL_SECTION_POSTS):
                    return await self._abort(route, menu, sequence, reason=JILIN_OPTIONAL_COMPANION_NOT_SENT)
                if path in JILIN_COMPREHENSIVE_OPTIONAL_POSTS:
                    return await self._abort(route, menu, sequence, reason="jilin_optional_member_menu_not_sent")
                if path in JILIN_COMPREHENSIVE_NAVIGATION_POSTS or section_path:
                    return await ObserveGate._business(self, route, menu, sequence)

        # Refuse all further admissions in this attempt. Do not close or cancel
        # the gate: an already forwarded request still owes a terminal result.
        self.refusal = JILIN_COMPREHENSIVE_UNPROVEN
        if self.comprehensive_refusal_sequence is None:
            self.comprehensive_refusal_sequence = sequence
        try:
            self.record("jilin_comprehensive_navigation_refused", path=path, method=actual.method, sequence=sequence,
                        frame_role="main" if main else "other_frame", category=section)
        finally:
            await self._abort(route, menu, sequence, reason=JILIN_COMPREHENSIVE_UNPROVEN)

    def expect_comprehensive_leaf(self, frame, request, menu_id, *, click_id=None):
        frame_url = getattr(frame, "url", None)
        checks = {
            "stage_leaf": self.stage == "leaf",
            "navigation_request": request is self.navigation_request,
            "main_frame": frame == self.page.main_frame,
            "comprehensive_route": isinstance(frame_url, str) and same_route(frame_url, COMPREHENSIVE, self.origin),
            "snapshot_page": comprehensive_snapshot_page(request),
            "menu_id_present": bool(menu_id),
        }
        args = request.get("args", ())
        self.record("jilin_comprehensive_leaf_preflight", frame_url=frame_url,
                    existing_leaf=self.comprehensive_leaf is not None,
                    page_number=args[1] if len(args) > 1 else None, **checks)
        if not all(checks.values()):
            raise Fault(LEAF_QUERY_MISSING, "local", unsent=True)
        if self.comprehensive_leaf is not None:
            existing = self.comprehensive_leaf
            if existing.frame == frame and existing.request is request and existing.menu_id == menu_id:
                return existing.click_id
            raise Fault(LEAF_QUERY_MISSING, "local", unsent=True)
        leaf = _ComprehensiveLeaf(frame, request, menu_id, click_id=click_id or uuid.uuid4().hex[:16])
        self.comprehensive_leaf = leaf
        self.record("jilin_comprehensive_leaf_click_armed", click_id=leaf.click_id,
                    frame_role="bound_main")
        return leaf.click_id

    def note_comprehensive_leaf_click_result(self, clicked):
        leaf = self.comprehensive_leaf
        if leaf is not None:
            leaf.clicked = clicked is True

    async def comprehensive_leaf_reply(self):
        return self.reply is not None

    async def finish_comprehensive_leaf(self):
        leaf = self.comprehensive_leaf
        if (leaf is None or self.reply is None or leaf.candidate is None
                or leaf.candidate != self.finished_target_sequence):
            raise Fault("jilin_comprehensive_complete_target_unproven", "unknown")
        if leaf.render is not None:
            return
        wanted = leaf.request
        result = await verify_leaf_reply(
            leaf.frame, wanted, leaf.menu_id, self.reply.body, timeout=min(self.timeout, 5), click_id=leaf.click_id,
            pagination=wanted.get("_jilin_snapshot_paging"), contract=wanted.get("_jilin_snapshot_contract"),
            origin=self.origin,
        )
        if result.get("ok") is True and wanted["args"][1] > 1:
            if result.get("page_size") != wanted["args"][2]:
                result = {**result, "ok": False, "reason": "continuation_page_size_changed"}
            elif result.get("reported_total") != wanted.get("_jilin_snapshot_total"):
                result = {**result, "ok": False, "reason": "continuation_total_changed"}
        if result.get("ok") is True and (size := wanted.get("_jilin_snapshot_resize")) is not None:
            if result.get("page_size") != size or result.get("reported_total", size + 1) > size:
                result = {**result, "ok": False, "reason": "native_size_trial_not_one_page"}
        leaf.render = result
        self.record("jilin_comprehensive_leaf_render_check", click_id=leaf.click_id, sequence=leaf.candidate,
                    response_sha256=hashlib.sha256(self.reply.body).hexdigest(), **result)

    async def _comprehensive_leaf_business(self, route, menu, sequence):
        leaf = self.comprehensive_leaf
        actual = route.request
        if self.closed or self.passive or self.refusal:
            return await self._abort(route, menu, sequence)
        if leaf is None or not leaf.clicked:
            return await self._abort(route, menu, sequence, reason=JILIN_BEFORE_LEAF_CLICK)
        wanted = leaf.request
        frame = actual.frame
        url = urlsplit(actual.url)
        if (self.stage != "leaf" or frame != leaf.frame or frame.page != self.page or frame.is_detached()
                or not same_route(frame.url, COMPREHENSIVE, self.origin)
                or url.username is not None or f"{url.scheme}://{url.netloc}" != self.origin
                or url.path != wanted["path"] or url.query or actual.method != "POST"
                or actual.resource_type not in ("xhr", "fetch", "other")):
            return await self._abort(route, menu, sequence, reason="jilin_comprehensive_click_request_mismatch")
        if leaf.candidate is not None:
            return await self._abort(route, menu, sequence, reason=JILIN_LEAF_DUPLICATE)
        # Claim synchronously before any browser call or wait for shared pacing.
        leaf.candidate = sequence
        self.operation, self.target = (frame, wanted), actual
        try:
            armed = await arm_leaf_render(frame, wanted, leaf.click_id)
        except Exception:
            armed = False  # only a missing post-response freshness proof, never a send matcher
        if self.closed or self.refusal:
            return await self._abort(route, menu, sequence)
        self.record("jilin_comprehensive_leaf_target_admitted", sequence=sequence, page_number=wanted["args"][1],
                    frame_role="bound_main", proof="first_post_after_confirmed_click", click_id=leaf.click_id,
                    candidate_after_click=True, render_baseline_armed=armed is True)
        return await ObserveGate._business(self, route, menu, sequence)

    def _member_leaf_request(self, request, path):
        if (self.closed or self.passive or self.refusal or self.stage != "leaf"
                or self.operation is not None or self.target_sent or request.method != "POST"
                or request.resource_type not in ("xhr", "fetch")):
            return False
        wanted = self.navigation_request
        if self.member_leaf_dataset in MEMBER_LISTS:
            if wanted["path"] != JILIN_MEMBER_LIST_PATH or wanted["_jilin_navigation"]["binding"].get("component") != "marketShowQueryZHC":
                return False
        elif self.member_leaf_dataset != "JL591" or path != MEMBER_CONFIG or not self.snapshot_operation:
            return False
        frame, parsed = request.frame, urlsplit(request.url)
        return (not parsed.query and f"{parsed.scheme}://{parsed.netloc}" == self.origin
                and frame is not None and frame == self.page.main_frame and frame.page == self.page and not frame.is_detached()
                and same_route(frame.url, COMPREHENSIVE, self.origin))

    def ready_member_type(self):
        if self.member_config_finished and self.member_tabs_finished and not self.inflight:
            return self.member_type
        return None

    async def _operation_business(self, route, menu, sequence):
        actual = route.request
        path = urlsplit(actual.url).path
        if self.member_leaf_dataset in MEMBER_LISTS | {"JL591"} and path in JILIN_MEMBER_INIT_PATHS:
            if self._member_leaf_request(actual, path):
                return await ObserveGate._business(self, route, menu, sequence)
            return await self._abort(route, menu, sequence, reason="jilin_member_init_outside_leaf_not_sent")
        if (self.member_leaf_dataset in MEMBER_LISTS and path == JILIN_MEMBER_LIST_PATH
                and self._member_leaf_request(actual, path)):
            return await self._abort(route, menu, sequence, reason="production_navigation_default_not_sent")
        if self.snapshot_operation:
            if path in COMPREHENSIVE_LEAF_PATHS:
                return await self._comprehensive_leaf_business(route, menu, sequence)
            frame = actual.frame
            # This leaf config POST was observed successfully (e.g. JL484).
            # A late or unproven companion cannot take a slot during proof.
            if (not (self.closed or self.passive or self.refusal) and self.stage == "leaf"
                    and self.finished_target_sequence is None and path == JILIN_COMPREHENSIVE_PUBLISH_TYPE
                    and actual.method == "POST" and not urlsplit(actual.url).query
                    and frame == self.page.main_frame and frame.page == self.page and not frame.is_detached()
                    and same_route(frame.url, COMPREHENSIVE, self.origin)):
                return await ObserveGate._business(self, route, menu, sequence)
            return await self._abort(route, menu, sequence, reason=JILIN_SNAPSHOT_COMPANION_UNPROVEN)
        if self.stage:
            wanted = self.navigation_request
            if actual.frame.page != self.page or not actual.frame.url.startswith(self.origin + "/"):
                self.stop("production_navigation_left_site")
                return await self._abort(route, menu, sequence)
            plan = wanted["_jilin_navigation"]
            if wanted.get("_jilin_native_report_month") and path == wanted["path"]:
                return await self._abort(route, menu, sequence, reason="production_navigation_default_not_sent")
            if (plan.get("entry") == COMPREHENSIVE and path == wanted["path"]
                    and plan["binding"].get("periodKind") in ("day", "month", "year")
                    and plan["binding"].get("dateLabels")):
                # The stored period belongs to the later bound native action,
                # never to a mount or a control's default query.
                return await self._abort(route, menu, sequence, reason="production_navigation_default_not_sent")
            if (self.recheck_source_attempt is not None or wanted.get("_jilin_day_recollect")
                    or self.stage == "filter_survey" or wanted.get("_jilin_filter_selection") is not None
                    or wanted.get("_jilin_filter_proof") or wanted.get("_jilin_filter_default_reset")
                    or self.stage == "controls" and plan["dataset"] in DISPATCH_DIAGNOSTICS) and path == wanted["path"]:
                return await self._abort(route, menu, sequence, reason="production_navigation_default_not_sent")
            if self.engine.province.id == "jilin" and _jilin_continuation(wanted) and path == wanted["path"]:
                # A cold leaf can query page one before the exact target is bound.
                return await self._abort(route, menu, sequence, reason="production_navigation_default_not_sent")
            if self.stage == "leaf" and path == self.comprehensive_query:
                # This shared report route cannot be sent as a leaf companion.
                # Keep the pre-binding refusal deterministic so the attempt is
                # recorded as an unsent page query instead of a generic timeout.
                if self.operation is None:
                    self.stop("sampling_data_before_call", block=False)
                    return await self._abort(route, menu, sequence, reason="sampling_data_before_call")
                return await super()._business(route, menu, sequence)
            if path in self.dataset_paths and (self.stage != "leaf" or path != wanted["path"]
                    or not same_route(actual.frame.url, wanted["frame"], self.origin)):
                return await self._abort(route, menu, sequence, reason="production_navigation_default_not_sent")
            return await ObserveGate._business(self, route, menu, sequence)
        if (self.prepared_jilin_frame is not None and not (self.closed or self.passive or self.refusal)
                and self.operation is None and self.target is None and not self.target_sent):
            frame, wanted = self.prepared_jilin_frame
            spot_price_init = (self.engine.province.id == "jilin"
                               and (wanted.get("_jilin_navigation") or {}).get("dataset") == "JL284"
                               and wanted["path"] == list_retry.LIST_QUERY and path == JILIN_SPOT_PRICE_INIT_LIST
                               and actual.resource_type in ("xhr", "fetch"))
            # A late default query may arrive after leaf navigation settles
            # while the exact frame is still being prepared for its formal call.
            if (actual.frame == frame and frame.page == self.page and not frame.is_detached()
                    and same_route(frame.url, wanted["frame"], self.origin)
                    and actual.method == wanted["method"] and (path == wanted["path"] or spot_price_init)):
                return await self._abort(route, menu, sequence, reason="production_preparation_default_not_sent")
        await super()._business(route, menu, sequence)

    @asynccontextmanager
    async def navigation(self, stage, request):
        self.stage, self.navigation_request = stage, request
        if stage in ("attachment_home", "attachment_home_search"):
            self.attachment_home_paths.clear()
        try:
            self.record("production_navigation_intent")
            yield
        finally:
            try:
                await self.wait_idle()
            finally:
                self.stage = self.navigation_request = None

    async def open_entry(self, page, url, *, reload=False):
        self.entry_document_seen = False
        try:
            if reload and same_route(page.url, url, self.origin):
                await page.reload(wait_until="domcontentloaded", timeout=self.timeout * 1000)
            else:
                await page.goto(url, wait_until="domcontentloaded", timeout=self.timeout * 1000)
        except Exception as error:
            code = next((code for code in NO_HTTP_FAILURES if code in str(error)), None)
            if not code or self.entry_document_seen or self.blocked:
                raise
            reason = code.removeprefix("net::ERR_").lower()
            self.log.entry_unavailable(reason)
            self.record("production_entry_unavailable", reason=reason)
            self.refusal = "production_site_unavailable"
            raise Fault(self.refusal, "local", unsent=True) from None

    def _admit_business(self):
        state, ledger = self.engine.state, self.engine.ledger
        if self.attempt is None or self.refusal or self.before_header_failure is not None:
            return False
        if self.user_stop.is_set():
            self.refusal = "production_interrupted"
        elif state.control().get("stop_all"):
            self.refusal = "stop_all_requested"
        elif (block := state.blocked()) and not block.get("keepalive_allowed"):
            self.refusal = "province_blocked"
        elif blocker := ledger.dispatch_blocker():
            self.refusal = blocker
        elif pacing_wait(ledger, self.engine.policy, lane=self.lane) > 0:
            self.refusal = "production_pacing_wait"
        return self.refusal is None

    async def _abort(self, route, menu, sequence, *, reason=None):
        await super()._abort(route, menu, sequence, reason=reason or self.refusal)

    def _payload_protection(self, response, payload, text):
        if (self.engine.province.id == "jilin"
                and urlsplit(response.request.url).path == _JILIN_COMPREHENSIVE_PREFIX + "ipHomeMenu/changeInformationTypeIdNew"):
            try:
                validate_menu_tree_response(json.loads(payload))
            except (TypeError, UnicodeError, ValueError, json.JSONDecodeError) as error:
                try:
                    value = json.loads(payload)
                except (TypeError, UnicodeError, ValueError, json.JSONDecodeError):
                    value = None
                self.record("jilin_menu_tree_response_invalid", reason=str(error).split(":", 1)[0],
                            skeleton=menu_tree_key_skeleton(value))
        media_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if media_type == "text/html":
            return "production_auth_html" if super()._payload_protection(response, payload, text) else "production_business_html"
        return super()._payload_protection(response, payload, text)

    def _business_response_recorded(self, request, response, payload):
        if (self.reason == SITE_SERVICE_UNAVAILABLE and request is not self.target and self.attempt is not None
                and not getattr(self.engine, "watch_mode", False)):
            self.engine.quarantine.store("response", "undated", payload, ".bin", scope=f"attempt_{self.attempt}",
                                         reason=SITE_SERVICE_UNAVAILABLE)
        if self.stage:
            self.record("production_navigation_response", path=urlsplit(request.url).path, http_status=response.status,
                        sha256=hashlib.sha256(payload).hexdigest())
        if (self.member_leaf_dataset in MEMBER_LISTS and urlsplit(request.url).path == MEMBER_CONFIG
                and self._member_leaf_request(request, MEMBER_CONFIG)):
            self.member_type = None
            try:
                data = json.loads(payload).get("data")
                member_type = data[0].get("memberType") if isinstance(data, list) and data and isinstance(data[0], dict) else None
            except (AttributeError, ValueError, UnicodeError):
                member_type = None
            if type(member_type) in (str, int) and str(member_type):
                self.member_type = str(member_type)
        if self.comprehensive_leaf is not None and request is self.target:
            # Native navigation must verify the rendered selection before the
            # transport can return this complete response as its result.
            self.reply = Response(response.status, response.headers.get("content-type", ""), payload)
        else:
            super()._business_response_recorded(request, response, payload)

    def _business_finished(self, request, outcome, observed):
        sequence = self.request_sequences.pop(request, None)
        if self.member_leaf_dataset in MEMBER_LISTS and self.stage == "leaf":
            success = (outcome == "finished" and observed.finish_confirmed and observed.response_complete
                       and observed.http_status == 200 and observed.business_status in platform.SUCCESS_STATUS)
            path = urlsplit(request.url).path
            if path == MEMBER_CONFIG:
                self.member_config_finished = success
            elif path == MEMBER_TABS:
                self.member_tabs_finished = success
        if sequence is not None and request is self.target:
            if (outcome == "finished" and observed.finish_confirmed and observed.response_complete
                    and observed.http_status == 200 and observed.business_status in platform.SUCCESS_STATUS):
                self.finished_target_sequence = sequence
        elif (sequence is not None and self.finished_target_sequence is not None
                and self.finished_target_sequence < sequence and self.failed_request is None
                and sequence == self.stop_trigger_sequence and outcome in ("stopped", "unknown", "failed")
                and observed.reason and observed.reason == self.reason):
            self.stopping_companion_sequence = sequence
        super()._business_finished(request, outcome, observed)
        if (self.snapshot_operation and request is self.target and observed.response_complete
                and outcome == "stopped" and self.reason == "observation_unexpected_business_status"):
            self.stop(self.reason, source="request_handler")
        if outcome == "unavailable":
            self.refusal = "production_site_unavailable"
            self.ready.set()
        if self.engine.ledger.dispatch_blocker() == "handoff_request_budget_exhausted":
            self.stop("handoff_request_budget_exhausted", block=False)

    def _defer_business_failure(self, request, response, error):
        if (self.recheck_source_attempt is not None or self.day_recollect or self.blocked
                or self.retry_guard is not None or self._extended_jilin_list_wait(request)
                and self.operation[1].get("_jilin_in_place_list_retry") is True
                or (self.comprehensive_leaf is not None and request is self.target)
                or response is not None or request in self._headers
                or not isinstance(error, ValueError) or str(error) != "no_response"
                or getattr(request, "failure", None) not in NO_HTTP_FAILURES):
            return None
        return request.failure.removeprefix("net::ERR_").lower()

    def record(self, event, **fields):
        if self.stage:
            plan = self.navigation_request["_jilin_navigation"]
            fields.setdefault("stage", self.stage)
            fields.update(navigation_stage=self.stage, dataset=plan["dataset"])
        super().record(event, **fields)
        if event == "business_response" and fields["outcome"] in ("finished", "stopped", "failed"):
            # Align the in-run monotonic clock with the conservative durable end.
            self.last_end = self.clock()


class ProductionTransport:
    def __init__(self, native, gate, navigation=None):
        self.native, self.gate = native, gate
        self.navigation = navigation
        self._completed_page_request = None

    def forget_page(self):
        self._completed_page_request = None
        if self.navigation is not None:
            self.navigation.forget_page()

    def page_verified(self):
        # Called only once the engine has decoded the reply, validated the
        # pagination and archived the page (or settled the final empty page).
        request, self._completed_page_request = self._completed_page_request, None
        if request is not None:
            self.navigation.page_verified(request)

    def ready(self, request):
        return request["transport"] == "component"

    def finish_retry(self):
        gate = self.gate
        original = gate.retry_guard
        if original is None:
            return
        gate.retry_guard = None
        gate.before_header_failure = None
        self.navigation.discard_list_retry()
        resolved = list_retry.recorded(gate.engine.ledger.db, original)
        if not resolved and not gate.engine.state.blocked():
            target = list_retry.authorized_target(gate.engine.ledger.db, original)
            gate.log.attempt = target["retry_attempt"] if target and target["retry_attempt"] is not None else original
            try:
                gate.stop(list_retry.UNKNOWN_REQUEST, source="request_handler")
            finally:
                gate.log.attempt = None

    async def prepare_retry(self, fault):
        gate = self.gate
        original = gate.retry_guard
        if original is None or fault.detail.get("jilin_retry_after") != original:
            return None
        from .production_jilin_review import list_timeout_counts, list_timeout_threshold_reached

        ledger, state = gate.engine.ledger, gate.engine.state
        target = list_retry.authorized_target(ledger.db, original)
        if target is None or list_timeout_threshold_reached(list_timeout_counts(ledger, gate.engine.instance, target,
                                                                               pending_retry=True)):
            return None
        try:
            await asyncio.wait_for(gate.user_stop.wait(), timeout=list_retry.DELAY)
            return None
        except TimeoutError:
            pass
        await gate.wait_idle()
        await _alarm(gate.page, gate.engine.province, gate)
        control = state.control()
        if (gate.closed or gate.refusal or state.blocked() or gate.user_stop.is_set()
                or not control.get("collect") or control.get("paused") or control.get("stop_all")
                or ledger.dispatch_blocker() or ledger.unsettled() or pending_requests(ledger)):
            return None
        return original

    def _jilin_preparation_unsent(self, request, fault):
        gate = self.gate
        ledger = gate.engine.ledger
        if (not request.get("_jilin_navigation") or fault.category != "local" or fault.http_status is not None
                or gate.closed or gate.error is not None or gate.refusal or gate.engine.state.blocked()
                or gate.operation is not None or gate.target is not None or gate.target_sent or gate.inflight
                or gate._active or gate._waiting_business or gate._serial.locked() or pending_requests(ledger)):
            return False
        return _jilin_page_requests_unsent(ledger, gate.attempt, request["path"])

    def _comprehensive_navigation_unsent(self, request):
        gate = self.gate
        ledger = gate.engine.ledger
        if (gate.closed or gate.error is not None or gate.target_sent or gate.inflight
                or gate.operation is not None or gate.target is not None
                or gate._active or gate._waiting_business or gate._serial.locked()
                or gate.engine.state.blocked() or pending_requests(ledger)):
            return False
        exact = ledger.db.execute(
            "SELECT 1 FROM production_requests WHERE run=? AND attempt_id=? AND sequence=? AND reason=? "
            "AND outcome='not_sent' AND charged=0 AND http_status IS NULL LIMIT 1",
            (gate.log.run, gate.attempt, gate.comprehensive_refusal_sequence, JILIN_COMPREHENSIVE_UNPROVEN),
        ).fetchone()
        return exact is not None and _jilin_page_requests_unsent(ledger, gate.attempt, request["path"])

    def _jilin_page_period_fault(self, request, fault):
        """Keep a proven local failure on the existing period review path."""
        gate = self.gate
        resumed = request.get("_jilin_resumed_page")
        if (resumed is None or gate.engine.province.id != "jilin"
                or fault.category != "local" or fault.http_status is not None
                or fault.business_status is not None or fault.code in DEFERRED
                or gate.blocked or gate.error is not None or gate.refusal or gate.failed_request is not None
                or (gate.closed and gate.reason not in JILIN_UNSENT_SCOPE_STOPS)
                or gate.user_stop.is_set() or gate.engine.state.blocked() or gate.engine.state.control().get("stop_all")
                or gate.target_sent or gate.inflight
                or (not fault.unsent and (gate.operation is not None or gate.target is not None))):
            return None
        if not _jilin_page_requests_unsent(gate.engine.ledger, gate.attempt, request["path"]):
            return None
        dataset, period, page = resumed
        detail = {"observed_period": fault.detail.get("observed_period"), "wanted_period": period,
                  "refusal_reason": fault.detail.get("refusal_reason", fault.code)}
        if fault.code != PAGE_PERIOD_REVIEW:
            gate.record(PAGE_PERIOD_REVIEW, dataset=dataset, page_number=page, **detail)
        detail[JILIN_PERIOD_REVIEW_ATTEMPT] = gate.attempt
        # Reject late requests while this operation's async cleanup yields.
        gate.attempt = None
        return Fault(PAGE_PERIOD_REVIEW, "local", unsent=True, detail=detail)

    async def send(self, request):
        gate = self.gate
        self._completed_page_request = None
        if gate.closed:
            self.forget_page()
            raise Fault(gate.reason or "province_blocked", "unknown", unsent=True)
        gate.begin_operation(request)
        gate.attempt = gate.log.attempt = request["_pmos_attempt"]
        gate.lane = request.get("_production_lane")
        gate.refusal = None
        gate.recheck_source_attempt = request.get("_pmos_sampling_recheck")

        async def invoke():
            if self.navigation is None:
                await self.native.invoke(request)
            elif request.get("_jilin_retry_after") is not None:
                await self.navigation.retry_list_page(self.native, request)
            else:
                await self.navigation.invoke(self.native, request)
            if not comprehensive_snapshot_page(request):
                await gate.ready.wait()

        operation = asyncio.create_task(invoke())
        stopped = asyncio.create_task(gate.stopped.wait())
        user_stop = asyncio.create_task(gate.user_stop.wait())

        async def cancel_operation():
            await _cancel(operation)
            await _cancel(stopped)
            await _cancel(user_stop)

        operation_cancelled = False
        checks_completed = False
        try:
            if gate.recheck_source_attempt is not None:
                gate.record("production_sampling_recheck", purpose=rechecks.PURPOSE, source_attempt_id=gate.recheck_source_attempt)
            stages = 1 if request.get("_jilin_retry_after") is not None else 6 if request.get("_jilin_navigation") else 3
            done = await gate.wait_operation(operation, stopped, user_stop, preparation_stages=stages)
            # Cancel local preparation before releasing ownership of this operation.
            if operation not in done:
                if gate.user_stop.is_set():
                    gate.stop("production_interrupted", block=False)
                await _cancel(operation)
            await asyncio.sleep(0)
            await gate.wait_idle()
            if gate.refusal != "production_site_unavailable":
                await _alarm(gate.page, gate.engine.province, gate)
            if gate.dataset_scope_stop is not None and not gate.blocked:
                # Protection reads and watcher cancellation can queue browser callbacks.
                # Drain with the gate closed, then prove the stop without yielding again.
                await cancel_operation()
                operation_cancelled = True
                await gate.wait_idle()
            checks_completed = True
            if gate.before_header_failure is not None and not gate.closed:
                attempt, sequence, failure = gate.before_header_failure
                if (not gate.refusal and self.navigation is not None and attempt == gate.attempt
                        and request.get("_jilin_in_place_list_retry") is True
                        and self.navigation.retain_list_retry(request)
                        and not gate.user_stop.is_set() and not gate.engine.state.blocked()):
                    list_retry.checkpoint(gate.engine.ledger, attempt, gate.log.run, sequence, failure)
                    gate.retry_guard = attempt
                    raise Fault(list_retry.UNKNOWN_REQUEST, "network", detail={"jilin_retry_after": attempt})
                gate.stop(list_retry.UNKNOWN_REQUEST, source="request_handler")
            if (request.get("_jilin_retry_after") is not None and not gate.blocked
                    and not gate.target_sent and gate.reply is None):
                raise Fault("jilin_list_retry_target_not_sent", "local", unsent=True)
            if gate.blocked or gate.failed_request:
                fault = gate.result_fault("production_gate_blocked")
                if (fault.code == SITE_SERVICE_UNAVAILABLE and not gate.blocked and gate.target_sent
                        and gate.stopping_companion_sequence is not None and gate.reply is not None
                        and gate.comprehensive_leaf is None):
                    return gate.reply
                if fault.code == SITE_SERVICE_UNAVAILABLE:
                    fault.detail["attempt"] = gate.attempt
                    if gate.target_sent and gate.stopping_companion_sequence is not None:
                        raise Fault("site_service_unavailable_target_unverified", "unknown")
                if (gate.stopping_companion_sequence is not None and gate.reply is not None
                        and not getattr(gate.engine, "watch_mode", False)):
                    gate.engine.preserve_stopped_target(gate, fault)
                raise fault
            if gate.refusal == JILIN_COMPREHENSIVE_UNPROVEN and not gate.closed:
                if not self._comprehensive_navigation_unsent(request):
                    raise Fault("jilin_comprehensive_navigation_evidence_conflict", "unknown")
                detail = {JILIN_PREPARATION_RECHECK_UNSENT: True} if gate.recheck_source_attempt is not None else None
                raise Fault(JILIN_COMPREHENSIVE_UNPROVEN, "local", unsent=True, detail=detail)
            if gate.closed and gate.reason in JILIN_SAME_PAGE_SCOPE_STOPS and gate.reply is None:
                if gate._dataset_scope_unsent(gate.attempt):
                    raise Fault(gate.reason, "local", unsent=True, detail={JILIN_SCOPE_HOLD_ATTEMPT: gate.attempt})
                if gate.target_sent or not _jilin_page_requests_unsent(gate.engine.ledger, gate.attempt, request["path"]):
                    # A stopped operation with an actual report transmission is
                    # not an unsent attempt, even if it has no bound reply.
                    raise Fault("jilin_scope_stop_evidence_conflict", "unknown")
            if gate.reply is not None:
                if gate.comprehensive_leaf is not None:
                    # Authorization, budgets and wire failures have already
                    # been checked by the gate. A closed budget can still have
                    # a complete final reply; proving it never sends a request.
                    if gate.refusal or gate.closed and gate.reason != "handoff_request_budget_exhausted":
                        raise gate.result_fault("jilin_comprehensive_reply_interrupted")
                    outcome = evaluate(request["_jilin_snapshot_response"], gate.reply)
                    await gate.finish_comprehensive_leaf()
                    await _alarm(gate.page, gate.engine.province, gate)
                    await gate.wait_idle()
                    if (gate.blocked or gate.failed_request or gate.refusal
                            or gate.closed and gate.reason != "handoff_request_budget_exhausted"):
                        raise gate.result_fault("jilin_comprehensive_reply_interrupted")
                    return gate.engine.finish_snapshot_reply(gate, outcome, request)
                if gate.comprehensive_sent_conflict is not None:
                    # The complete reply is useful evidence, but we could not
                    # identify which native action produced the charged call.
                    raise Fault(JILIN_COMPREHENSIVE_AMBIGUOUS, "site_data", http_status=gate.reply.status,
                                body=gate.reply.body)
                if choice := request.get("_jilin_member_one_page"):
                    return gate.engine.finish_member_one_page_reply(gate, choice)
                if (self.navigation is not None and request.get("_jilin_page_identity") is not None
                        and operation.done() and not operation.cancelled() and operation.exception() is None):
                    self._completed_page_request = request
                else:
                    self.forget_page()
                return gate.reply
            reason = gate.refusal or gate.reason
            if reason in DEFERRED:
                raise Fault(reason, "local", unsent=reason == "production_site_unavailable" or not gate.target_sent)
            if operation in done:
                if gate.snapshot_operation and gate.target_sent:
                    gate.stop("observation_unknown_request")
                    raise Fault("observation_unknown_request", "network")
                try:
                    await operation
                except Fault as fault:
                    if (fault.code in JILIN_PREPARATION_FAULTS and not fault.unsent
                            and fault.business_status is None and self._jilin_preparation_unsent(request, fault)):
                        detail = dict(fault.detail)
                        if gate.recheck_source_attempt is not None:
                            detail[JILIN_PREPARATION_RECHECK_UNSENT] = True
                        raise Fault(fault.code, "local", unsent=True, detail=detail) from fault
                    if (fault.code in JILIN_COMPREHENSIVE_UNREADY and fault.unsent
                            and (request.get("_jilin_navigation") or {}).get("entry") == COMPREHENSIVE
                            and gate.recheck_source_attempt is not None and self._jilin_preparation_unsent(request, fault)):
                        raise Fault(fault.code, "local", unsent=True,
                                    detail={**fault.detail, JILIN_PREPARATION_RECHECK_UNSENT: True}) from fault
                    raise
            if gate.target_sent:
                gate.stop("observation_unknown_request")
                raise Fault("observation_unknown_request", "network")
            detail = ({"refusal_reason": "production_page_preparation_timeout"}
                      if request.get("_jilin_resumed_page") is not None and not done and not reason else None)
            raise Fault(gate.reason or "production_target_not_sent", "local", unsent=True, detail=detail)
        except (Exception, asyncio.CancelledError) as error:
            if not (isinstance(error, Fault) and gate.retry_guard is not None
                    and error.detail.get("jilin_retry_after") == gate.retry_guard):
                self.forget_page()
            if (self.navigation is not None and checks_completed and not gate.target_sent and not gate.closed
                    and (request.get("_jilin_navigation") or {}).get("dataset") in DISPATCH_DIAGNOSTICS
                    and (isinstance(error, Fault) and error.code == "production_target_not_sent"
                         or not isinstance(error, (Fault, asyncio.CancelledError)) and not driver_gone(error))):
                with suppress(Exception):
                    rows = gate.engine.ledger.db.execute(
                        "SELECT path FROM production_requests WHERE attempt_id=? ORDER BY run,sequence DESC LIMIT 6",
                        (gate.attempt,),
                    ).fetchall()
                    paths = [row["path"] for row in reversed(rows)
                             if re.fullmatch(r"/px-[A-Za-z/-]{1,160}", row["path"])]
                    gate.attempt = None
                    await self.navigation.diagnose_dispatch(request, paths)
            if isinstance(error, Fault):
                if checks_completed and (period_fault := self._jilin_page_period_fault(request, error)):
                    raise period_fault from error
                if (gate.recheck_source_attempt is not None and error.code not in DEFERRED
                        and not error.detail.get(JILIN_PREPARATION_RECHECK_UNSENT)):
                    gate.stop(error.code, block=False)
                dataset = (request.get("_jilin_navigation") or {}).get("dataset")
                if (checks_completed and (error.code == MENU_LEAF_NOT_LOADED
                        or (dataset, error.code) == ("JL304", JILIN_MONTH_PICKER_MISSING)) and error.unsent
                        and gate.recheck_source_attempt is None
                        and (not gate.day_recollect or dataset in day_recollects.MENU_RETRY_DATASETS)
                        and self._jilin_preparation_unsent(request, error)):
                    error.detail[JILIN_MENU_HOLD_ATTEMPT] = gate.attempt
                raise
            if driver_gone(error) and gate.target_sent:
                gate.stop("observation_unknown_request")
                raise DriverLost("production_driver_lost") from None
            if gate.target_sent:
                gate.stop("observation_unknown_request")
                raise Fault("observation_unknown_request", "network") from None
            if gate.recheck_source_attempt is not None:
                gate.stop("production_target_not_sent", block=False)
            fault = Fault("production_target_not_sent", "local", unsent=True)
            if checks_completed and operation.done() and not isinstance(error, asyncio.CancelledError) and not driver_gone(error):
                fault = self._jilin_page_period_fault(request, fault) or fault
            raise fault from None
        finally:
            if not operation_cancelled:
                await cancel_operation()
            gate.attempt = gate.log.attempt = None
            gate.operation = gate.target = gate.reply = None
            gate.prepared_jilin_frame = None
            gate.recheck_source_attempt = None
            gate.day_recollect = False
            gate.comprehensive_refusal_sequence = None
            gate.comprehensive_query = gate.comprehensive_native_phase = gate.comprehensive_first_match = None
            gate.comprehensive_leaf = None
            gate.snapshot_operation = False
            gate.before_header_failure = None
            if (gate.reason == SITE_SERVICE_UNAVAILABLE and not gate.blocked and not gate.error
                    and not gate.user_stop.is_set() and not gate.inflight and not gate._active
                    and not gate._waiting_business and not gate._serial.locked()):
                gate.failed_request = None
                gate.closed = False
                gate.reason = None
                gate.stopped.clear()


def _decode(module, spec, period, page, raw):
    contract = {**spec.source["decoder_contract"], "expected_period": period}
    contract.pop("source_sha256", None)
    if page is not None:
        contract.update(request_page=page, request_page_size=spec.request["pagination"].get("page_size", 20))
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


def _production_query_request(province_id, spec, request, response_spec, *, kind, lane, plan, page_identity=None):
    """Assemble native gate and page bindings without reserving an attempt."""
    query = kind in ("collect", "watch")
    request = {**request, "_production_lane": lane, "_jilin_navigation": plan,
               "_pmos_main_timeout": reviewed_component_timeout(spec.request) if query else None,
               "_pmos_main_json": response_spec.get("kind", "json") == "json"}
    if (province_id == "jilin" and query and spec.request.get("transport") == "component"
            and request.get("method") == "POST" and request.get("path") == spec.request.get("path")
            == list_retry.LIST_QUERY and request["_pmos_main_json"]):
        request["_jilin_collect_list"] = True
    if page_identity is not None:
        document = page_identity.document()
        document.pop("page")
        request["_jilin_page_identity"] = canonical(document)
    return request


def _jilin_default_reset_request(request):
    return {**request, "_jilin_cold_menu_retry": True, "_jilin_filter_default_reset": True}


def jilin_watch_default_response(spec, period, raw):
    from .adapters import jilin

    return _decode(jilin, spec, period, 1, raw)


def jilin_watch_page_request(engine, spec, period):
    """Prepare only an independently queryable default page; never reserve its identity."""
    unsupported = "jilin_watch_dataset_unsupported"
    try:
        pagination = spec.request.get("pagination")
        if (engine.province.id != "jilin" or spec.period["kind"] != "day" or spec.documents is not None or spec.scopes
                or spec.id in MEMBER_LISTS or spec.request.get("transport") != "component"
                or spec.request.get("call") != "__pmosJilinQuery" or spec.request.get("method") != "POST"
                or spec.response.get("kind", "json") != "json" or not pagination or paging.first_page(pagination) != 1
                or spec.request.get("preflight") or spec.request.get("set") or spec.request.get("bootstrap")):
            raise ValueError(unsupported)
        sized = engine._sized(spec, engine._period_page_size(spec, period))
        plan = navigation_plan(sized)
        if (plan is None or len(sized.request.get("prepare", ())) != 1
                or plan["binding"].get("component") or plan["binding"].get("periodKind") != "day"):
            raise ValueError(unsupported)
        pagination = sized.request["pagination"]
        request = paging.apply(sized.build(period, {}), pagination, 1)
        if request.get("args") != [period, 1, pagination.get("page_size", 20)]:
            raise ValueError(unsupported)
        handoff = engine.ledger.handoff()
        alias = handoff["account_alias"] if handoff else engine.account_alias
        identity = task_identity("jilin", alias, sized, period, page=1)
        request = _production_query_request("jilin", sized, request, sized.response, kind="watch",
                                            lane=spec.source.get("lane"), plan=plan, page_identity=identity)
    except (Fault, OSError, ValueError, KeyError, TypeError):
        raise Fault(unsupported, "local", unsent=True) from None
    try:
        reset_plan = filter_trials.needs_default_reset(engine, spec.id)
    except (AttributeError, OSError, ValueError):
        raise Fault(JILIN_WATCH_DEFAULT_RESET_UNVERIFIED, "local", unsent=True) from None
    if reset_plan is not None:
        try:
            fields = sized.source["native_filter_request_binding"]
            if (not request.get("match_request_body") or not isinstance(fields, dict) or not fields
                    or not all(isinstance(path, str) and path for path in fields.values())
                    or not sized.source["decoder_contract"].get("response_period_fields")):
                raise ValueError(JILIN_WATCH_DEFAULT_RESET_UNVERIFIED)
            request = _jilin_default_reset_request(filter_coverage.default_filter_request(sized, request))
        except (AttributeError, ValueError, KeyError, TypeError):
            raise Fault(JILIN_WATCH_DEFAULT_RESET_UNVERIFIED, "local", unsent=True) from None
    return request, sized, reset_plan


class ProductionEngine(Engine):
    def __init__(self, province, account_alias, decoder, **kwargs):
        super().__init__(province, None, account_alias=account_alias, decode_response=self._decode_response, **kwargs)
        self.decoder = decoder
        self._decode_context = None
        self._seed_plan = None
        self._recheck_scope = None
        self._recheck_schema_ready = False
        release = province.directory.parent.parent
        self._packaged_specs = (release / "RELEASE.json").is_file() and (release / "SHA256SUMS").is_file()
        self._spec_catalog = self._spec_options = None
        self._filter_admission = {}
        self._filter_seeded = None

    def _production_specs(self):
        if not self._packaged_specs:
            return self.province.datasets()
        # An installed release is switched by restarting the process in a
        # different directory. Instance-discovered scope options can still change.
        options = self.province.extra_scopes
        if self._spec_catalog is None or self._spec_options != options:
            self._spec_catalog = self.province.datasets()
            self._spec_options = deepcopy(options)
        return self._spec_catalog

    def collection_specs(self):
        handoff = self.ledger.handoff()
        if handoff is None:
            return super().collection_specs()
        specs = self._production_specs()
        return [specs[name] for name in handoff["scope"]
                if name in specs and specs[name].status in ("sampled", "verified", "enabled")]

    def acquire(self):
        super().acquire()
        if not self._recheck_schema_ready:
            self.ledger.db.executescript(rechecks.SCHEMA)
            if self.province.id == "jilin":
                self.ledger.db.executescript(empty_rechecks.SCHEMA)
            self._recheck_schema_ready = True

    def seed(self):
        handoff = ensure_receipt(self.ledger, self.province)
        if not self._recheck_schema_ready:
            self.acquire()
        plan = tuple(handoff["scope"]), self._seed_scope(handoff)
        if self._seed_plan != plan:
            self._seeded_on = None
        if self._recheck_scope != plan[0]:
            rechecks.reopen_old_coverage(self.ledger, self._production_specs(), handoff["scope"])
            self._recheck_scope = plan[0]
        super().seed()
        if self.province.id == "jilin" and self._filter_seeded != (plan, self._seeded_on):
            for spec in self.collection_specs():
                if (spec.id in plan[1] and spec.scopes and spec.source.get("native_filter_keep_default") is True
                        and self._jilin_filter_admission(spec) == "option_scopes"):
                    self.ledger.seed(spec.id, self._seed_periods(spec, self._seeded_on), "")
            self._filter_seeded = (plan, self._seeded_on)
        self._seed_plan = plan

    def _seed_scope(self, handoff):
        if self.ledger.request_budget() is None:
            return set(handoff["scope"])
        return super()._seed_scope(handoff)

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

    def spacing_wait(self, kind, lane=None):
        return pacing_wait(self.ledger, self.policy, lane=lane)

    def _decode_response(self, raw):
        return _decode(self.decoder, *self._decode_context, raw)

    def _jilin_filter_admission(self, spec):
        admission_key = (spec.id, filter_coverage._binding(spec), spec.source.get("filter_coverage_sha256"))
        if admission_key not in self._filter_admission:
            status = filter_coverage.coverage_status(self.province, {spec.id: spec})[spec.id]
            if status == "option_scopes":
                self._filter_admission[admission_key] = status
        return self._filter_admission.get(admission_key, "pending")

    def _snapshot_request_fact(self, spec, period, page, attempt, run, sequence, *, reply, attachment_source=None):
        """The exact response, reserved by its unchanged per-page identity."""
        identity = self.task_identity(spec, period, page=page)
        scope = collection_page_scope("", page)
        if attachment_source is not None:
            plan = self.state.read(attachment_preflight.STATE, {}).get(spec.id, {})
            if (spec.id != attachment_preflight.DATASET or page != 1
                    or spec.request["pagination"]["page_size"] != attachment_preflight.PAGE_SIZE
                    or plan.get("status") != "pending" or plan.get("period") != period
                    or plan.get("approval") != filter_coverage.APPROVAL
                    or plan.get("source_sha256") != attachment_source):
                raise Fault("jilin_attachment_preflight_fact_unproven", "unknown")
            identity = attachment_preflight.identity_for(self.account_alias, period, attachment_source,
                                                         plan.get("after_attempt"))
            scope = attachment_preflight.scope_for(plan)
        row = self.ledger.db.execute(
            "SELECT a.outcome,a.reason,a.http_status,a.scope,i.identity_key,i.identity_json FROM attempts a "
            "JOIN attempt_identities i ON i.attempt_id=a.id JOIN production_requests r ON r.attempt_id=a.id "
            "WHERE a.id=? AND a.dataset=? AND a.period=? AND a.scope=? AND a.kind='collect' "
            "AND r.run=? AND r.sequence=? AND r.method='POST' AND r.path=? AND r.charged=1 "
            "AND r.outcome='finished' AND r.http_status=200 AND r.reason IS NULL "
            "AND r.ended_at>=r.started_at AND r.started_at>=a.started_at "
            "AND (a.finished_at IS NULL OR r.ended_at<=a.finished_at) "
            "AND NOT EXISTS (SELECT 1 FROM released_attempts WHERE attempt_id=a.id)",
            (attempt, spec.id, period, scope, run, sequence, spec.request["path"]),
        ).fetchone()
        if (row is None or row["identity_key"] != identity.key or row["identity_json"] != canonical(identity.document()).decode()
                or (reply and row["outcome"] != "pending")):
            raise Fault("jilin_snapshot_request_fact_unproven", "unknown")
        return row

    def finish_snapshot_reply(self, gate, outcome, request):
        spec, period, page = self._decode_context
        leaf = gate.comprehensive_leaf
        response = gate.reply
        row = self._snapshot_request_fact(spec, period, page, gate.attempt, gate.log.run, leaf.candidate, reply=True,
                                          attachment_source=request.get(attachment_preflight.MARKER))
        wire = self.ledger.db.execute(
            "SELECT COUNT(*) FROM production_requests WHERE attempt_id=? AND path=? AND charged=1",
            (gate.attempt, request["path"]),
        ).fetchone()[0]
        if wire != 1 or pending_requests(self.ledger):
            raise Fault("jilin_snapshot_request_fact_unproven", "unknown")
        digest = hashlib.sha256(response.body).hexdigest()
        receipt = {"attempt_id": gate.attempt, "identity_key": row["identity_key"], "request_run": gate.log.run,
                   "request_sequence": leaf.candidate, "page_number": page}
        render = leaf.render
        if render.get("ok") is not True:
            reason = render.get("reason") or "render_unproven"
            self.quarantine.store(spec.id, period, response.body, ".bin", scope=f"attempt_{gate.attempt}",
                                  acquisition="jilin_snapshot_render_mismatch", reason=JILIN_LEAF_RENDER_MISMATCH,
                                  attempt_scope=row["scope"], http_status=response.status,
                                  business_status=outcome.business_status, render_reason=reason, **receipt)
            # The full body and binding are already durable. Engine finalizes
            # the attempt before collect settles just this task and hold.
            raise Fault(JILIN_LEAF_RENDER_MISMATCH, "site_data", http_status=response.status,
                        business_status=outcome.business_status,
                        detail={**receipt, "sha256": digest, "render_reason": reason})
        size, total, records = (render.get(key) for key in ("page_size", "reported_total", "records"))
        if (render.get("page_number") != page or type(size) is not int or not 1 <= size <= 1000
                or type(total) is not int or total < 0 or type(records) is not int or records < 0):
            raise Fault("jilin_snapshot_render_receipt_invalid", "unknown")
        proof = {**receipt, "page_size": size, "reported_total": total, "records": records, "sha256": digest}
        self._decode_context = (self._sized(spec, size), period, page)
        return replace(response, operation={JILIN_SNAPSHOT_PROOF: proof})

    def finish_member_one_page_reply(self, gate, choice):
        spec, period, page = self._decode_context
        response = gate.reply
        sized = self._sized(spec, choice["size"])
        evaluate(_snapshot_response_spec(spec), response)
        try:
            parsed = _decode(self.decoder, sized, period, page, response.body)
        except Fault as fault:
            if fault.category != "site_data":
                raise
            raise Fault(fault.code, "site_data", http_status=response.status, body=response.body) from fault
        data = parsed.pagination
        if (page != 1 or not data["all_pages_verified"] or len(parsed.rows) != data["reported_total"]):
            raise Fault("jilin_member_reply_not_one_page", "site_data", http_status=response.status, body=response.body)
        sequence = gate.finished_target_sequence
        row = self._snapshot_request_fact(spec, period, page, gate.attempt, gate.log.run, sequence, reply=True)
        proof = {"attempt_id": gate.attempt, "identity_key": row["identity_key"], "request_run": gate.log.run,
                 "request_sequence": sequence, "page_number": page, "member_one_page": True,
                 "page_size": choice["size"], "reported_total": data["reported_total"],
                 "records": len(parsed.rows), "sha256": hashlib.sha256(response.body).hexdigest()}
        unique = len({canonical(row) for row in parsed.rows})
        self.state.event("jilin_member_one_page_verified", dataset=spec.id, period=period,
                         unique_records=unique, **proof)
        self._decode_context = (sized, period, page)
        return replace(response, operation={JILIN_SNAPSHOT_PROOF: proof})

    def preserve_stopped_target(self, gate, fault):
        """Retain the finished bound reply for offline review without settling the task."""
        if self._decode_context is None:
            return
        spec, period, page = self._decode_context
        response = gate.reply
        try:
            entry = self.ledger.db.execute(
                "SELECT a.scope,i.identity_key FROM attempts a JOIN attempt_identities i ON i.attempt_id=a.id "
                "JOIN production_requests r ON r.attempt_id=a.id AND r.run=? AND r.sequence=? "
                "JOIN production_requests c ON c.attempt_id=a.id AND c.run=r.run AND c.sequence=? "
                "WHERE a.id=? AND a.dataset=? AND a.period=? AND a.kind='collect' AND a.outcome='pending' "
                "AND r.path=? AND r.method=? AND r.outcome='finished' AND r.charged=1 AND r.http_status=200 "
                "AND c.sequence>r.sequence AND c.started_at>=r.ended_at AND c.charged=1 "
                "AND c.outcome IN ('stopped','unknown') AND c.reason=?",
                (gate.log.run, gate.finished_target_sequence, gate.stopping_companion_sequence, gate.attempt,
                 spec.id, period, gate.operation[1]["path"], gate.operation[1]["method"], fault.code),
            ).fetchone()
            if entry is None:
                return
            metadata = {"reason": fault.code, "attempt_id": gate.attempt, "identity_key": entry["identity_key"],
                        "attempt_scope": entry["scope"], "request_run": gate.log.run,
                        "request_sequence": gate.finished_target_sequence,
                        "companion_sequence": gate.stopping_companion_sequence, "http_status": response.status}
            try:
                outcome = evaluate(spec.response, response)
                metadata["business_status"] = outcome.business_status
                parsed = self._decode_response(response.body)
                if page is not None:
                    cursor = {"page": page}
                    count, _ = collection_page_result(Result(outcome, response), spec.request["pagination"], cursor)
                    if len(parsed.rows) != count:
                        metadata["validation_issue"] = "production_page_row_count_mismatch"
            except Fault as diagnostic:
                metadata["validation_issue"] = diagnostic.code
            except (ValueError, TypeError, KeyError):
                metadata["validation_issue"] = "production_page_validation_failed"
            acquisition = "stopped_operation_target_unvalidated" if "validation_issue" in metadata else "stopped_operation_target"
            self.quarantine.store(spec.id, period, response.body, ".bin", scope=f"attempt_{gate.attempt}",
                                  acquisition=acquisition, **metadata)
        except (OSError, ValueError, sqlite3.Error):
            try:
                self.state.event("stopped_target_preservation_failed", attempt=gate.attempt, dataset=spec.id)
            except OSError:
                pass

    async def request(self, kind, request, response_spec, *, dataset=None, period=None, scope="", identity=None, lane=None,
                      sampling_recheck=None, day_recollect=None, jilin_empty_recheck=None):
        if kind not in ("collect", "keepalive") or request.get("transport") != "component":
            raise Fault("production_operation_outside_scope", "local", unsent=True)
        spec = validate_scope(self.province, [dataset], specs=self._production_specs())[dataset]
        if dataset not in ensure_receipt(self.ledger, self.province)["scope"]:
            raise Fault("dataset_outside_handoff_scope", "local", unsent=True)
        pagination = spec.request.get("pagination")
        page = identity.page if identity else None
        if jilin_empty_recheck is not None:
            if (self.province.id != "jilin" or not empty_rechecks.eligible(spec) or kind != "collect"
                    or type(page) is not int or not isinstance(self.transport, ProductionTransport)
                    or self.transport.navigation is None):
                raise Fault(empty_rechecks.REFUSED, "local", unsent=True)
            saved_size = identity.dimensions.get("_page_size")
            sized = self._sized(spec, saved_size)
            dimensions = {key: value for key, value in identity.dimensions.items() if key != "_page_size"}
            if request != paging.apply(sized.build(period, dimensions), sized.request["pagination"], page):
                raise Fault(empty_rechecks.REFUSED, "local", unsent=True)
        if kind == "keepalive" and pagination:
            page = paging.first_page(pagination)
            request = paging.apply(request, pagination, page)
        elif page is not None:
            spec = self._sized(spec, identity.dimensions.get("_page_size"))
        if attachment_preflight.MARKER in request:
            source = request[attachment_preflight.MARKER]
            plan = self.state.read(attachment_preflight.STATE, {}).get(dataset, {})
            if (self.province.id != "jilin" or kind != "collect" or dataset != attachment_preflight.DATASET
                    or scope != attachment_preflight.scope_for(plan) or not _has_snapshot_leaf(spec)
                    or plan.get("status") != "pending" or (plan.get("period"), plan.get("source_sha256")) != (period, source)
                    or plan.get("approval") != filter_coverage.APPROVAL
                    or identity != attachment_preflight.identity_for(self.account_alias, period, source,
                                                                        plan.get("after_attempt"))):
                raise Fault("jilin_attachment_preflight_unreserved", "local", unsent=True)
        if sampling_recheck is not None or day_recollect is not None:
            purpose = day_recollects.PURPOSE if day_recollect is not None else "sampling_empty_period"
            member_recollection = day_recollects.MEMBER_RECOLLECTIONS.get(day_recollect) == dataset and day_recollects.member_snapshot(spec)
            publication_resize = (day_recollect == day_recollects.PUBLICATION_RESIZE_ATTEMPT
                                  and dataset == day_recollects.PUBLICATION_RESIZE_DATASET and page == 1
                                  and _has_snapshot_leaf(spec) and spec.request["pagination"]["page_size"]
                                  == self._period_page_size(spec, period))
            security_resize = (day_recollect == day_recollects.SECURITY_RESIZE_SOURCE
                               and (dataset, period, "") == day_recollects.SECURITY_RESIZE_TASK)
            if not (member_recollection or publication_resize or security_resize or rechecks.has_period_matcher(spec)):
                raise Fault(rechecks.MATCHER_REQUIRED, "local", unsent=True)
            if kind != "collect" or page is None or not pagination or not isinstance(self.transport, ProductionTransport):
                raise Fault(purpose + "_requires_production_gate", "local", unsent=True)
            dimensions = {key: value for key, value in identity.dimensions.items() if key != "_page_size"}
            expected = paging.apply(spec.build(period, dimensions), spec.request["pagination"], page)
            if request != expected:
                raise Fault(purpose + "_request_mismatch", "local", unsent=True)
            if day_recollect is not None:
                request = {**request, "_jilin_day_recollect": True}
                if publication_resize:
                    request["_jilin_snapshot_resize"] = spec.request["pagination"]["page_size"]
                    if day_recollects._attempt_floor(self.ledger, day_recollect) == day_recollects.PUBLICATION_COMPLETED_REVIEW:
                        request["_jilin_cold_menu_retry"] = True
                if page > 1:
                    request["_jilin_resumed_page"] = (dataset, period, page)
        plan = navigation_plan(spec)
        if spec.scopes and self.province.id == "jilin" and plan is not None:
            try:
                if (identity is None or not isinstance(self.transport, ProductionTransport)
                        or self.transport.navigation is None or page is None or not pagination):
                    raise ValueError()
                dimensions = {key: value for key, value in identity.dimensions.items() if key != "_page_size"}
                original = self._production_specs()[dataset]
                admitted = self._jilin_filter_admission(original)
                if not dimensions and admitted == "option_scopes" and original.source.get("native_filter_keep_default") is True:
                    request = {**filter_coverage.default_filter_request(original, request),
                               "_jilin_cold_menu_retry": page == paging.first_page(pagination),
                               "_jilin_filter_default_reset": True}
                else:
                    request = filter_coverage.scope_request(original, self.instance, dimensions, request, admitted=admitted)
            except (ValueError, OSError, KeyError, TypeError):
                raise Fault("jilin_filter_scope_unverified", "local", unsent=True) from None
        self._decode_context = (spec, period, page)
        try:
            bound_page = (kind == "collect" and page is not None and sampling_recheck is None
                          and isinstance(self.transport, ProductionTransport) and self.transport.navigation is not None)
            request = _production_query_request(self.province.id, spec, request, response_spec, kind=kind,
                                                lane=lane, plan=plan, page_identity=identity if bound_page else None)
            if self.province.id == "jilin" and dataset == "JL295" and kind == "collect" and page is not None:
                request["_jilin_native_report_month"] = period
            default_reset = None
            if bound_page:
                if (self.province.id == "jilin" and not request.get("_jilin_filter_proof") and page == paging.first_page(pagination)
                        and plan is not None and not _has_snapshot_leaf(spec)
                        and not any(key != "_page_size" for key in identity.dimensions)
                        and day_recollect is None and jilin_empty_recheck is None):
                    survey_plan = self.state.read("jilin_filter_survey_plan", {})
                    if (isinstance(survey_plan, dict) and survey_plan.get("approval") == filter_coverage.APPROVAL
                            and isinstance(survey_plan.get("periods"), dict)
                            and survey_plan["periods"].get(dataset) == period):
                        request["_jilin_filter_survey"] = True
                    default_reset = filter_trials.needs_default_reset(self, dataset)
                    if default_reset is not None:
                        request = _jilin_default_reset_request(request)
                if (dataset in JILIN_COLD_MENU_DATASETS and page == paging.first_page(pagination)
                        and self._jilin_cold_menu_retry(dataset)):
                    request["_jilin_cold_menu_retry"] = True
                if jilin_empty_recheck is not None and page > 1:
                    request["_jilin_resumed_page"] = (dataset, period, page)
                if self.province.id == "jilin" and _has_snapshot_leaf(spec) and not request.get("_jilin_filter_inventory"):
                    size = spec.request["pagination"]["page_size"]
                    request["args"] = [*request["args"][:2], size]
                    request["_jilin_snapshot_paging"] = spec.request["pagination"]
                    request["_jilin_snapshot_contract"] = spec.source["decoder_contract"]
                    response_spec = _snapshot_response_spec(spec)
                    request["_jilin_snapshot_response"] = response_spec
                if (self.province.id == "jilin" and dataset in MEMBER_LISTS and page == 1
                        and not request.get("_jilin_filter_inventory")
                        and (day_recollect is None or (member_plan := day_recollects.member_one_page_plan(
                            self.ledger, day_recollect)) is not None)):
                    response_spec = _snapshot_response_spec(spec)
                    if not (request.get("_jilin_filter_proof") and filter_coverage.member_filter_page_size(spec)):
                        request["_jilin_member_first"] = True
                        if day_recollect is not None:
                            request["_jilin_member_total_hint"] = member_plan["reported_total"]
            transport = self.transport
            retryable = (request.get("_jilin_collect_list") is True and isinstance(transport, ProductionTransport)
                         and transport.navigation is not None and identity is not None and identity.page is not None
                         and sampling_recheck is None and jilin_empty_recheck is None
                         and not self.policy.extra.get("preserve_failed_requests")
                         and spec.period["kind"] == "day" and not spec.scopes and spec.documents is None
                         and not any(request.get(flag) for flag in ("_jilin_filter_default_reset", "_jilin_filter_proof",
                             "_jilin_filter_survey", "_jilin_filter_inventory", "_jilin_snapshot_paging"))
                         and bool(request.get("match_request_body")) and JilinNavigation._query_page(request) is not None)
            if retryable:
                request = {**request, "_jilin_in_place_list_retry": True}
            options = dict(dataset=dataset, period=period, scope=scope, identity=identity, lane=lane,
                           sampling_recheck=sampling_recheck, day_recollect=day_recollect)
            if jilin_empty_recheck is not None:
                options["jilin_empty_recheck"] = jilin_empty_recheck
            try:
                result = await super().request(kind, request, response_spec, **options)
            except Fault as fault:
                if fault.code == SITE_SERVICE_UNAVAILABLE and kind == "collect" and sampling_recheck is None:
                    service_unavailable.release_answered(self.ledger, fault, identity, dataset, period, scope,
                                                        request["path"])
                if not retryable or not fault.detail.get("jilin_retry_after"):
                    raise
                try:
                    original = await transport.prepare_retry(fault)
                    if original is None:
                        raise
                    result = await super().request(kind, {**request, "_jilin_retry_after": original}, response_spec,
                                                   jilin_retry_after=original, **options)
                finally:
                    transport.finish_retry()
            if default_reset is not None:
                filter_trials.reset_default(self, dataset, default_reset)
            return result
        finally:
            self._decode_context = None

    def _skip_page(self, spec, period, scope, page):
        # Reuse each verified consumed page in sequence, including sparse ones.
        return False

    def _reviewed_scope_retry(self, kind, dataset, period, scope, identity):
        if (self.province.id != "jilin" or kind != "collect" or identity is None or identity.page is None
                or identity.operation != "query" or identity.file_key is not None
                or identity.period != {"kind": "day", "label": period}
                or "_jilin_filter_retry_after" not in identity.dimensions):
            return False
        selection = dict(identity.dimensions)
        retry_after = selection.pop("_jilin_filter_retry_after")
        if type(retry_after) is not int or retry_after <= 0:
            return False
        proof_id = selection.pop("_jilin_filter_proof", None)
        size = selection.pop("_page_size", None)
        plan = self.state.read(filter_trials.TRIALS, {}).get(dataset, {})
        if (plan.get("status"), plan.get("approval"), plan.get("period"), plan.get("proof_id")) != (
                "pending", filter_coverage.APPROVAL, period, proof_id) or proof_id is None:
            return False
        spec = self._production_specs()[dataset]
        directory = filter_coverage.evidence_directory(self.instance)
        pending = filter_trials._next_query(spec, plan, directory)
        if (pending is None or pending[:2] != (selection, identity.page)
                or size != spec.request["pagination"]["page_size"]
                or scope != collection_page_scope(filter_coverage.proof_scope(proof_id, selection), identity.page)):
            return False
        reviewed = filter_coverage.proof_retry_attempts(self.ledger, dataset, period, scope, proof_id)
        attempts = tuple(row["id"] for row in self.ledger.db.execute(
            "SELECT id FROM attempts WHERE (dataset,period,scope)=(?,?,?) "
            f"AND id NOT IN ({service_unavailable.RELEASED}) AND NOT (outcome='not_sent' AND reason IS ?) ORDER BY id",
            (dataset, period, scope, service_unavailable.PAGE_VIEW_APPROVAL, SITE_SERVICE_UNAVAILABLE)))
        return bool(reviewed and reviewed[-1] == retry_after and reviewed == attempts)

    def _spool_response(self, dataset, period, scope, attempt, response, outcome, day_recollect):
        if proof := (response.operation or {}).get(JILIN_SNAPSHOT_PROOF):
            self.responses.store(dataset, period, response.body, outcome.extension, scope=f"attempt_{attempt}",
                                 outcome=outcome.result, **{JILIN_SNAPSHOT_PROOF: proof})
            return
        if day_recollect is not None and day_recollects.reference_same_response(
                self, dataset, period, scope, attempt, response, day_recollect):
            return
        return super()._spool_response(dataset, period, scope, attempt, response, outcome, day_recollect)

    def _next_sendable(self, enabled):
        if self.province.id == "jilin" and not filter_trials.cutover_waiting(self.instance):
            return service_unavailable.next_task(self, enabled, self._next_production_task)
        return self._next_production_task(enabled)

    def _next_production_task(self, enabled):
        if self.province.id == "jilin":
            cursor = self._cursor_task(enabled)
            if cursor is not None:
                return cursor, set()
            if filter_trials.cutover_waiting(self.instance):
                return filter_trials.pending_task(self, enabled, started_only=True), set()
            small = [spec.id for spec in enabled if spec.id not in day_recollects.LARGE_DATASETS]
            task = day_recollects.pending_task(self.ledger, small)
            if task is not None:
                return task, set()
            attachment = attachment_preflight.pending_task(self, enabled)
            if attachment and attachment["scope"] == attachment_preflight.HOME_CLICK_SCOPE:
                active = filter_trials.pending_task(self, enabled, started_only=True)
                return active or attachment, set()
            if trial := filter_trials.pending_task(self, enabled, started_only=True):
                return trial, set()
            if self._recheck_schema_ready and (task := empty_rechecks.pending_task(self, enabled)) is not None:
                return task, set()
            if trial := filter_trials.pending_task(self, enabled):
                return trial, set()
            if attachment:
                return attachment, set()
            if survey := filter_coverage.pending_survey_task(self, enabled):
                return survey, set()
            task, missing = super()._next_sendable(enabled)
            if task is None:
                large = [spec.id for spec in enabled if spec.id in day_recollects.LARGE_DATASETS]
                return day_recollects.pending_task(self.ledger, large), missing
            if task["dataset"] in day_recollects.LARGE_DATASETS:
                recollection = day_recollects.pending_task(self.ledger, [task["dataset"]])
                if recollection is not None:
                    return recollection, missing
            return task, missing
        return super()._next_sendable(enabled)

    def _cursor_task(self, enabled):
        cursor = self.state.read("page_cursor")
        if self.province.id == "jilin" and cursor and empty_rechecks.CURSOR in cursor:
            dataset, period, scope = (cursor[key] for key in ("dataset", "period", "scope"))
            task = self.ledger.task(dataset, period, scope)
            plan = empty_rechecks.active(self.ledger, dataset, period, scope)
            if (plan is not None and plan["id"] == cursor[empty_rechecks.CURSOR] and task is not None
                    and (task["status"], task["reason"]) == ("empty", empty_rechecks.EMPTY_REASON)):
                return task if dataset in {spec.id for spec in enabled} else None
            self.state.remove("page_cursor")
            return None
        return super()._cursor_task(enabled)

    def _start_page_task(self, spec, period, scope, cursor):
        if self.province.id == "jilin":
            plan = day_recollects.plan_for(self.ledger, spec.id, period, scope)
            if plan is not None:
                from .production_jilin_reopen import restore_service_prefix

                cursor["jilin_day_recollect"] = plan["source_attempt_id"]
                try:
                    restore_service_prefix(self.ledger, plan, cursor)
                except ValueError as error:
                    raise Fault(str(error), "unknown") from None
                if cursor["pages"]:
                    self.state.write("page_cursor", cursor)
            elif self._recheck_schema_ready and (task := self.ledger.task(spec.id, period, scope)) is not None and task["status"] == "empty":
                if not empty_rechecks.eligible(spec):
                    raise Fault(empty_rechecks.REFUSED, "local", unsent=True)
                identity = self.task_identity(spec, period, scope, page=cursor["page"])
                try:
                    cursor[empty_rechecks.CURSOR] = empty_rechecks.start(self.ledger, task, identity)
                except ValueError as error:
                    raise Fault(str(error), "local", unsent=True) from None
                self.state.write("page_cursor", cursor)

    def _store_page(self, spec, period, scope, values, result, cursor, count):
        if day_recollects.member_snapshot(spec):
            parsed = result.parsed.pagination
            self.state.event("jilin_member_page_count", dataset=spec.id, period=period, page=cursor["page"], records=count,
                             total=cursor["reported_total"], reported_pages=parsed["reported_pages"],
                             expected_pages=parsed["expected_pages"])
        if "jilin_day_recollect" in cursor:
            return day_recollects.compare_page(self, spec, period, scope, values, result, cursor, count)
        if count and (proof := (result.response.operation or {}).get(JILIN_SNAPSHOT_PROOF)):
            return store_collection_result(self.archive, spec, period, scope, values, result,
                                           page=cursor["page"], count=count, **{JILIN_SNAPSHOT_PROOF: proof})
        return super()._store_page(spec, period, scope, values, result, cursor, count)

    def _settle_page_task(self, spec, period, scope, result, cursor):
        duplicates = self._jilin_page_duplicates(spec, period, scope, cursor) if self.province.id == "jilin" else None
        if cursor.get("jilin_day_recollect") == day_recollects.SECURITY_RESIZE_SOURCE:
            return day_recollects.settle_security_resize(self, spec, period, scope, result, cursor, duplicates)
        if duplicates and duplicates["across"]:
            source = cursor.get("jilin_day_recollect")
            with self.ledger.db:
                self.ledger.db.execute("BEGIN IMMEDIATE")
                self.ledger.settle_task(spec.id, period, "failed", scope=scope, reason=JILIN_CROSS_PAGE_REVIEW)
                if source is not None:
                    self.ledger.db.execute("UPDATE jilin_day_recollections SET status='isolated',finished_at=? "
                                           "WHERE source_attempt_id=? AND status='pending'", (self.clock(), source))
                if empty_rechecks.CURSOR in cursor:
                    empty_rechecks.review(self.ledger, cursor[empty_rechecks.CURSOR], JILIN_CROSS_PAGE_REVIEW)
            self.state.event("jilin_cross_page_duplicates_review", dataset=spec.id, period=period, scope=scope,
                             records=cursor["records"], pages=len(cursor["pages"]), source_attempt=source, **duplicates)
            return None
        if empty_rechecks.CURSOR in cursor:
            first_nonempty = empty_rechecks.finish(self.ledger, spec, period, scope, result, cursor)
            if first_nonempty is not None:
                self.state.event("jilin_daily_first_nonempty", dataset=spec.id,
                                 first_nonempty_at=datetime.fromtimestamp(first_nonempty, periods.CHINA).isoformat())
            return None
        if "jilin_day_recollect" not in cursor:
            super()._settle_page_task(spec, period, scope, result, cursor)
            if self.province.id == "jilin" and not scope and cursor["records"] > 0:
                filter_trials.queue_nonempty_recheck(self, spec, period, len(cursor["pages"]))
            return None
        omitted = day_recollects.finish(self.ledger, spec, period, scope, result, cursor,
                                        empty_reason=self._empty_listing_reason(cursor) if not cursor["records"] else None)
        self.state.event("period_recollect_completed", dataset=spec.id, period=period, scope=scope,
                         source_attempt=cursor["jilin_day_recollect"], pages=cursor["page"], records=cursor["records"],
                         omitted_original_pages=omitted)

    def _jilin_page_duplicates(self, spec, period, scope, cursor):
        if len(cursor["pages"]) < 2:
            return None
        records_path = spec.request["pagination"]["records"]
        seen = set()
        across = within = 0
        for page in cursor["pages"]:
            path = day_recollects.original_path(self, spec.id, period, collection_page_scope(scope, page["page"]),
                                                page["sha256"])
            raw = self._verify_retained_page(path, page["sha256"])
            records = paging.get_path(json.loads(raw), records_path)
            if not isinstance(records, list) or len(records) != page["records"]:
                raise Fault("production_page_original_mismatch", "unknown")
            keys = {hashlib.sha256(canonical(record)).digest() for record in records}
            within += len(records) - len(keys)
            across += len(seen.intersection(keys))
            seen.update(keys)
        return {"across": across, "within": within}

    def _page_task_settled(self, spec):
        self.state.clear_unsent_streaks((spec.id,))

    async def collect(self, spec, period, scope=""):
        if self.province.id != "jilin":
            return await self._collect_production(spec, period, scope)
        key = (spec.id, period, scope)
        try:
            result = await self._collect_production(spec, period, scope)
        except Fault as fault:
            if fault.code == SITE_SERVICE_UNAVAILABLE:
                service_unavailable.defer_task(self, key, fault)
            raise
        service_unavailable.clear_task(self.state, key)
        return result

    async def _collect_production(self, spec, period, scope):
        transport = self.transport if isinstance(self.transport, ProductionTransport) else None
        if self.province.id == "jilin" and scope.startswith("jlproof_"):
            return await filter_trials.collect_trial(self, spec, period, scope)
        if self.province.id == "jilin" and scope in attachment_preflight.PREFLIGHT_SCOPES:
            return await attachment_preflight.collect(self, spec, period, scope)
        if (self.province.id == "jilin" and spec.scopes and not scope
                and spec.source.get("native_filter_keep_default") is True
                and self._jilin_filter_admission(spec) == "option_scopes"):
            spec = replace(spec, scopes=[])
        try:
            result = await super().collect(spec, period, scope)
        except _TaskIsolated:
            if transport is not None:
                transport.forget_page()
            return None
        except Fault as fault:
            if transport is not None:
                transport.forget_page()
            if (self.province.id == "jilin" and self._recheck_schema_ready and not fault.unsent
                    and fault.code not in DEFERRED | {"spacing_not_elapsed"}
                    and (recheck := empty_rechecks.active(self.ledger, spec.id, period, scope)) is not None):
                empty_rechecks.review(self.ledger, recheck["id"], fault.code)
                self.state.remove("page_cursor")
            if (self.province.id == "jilin" and fault.code == MENU_LEAF_NOT_LOADED
                    and spec.id in day_recollects.MENU_RETRY_DATASETS
                    and type(attempt := fault.detail.get(JILIN_MENU_HOLD_ATTEMPT)) is int
                    and day_recollects.plan_for(self.ledger, spec.id, period, scope) is not None
                    and self._jilin_menu_failure_streak(spec.id, attempt)):
                self.state.remove("page_cursor")
                raise
            if (self.province.id == "jilin" and (day_recollects.member_snapshot(spec)
                    or (spec.id, period, scope) == day_recollects.SECURITY_RESIZE_TASK
                    or spec.id == day_recollects.PUBLICATION_RESIZE_DATASET)
                    and self._isolate_snapshot_recollection(spec, period, scope, fault)):
                return None
            if fault.code != JILIN_LEAF_RENDER_MISMATCH:
                raise
            self._settle_snapshot_isolation(spec, period, scope, fault.detail)
            return None
        except (Exception, asyncio.CancelledError):
            if transport is not None:
                transport.forget_page()
            raise
        if transport is not None:
            transport.page_verified()
        return result

    def _isolate_snapshot_recollection(self, spec, period, scope, fault):
        plan = day_recollects.plan_for(self.ledger, spec.id, period, scope)
        if (plan is None or self.state.blocked() or self.state.control().get("stop_all")
                or fault.code in DEFERRED or fault.code in {"spacing_not_elapsed", "stop_all_requested"}
                or not (fault.unsent and fault.category == "local" or fault.category == "site_data" and fault.http_status == 200)
                or self.ledger.unsettled() or pending_requests(self.ledger)):
            return False
        source = plan["source_attempt_id"]
        reason = "isolated:" + fault.code
        with self.ledger.db:
            self.ledger.db.execute("BEGIN IMMEDIATE")
            self.hold_dataset(spec.id, fault.code, "quarantined" if not fault.unsent else "paused")
            if source == day_recollects.SECURITY_RESIZE_SOURCE:
                previous = json.loads(plan["entry_json"])
                self.ledger.settle_task(spec.id, period, "saved", scope=scope, reason=previous["reason"],
                                        sha256=previous["saved_pages"][-1]["sha256"])
            else:
                self.ledger.settle_task(spec.id, period, "failed", scope=scope, reason=reason)
            self.ledger.db.execute("UPDATE jilin_day_recollections SET status='isolated',finished_at=? WHERE source_attempt_id=?",
                                  (self.ledger.clock(), source))
        cursor = self.state.read("page_cursor") or {}
        if cursor.get("jilin_day_recollect") == source:
            self.state.remove("page_cursor")
        self.state.event("period_recollect_isolated", dataset=spec.id, period=period, scope=scope,
                         source_attempt=source, reason=reason)
        if (isinstance(self.transport, ProductionTransport) and fault.code in JILIN_SAME_PAGE_SCOPE_STOPS
                and type(attempt := fault.detail.get(JILIN_SCOPE_HOLD_ATTEMPT)) is int):
            self.transport.gate.resume_after_jilin_dataset_hold(spec.id, attempt, fault.code)
        return True

    def _settle_snapshot_isolation(self, spec, period, scope, receipt):
        attempt, page = receipt["attempt_id"], receipt["page_number"]
        cursor = self.state.read("page_cursor")
        same_cursor = bool(cursor and (cursor["dataset"], cursor["period"], cursor["scope"]) == (spec.id, period, scope))
        size = cursor["page_size"] if same_cursor else self._period_page_size(spec, period)
        row = self._snapshot_request_fact(self._sized(spec, size), period, page, attempt, receipt["request_run"],
                                          receipt["request_sequence"], reply=False)
        reason = "isolated:" + JILIN_LEAF_RENDER_MISMATCH
        if (scope or (row["outcome"], row["reason"], row["http_status"], row["identity_key"])
                != ("failed", JILIN_LEAF_RENDER_MISMATCH, 200, receipt["identity_key"])):
            raise Fault("jilin_snapshot_isolation_unproven", "unknown")
        durable = self.quarantine.directory(spec.id, period, f"attempt_{attempt}") / (receipt["sha256"] + ".bin")
        self._verify_retained_page(durable, receipt["sha256"])
        with self.ledger.db:
            self.ledger.db.execute("BEGIN IMMEDIATE")
            task = self.ledger.task(spec.id, period, scope)
            if (task is None or task["status"] != "pending" or task["artifact_sha256"] is not None
                    or self.ledger.unsettled() or pending_requests(self.ledger)):
                raise Fault("jilin_snapshot_isolation_unproven", "unknown")
            self.hold_dataset(spec.id, JILIN_LEAF_RENDER_MISMATCH, "quarantined")
            self.ledger.settle_task(spec.id, period, "failed", scope=scope, reason=reason)
        if same_cursor:
            self.state.remove("page_cursor")
        entry = {"dataset": spec.id, "period": period, "scope": scope, "attempt": attempt,
                 "reason": reason, "category": "site_data", "next_page": page,
                 "pages_saved": len(cursor["pages"]) if same_cursor else 0,
                 "records_saved": cursor["records"] if same_cursor else 0,
                 "refusal_reason": receipt["render_reason"], "identity_key": receipt["identity_key"],
                 "sha256": receipt["sha256"], "at": time.strftime("%Y-%m-%dT%H:%M:%S")}
        self.state.write("isolated_items", (self.state.read("isolated_items", []) or [])[-999:] + [entry])
        self.state.event("item_isolated", **entry)

    def _legacy_conflict_code(self, identity):
        if self.ledger.legacy_states(identity.key):
            return CONSUMED_QUERY
        if identity.file_key and self.ledger.legacy_file_tombstone(identity.file_key):
            return CONSUMED_FILE
        return None

    def _settle_legacy_conflict(self, identity, period, scope, code, *, preserve_completed=False):
        if self.state.blocked() or self.state.control().get("stop_all"):
            return False
        with self.ledger.db:
            self.ledger.db.execute("BEGIN IMMEDIATE")
            proof = legacy_conflict(self.ledger, identity, period=period, scope=scope, code=code)
            if proof is None:
                return False
            if preserve_completed and proof["state"] in ("saved", "empty"):
                old_state = "file_tombstone" if code == CONSUMED_FILE else proof["state"]
                self.ledger.settle_task(identity.dataset, period, "skipped", scope=scope,
                                        reason="legacy_consumed:" + old_state)
                return True
            self.ledger.settle_task(identity.dataset, period, "failed", scope=scope, reason=proof["reason"])
        cursor = self.state.read("page_cursor")
        if cursor and (cursor["dataset"], cursor["period"], cursor["scope"]) == (identity.dataset, period, scope):
            proof.update(pages_saved=len(cursor["pages"]), records_saved=cursor["records"])
            self.state.remove("page_cursor")
        entry = {**proof, "category": "local", "at": time.strftime("%Y-%m-%dT%H:%M:%S")}
        self.state.write("isolated_items", (self.state.read("isolated_items", []) or [])[-999:] + [entry])
        self.state.event("item_isolated", **entry)
        return True

    def _skip_consumed(self, spec, period, scope, identity):
        code = self._legacy_conflict_code(identity)
        if code is None:
            return False
        return self._settle_legacy_conflict(identity, period, scope, code, preserve_completed=True)

    def _isolate_page_period(self, spec, period, scope, cursor, identity, fault):
        attempt = fault.detail.get(JILIN_PERIOD_REVIEW_ATTEMPT)
        if (fault.code != PAGE_PERIOD_REVIEW or fault.category != "local" or not fault.unsent or type(attempt) is not int
                or fault.http_status is not None or fault.business_status is not None
                or not isinstance(self.transport, ProductionTransport)
                or cursor["page"] < 2 or cursor["page"] <= paging.first_page(spec.request["pagination"])
                or not cursor["pages"] or cursor != self.state.read("page_cursor")
                or self.state.blocked() or self.state.control().get("stop_all")):
            return False
        with self.ledger.db:
            self.ledger.db.execute("BEGIN IMMEDIATE")
            task = self.ledger.task(spec.id, period, scope)
            recollection = cursor.get("jilin_day_recollect")
            exact_attempt = self.ledger.db.execute(
                "SELECT 1 FROM attempts a JOIN attempt_identities i ON i.attempt_id=a.id "
                "WHERE a.id=? AND a.kind='collect' AND a.dataset=? AND a.period=? AND a.scope=? "
                "AND a.outcome='not_sent' AND a.reason=? AND a.finished_at>=a.started_at "
                "AND a.http_status IS NULL AND a.business_status IS NULL "
                "AND i.identity_key=? AND i.identity_json=? "
                "AND NOT EXISTS (SELECT 1 FROM released_attempts WHERE attempt_id=a.id)",
                (attempt, spec.id, period, collection_page_scope(scope, cursor["page"]), fault.code,
                 identity.key, canonical(identity.document()).decode()),
            ).fetchone()
            if (task is None or task["status"] != "pending" or task["artifact_sha256"] is not None
                    or exact_attempt is None
                    or not _jilin_page_requests_unsent(self.ledger, attempt, spec.request["path"])
                    or pending_requests(self.ledger) or not self.transport.gate._cleanup_is_settled()):
                return False
            if recollection is None:
                if self.ledger.consumed_identity(identity.key):
                    return False
            elif not day_recollects.isolate(self.ledger, recollection, identity, period, scope, attempt):
                return False
            self.ledger.settle_task(spec.id, period, "failed", scope=scope, reason=JILIN_PERIOD_ISOLATED)
        active = self.state.read("page_cursor") or {}
        if (active.get("dataset"), active.get("period"), active.get("scope")) == (spec.id, period, scope):
            self.state.remove("page_cursor")
        entry = {"dataset": spec.id, "period": period, "scope": scope, "attempt": attempt,
                 "reason": JILIN_PERIOD_ISOLATED, "category": "local", "next_page": cursor["page"],
                 "pages_saved": len(cursor["pages"]), "records_saved": cursor["records"],
                 "observed_period": fault.detail.get("observed_period"),
                 "refusal_reason": fault.detail.get("refusal_reason"),
                 "at": time.strftime("%Y-%m-%dT%H:%M:%S")}
        if recollection is not None:
            entry["recollection_source_attempt_id"] = recollection
        self.state.write("isolated_items", (self.state.read("isolated_items", []) or [])[-999:] + [entry])
        self.state.event("item_isolated", **entry)
        self.transport.gate.resume_after_jilin_page_isolation(entry)
        return True

    async def _request_collection_page(self, spec, period, scope, attempt_scope, cursor, request):
        page = cursor["page"]
        identity = self.task_identity(spec, period, scope, page=page)
        if "jilin_day_recollect" in cursor:
            return await self._request_recollected_page(spec, period, scope, attempt_scope, cursor, request, identity)
        if empty_rechecks.CURSOR in cursor:
            result = await self._request_empty_recheck_page(spec, period, attempt_scope, cursor, request, identity)
            recheck = cursor[empty_rechecks.CURSOR]
            if baseline := empty_rechecks.baseline(self.ledger, recheck, page):
                actual = hashlib.sha256(result.response.body).hexdigest()
                matches = actual == baseline["sha256"]
                if not matches:
                    empty_rechecks.review(self.ledger, recheck, empty_rechecks.PREFIX_MISMATCH)
                    self.state.remove("page_cursor")
                self.state.event("jilin_empty_recheck_prefix_compared", dataset=spec.id, period=period, scope=scope,
                                 recheck=recheck, page=page, previous_attempt=baseline["attempt"],
                                 expected_sha256=baseline["sha256"], received_sha256=actual, matches=matches)
                if not matches:
                    raise _TaskIsolated()
            return result
        if self.province.id == "jilin" and day_recollects.plan_for(self.ledger, spec.id, period, scope) is not None:
            raise Fault(day_recollects.EVIDENCE, "unknown")
        row = self.ledger.db.execute("SELECT path,sha256,state FROM production_sample_pages WHERE identity_key=?",
                                     (identity.key,)).fetchone()
        recheck = (row is not None and spec.documents is None
                   and rechecks.needs_period_recheck(identity.period["kind"], identity.operation, row["state"]))
        if recheck and not self._recheck_schema_ready:
            self.acquire()
        if row is not None and not recheck:
            if isinstance(self.transport, ProductionTransport):
                self.transport.forget_page()
            path = self.samples.root / row["path"]
            return self._retained_page(spec, period, page, path, row["sha256"], row["state"])
        prior = rechecks.recorded_attempt(self.ledger.db, identity.key) if recheck else None
        attempt = rechecks.formal_page_attempt(self.ledger.db, identity.key)
        if attempt:
            if isinstance(self.transport, ProductionTransport):
                self.transport.forget_page()
            # An interruption between response spooling and cursor advancement
            # resumes from the already charged original.
            matches = [record for record in self.responses.records(spec.id)
                       if record["period"] == period and record.get("scope") == f"attempt_{attempt['id']}"]
            if len(matches) != 1:
                raise Fault("production_page_original_missing", "unknown")
            record = matches[0]
            if JILIN_SNAPSHOT_PROOF in record:
                return self._retained_snapshot_page(spec, period, page, attempt, record, cursor)
            if prior is not None and prior["attempt_id"] == attempt["id"]:
                cursor["period_rechecked"] = True
            return self._retained_page(spec, period, page, self.responses.root / record["path"],
                                       record["sha256"], "saved" if attempt["outcome"] == "success" else "empty")
        if recheck:
            try:
                _, source_attempt = rechecks.source_page(self.ledger, identity)
            except ValueError as error:
                raise Fault(str(error), "unknown") from None
            path = self.samples.root.resolve() / row["path"]
            if rechecks.has_sampling_period_proof(identity.key, source_attempt, row["sha256"]):
                if isinstance(self.transport, ProductionTransport):
                    self.transport.forget_page()
                return self._retained_page(spec, period, page, path, row["sha256"], row["state"])
            if prior is not None:
                previous = self.ledger.db.execute("SELECT outcome,reason FROM attempts WHERE id=?",
                                                  (prior["attempt_id"],)).fetchone()
                if (previous and previous["outcome"] == "not_sent"
                        and previous["reason"] in JILIN_RECHECK_PREPARATION_FAULTS):
                    code = previous["reason"]
                    self.hold_dataset(spec.id, "unsent:" + code, "paused")
                    raise Fault(code, "local", unsent=True)
                raise Fault(rechecks.SPENT, "unknown")
            if not rechecks.has_period_matcher(spec) or not request.get("match_request_body"):
                self._mark_period_recheck(spec.id, period, scope, rechecks.MATCHER_REQUIRED)
                self.state.remove("page_cursor")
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
                if spent is not None and fault.detail.get(JILIN_PREPARATION_RECHECK_UNSENT):
                    # Keep the one-shot reservation. This dataset stays held
                    # after cooldown would otherwise try the same recheck.
                    self.hold_dataset(spec.id, "unsent:" + fault.code, "paused")
                if spent is not None and fault.code in DEFERRED:
                    raise Fault(rechecks.SPENT, "unknown") from fault
                raise
            cursor["period_rechecked"] = True
            return result
        code = self._legacy_conflict_code(identity)
        if code is not None and self._settle_legacy_conflict(identity, period, scope, code):
            raise _TaskIsolated()
        if self.province.id == "jilin" and _has_snapshot_leaf(spec):
            if page > 1:
                request = {**request, "_jilin_snapshot_total": cursor["reported_total"]}
        elif (self.province.id == "jilin" and page >= 2 and page > paging.first_page(spec.request["pagination"])
                and cursor["pages"] and cursor == self.state.read("page_cursor")):
            request = {**request, "_jilin_resumed_page": (spec.id, period, page)}
        try:
            return await super()._request_collection_page(spec, period, scope, attempt_scope, cursor, request)
        except Fault as fault:
            if (self.province.id == "jilin" and not scope and page > 1
                    and fault.code == day_recollects.ZERO_TOTAL_FAILURE
                    and fault.category == "site_data" and not fault.unsent
                    and self._isolate_zero_total_continuation(spec, period, attempt_scope, cursor)):
                raise _TaskIsolated() from fault
            if self._isolate_page_period(spec, period, scope, cursor, identity, fault):
                raise _TaskIsolated() from fault
            if JILIN_PERIOD_REVIEW_ATTEMPT in fault.detail:
                if self.state.control().get("stop_all"):
                    raise Fault("stop_all_requested", "local") from fault
                raise Fault("jilin_page_period_evidence_conflict", "unknown") from fault
            raise

    async def _request_empty_recheck_page(self, spec, period, attempt_scope, cursor, request, identity):
        recheck = cursor[empty_rechecks.CURSOR]
        try:
            attempt = empty_rechecks.page_attempt(self.ledger, recheck, identity.page)
            if attempt is None:
                empty_rechecks.authorize_attempt(self.ledger, "collect", spec.id, period, attempt_scope, identity, recheck)
            else:
                status = empty_rechecks.retained(attempt, identity)
        except ValueError as error:
            raise Fault(str(error), "unknown") from None
        if attempt is not None:
            if isinstance(self.transport, ProductionTransport):
                self.transport.forget_page()
            records = [record for record in self.responses.records(spec.id)
                       if (record["period"], record.get("scope")) == (period, f"attempt_{attempt['id']}")]
            if len(records) != 1:
                raise Fault("production_page_original_missing", "unknown")
            record = records[0]
            return self._retained_page(spec, period, identity.page, self.responses.root / record["path"],
                                       record["sha256"], status)
        return await self.request("collect", request, spec.response, dataset=spec.id, period=period, scope=attempt_scope,
                                  identity=identity, lane=spec.source.get("lane"), jilin_empty_recheck=recheck)

    def _isolate_zero_total_continuation(self, spec, period, attempt_scope, cursor):
        from .production_jilin_review import isolate_zero_total

        if not isinstance(self.transport, ProductionTransport) or not self.transport.gate._cleanup_is_settled():
            return False
        row = self.ledger.db.execute(
            "SELECT id FROM attempts WHERE (dataset,period,scope)=(?,?,?) ORDER BY id DESC LIMIT 1",
            (spec.id, period, attempt_scope),
        ).fetchone()
        if row is None:
            return False
        try:
            isolate_zero_total(self.ledger, self.instance, self.province, self.state, row["id"],
                               filter_coverage.APPROVAL, record=lambda: None, active_cursor=cursor)
        except ValueError:
            return False
        return True

    async def _request_recollected_page(self, spec, period, scope, attempt_scope, cursor, request, identity):
        source = cursor["jilin_day_recollect"]
        try:
            plan = day_recollects.plan_for(self.ledger, spec.id, period, scope)
            if (plan is None or plan["source_attempt_id"] != source
                    or json.loads(plan["entry_json"])["request_fingerprint"] != day_recollects.request_fingerprint(spec)):
                raise Fault(day_recollects.EVIDENCE, "unknown")
            attempt = day_recollects.page_attempt(self.ledger, source, identity.page)
            if attempt is None:
                # Check the receipt and preceding pages before any native preflight.
                previous = day_recollects.authorize_attempt(self.ledger, "collect", spec.id, period, attempt_scope,
                                                           identity, source)
                if previous is not None:
                    self._verify_retained_page(day_recollects.original_path(self, spec.id, period, attempt_scope, previous),
                                               previous)
            else:
                if isinstance(self.transport, ProductionTransport):
                    self.transport.forget_page()
                if (attempt["identity_key"] != identity.key or attempt["identity_json"] != canonical(identity.document()).decode()
                        or attempt["finished_at"] is None or attempt["http_status"] != 200
                        or attempt["outcome"] not in ("success", "empty")):
                    raise Fault(day_recollects.EVIDENCE, "unknown")
                # Recover the exact new reply after a local checkpoint interruption, never the old prefix.
                if (digest := attempt["received_sha256"]) is not None and digest == attempt["previous_sha256"]:
                    path = day_recollects.original_path(self, spec.id, period, attempt_scope, digest)
                    return self._retained_page(spec, period, identity.page, path, digest, "saved")
                matches = [r for r in self.responses.records(spec.id)
                           if (r["period"], r.get("scope")) == (period, f"attempt_{attempt['attempt_id']}")]
                if len(matches) != 1:
                    raise Fault("production_page_original_missing", "unknown")
                record = matches[0]
                if JILIN_SNAPSHOT_PROOF in record:
                    return self._retained_snapshot_page(spec, period, identity.page,
                                                        {"id": attempt["attempt_id"], "outcome": attempt["outcome"]}, record, cursor)
                return self._retained_page(spec, period, identity.page, self.responses.root / record["path"],
                                           record["sha256"], "saved" if attempt["outcome"] == "success" else "empty")
        except ValueError as error:
            raise Fault(str(error), "unknown") from None
        try:
            return await self.request("collect", request, spec.response, dataset=spec.id, period=period, scope=attempt_scope,
                                      identity=identity, lane=spec.source.get("lane"), day_recollect=source)
        except Fault as fault:
            if self._isolate_page_period(spec, period, scope, cursor, identity, fault):
                raise _TaskIsolated() from fault
            if JILIN_PERIOD_REVIEW_ATTEMPT in fault.detail:
                if self.state.control().get("stop_all"):
                    raise Fault("stop_all_requested", "local") from fault
                raise Fault(day_recollects.EVIDENCE, "unknown") from fault
            raise

    def _mark_period_recheck(self, dataset, period, scope, reason):
        self.ledger._write("UPDATE tasks SET reason=?,updated_at=? WHERE dataset=? AND period=? AND scope=? AND status='pending'",
                           (reason, self.clock(), dataset, period, scope))

    def _next_pending_task(self, spec, oldest):
        if self.province.id == "jilin" and spec.scopes and navigation_plan(spec) is not None:
            newest = spec.newest_due()
            return self.ledger.db.execute(
                "SELECT * FROM tasks WHERE dataset=? AND status='pending' AND (scope<>'' OR ?) "
                "AND (? IS NULL OR period<=?) AND (? IS NULL OR period>=?) ORDER BY period DESC,scope LIMIT 1",
                (spec.id, spec.source.get("native_filter_keep_default") is True, newest, newest, oldest, oldest),
            ).fetchone()
        if rechecks.has_period_matcher(spec):
            return super()._next_pending_task(spec, oldest)
        return self.ledger.next_task([spec.id], newest=spec.newest_due(), oldest=oldest, exclude_reason=rechecks.MATCHER_REQUIRED)

    def _waiting_task_review(self, enabled):
        blocked = {row[0] for row in self.ledger.db.execute(
            "SELECT DISTINCT dataset FROM tasks WHERE status='pending' AND reason='period_matcher_required'")}
        return sorted(spec.id for spec in enabled if spec.id in blocked and not rechecks.has_period_matcher(spec))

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

    def _retained_page(self, spec, period, page, path, sha256, state):
        raw = self._verify_retained_page(path, sha256)
        response = Response(200, "application/json", raw)
        outcome = evaluate(spec.response, response)
        if outcome.result != state:
            raise Fault("production_page_outcome_mismatch", "unknown")
        return Result(outcome, response, parsed=_decode(self.decoder, spec, period, page, raw))

    def _period_page_size(self, spec, period):
        if self.province.id == "jilin" and (spec.id, period, "") == day_recollects.SECURITY_RESIZE_TASK:
            plan = day_recollects.plan_for(self.ledger, spec.id, period, "")
            if plan is not None and plan["source_attempt_id"] == day_recollects.SECURITY_RESIZE_SOURCE:
                return day_recollects.SECURITY_RESIZE_SIZE
        if self.province.id == "jilin" and _has_snapshot_leaf(spec):
            if spec.id == day_recollects.PUBLICATION_RESIZE_DATASET:
                plan = day_recollects.plan_for(self.ledger, spec.id, period, "")
                if plan is not None and plan["source_attempt_id"] == day_recollects.PUBLICATION_RESIZE_ATTEMPT:
                    return json.loads(plan["entry_json"])["native_page_size"]
            # A replay starts at the first reservation's original size, even
            # after one or more continuations at the observed portal size.
            first = self.ledger.db.execute(
                "SELECT json_extract(i.identity_json,'$.dimensions._page_size') FROM attempts a "
                "JOIN attempt_identities i ON i.attempt_id=a.id WHERE a.dataset=? AND a.period=? AND a.scope=? "
                "AND a.kind='collect' AND a.outcome IN ('success','empty') AND a.id NOT IN "
                "(SELECT attempt_id FROM released_attempts)",
                (spec.id, period, collection_page_scope("", 1)),
            ).fetchall()
            if len(first) == 1 and type(first[0][0]) is int and 1 <= first[0][0] <= 1000:
                return first[0][0]
        return super()._period_page_size(spec, period)

    def _retained_snapshot_page(self, spec, period, page, attempt, record, cursor):
        proof = record[JILIN_SNAPSHOT_PROOF]
        if not isinstance(proof, dict):
            raise Fault("jilin_snapshot_retained_proof_mismatch", "unknown")
        size = proof.get("page_size")
        member = (spec.id in MEMBER_LISTS and page == 1 and proof.get("member_one_page") is True
                  and proof.get("reported_total") == proof.get("records"))
        if (self.province.id != "jilin" or not (_has_snapshot_leaf(spec) or member) or proof.get("attempt_id") != attempt["id"]
                or proof.get("page_number") != page or proof.get("sha256") != record["sha256"]
                or type(size) is not int or not 1 <= size <= 1000
                or (page > 1 and (size != cursor["page_size"] or proof.get("reported_total") != cursor["reported_total"]))):
            raise Fault("jilin_snapshot_retained_proof_mismatch", "unknown")
        row = self._snapshot_request_fact(spec, period, page, attempt["id"], proof.get("request_run"),
                                          proof.get("request_sequence"), reply=False)
        if row["identity_key"] != proof.get("identity_key") or row["http_status"] != 200:
            raise Fault("jilin_snapshot_retained_proof_mismatch", "unknown")
        path = self.responses.directory(spec.id, period, f"attempt_{attempt['id']}") / (record["sha256"] + ".json")
        if path != self.responses.root / record["path"]:
            raise Fault("jilin_snapshot_retained_proof_mismatch", "unknown")
        raw = self._verify_retained_page(path, proof["sha256"])
        response = Response(200, "application/json", raw, operation={JILIN_SNAPSHOT_PROOF: proof})
        outcome = evaluate(_snapshot_response_spec(spec), response)
        if (row["outcome"] != attempt["outcome"] or outcome.result != record.get("outcome")
                or outcome.result != ("saved" if attempt["outcome"] == "success" else "empty")):
            raise Fault("production_page_outcome_mismatch", "unknown")
        return Result(outcome, response, parsed=_decode(self.decoder, self._sized(spec, size), period, page, raw))

    def _page_result(self, result, pagination, cursor):
        if cursor.get("jilin_day_recollect") == day_recollects.SECURITY_RESIZE_SOURCE:
            pagination = {**pagination, "max_pages": 4}
        if proof := (result.response.operation or {}).get(JILIN_SNAPSHOT_PROOF):
            cursor["page_size"] = proof["page_size"]
            count, done = collection_page_result(result, {**pagination, "page_size": cursor["page_size"]}, cursor)
            if (count != proof["records"] or count != len(result.parsed.rows)
                    or cursor["reported_total"] != proof["reported_total"]):
                raise paging.PagingError("jilin_snapshot_result_proof_mismatch")
            return count, done
        count, done = collection_page_result(result, pagination, cursor)
        if (self.province.id == "jilin" and cursor.get("dataset") in day_recollects.MEMBER_RECOLLECTIONS.values()
                and done and cursor["records"] + count != cursor["reported_total"]):
            raise paging.PagingError("production_pagination_total_inconsistent")
        return count, done

    def _deferred_request(self, fault):
        if fault.code == SITE_SERVICE_UNAVAILABLE:
            service_unavailable.defer_request(self, fault)
            self._status(SITE_SERVICE_UNAVAILABLE)
            return 1
        if fault.code == rechecks.MATCHER_REQUIRED:
            self._status(rechecks.MATCHER_REQUIRED)
            return 1
        if fault.code not in DEFERRED:
            return None
        if fault.code == "production_site_unavailable":
            return self._retry_wait() or 1
        self._status(fault.code)
        return 1

    def _hold_unsent(self, dataset, code, detail=None):
        if self.province.id == "jilin" and (code == MENU_LEAF_NOT_LOADED
                or (dataset, code) == ("JL304", JILIN_MONTH_PICKER_MISSING)):
            attempt = (detail or {}).get(JILIN_MENU_HOLD_ATTEMPT)
            streak = self._jilin_menu_failure_streak(dataset, attempt, code)
            if streak:
                reason = "unsent:" + code
                hold = {"reason": reason, "status": "paused", "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                        "attempt_id": attempt, "streak": streak}
                if streak < JILIN_MENU_HOLDS_TO_STOP:
                    hold["until"] = self.clock() + JILIN_MENU_COOLDOWN_SECONDS
                    if dataset in JILIN_COLD_MENU_DATASETS and (detail or {}).get("jilin_menu_root_empty"):
                        markers = self.state.read("jilin_cold_menu_retries", {})
                        self.state.write("jilin_cold_menu_retries", {**markers, dataset: attempt})
                with self.state.edit_dataset_holds() as holds:
                    if dataset in holds:
                        return
                    holds[dataset] = hold
                self.state.event("dataset_held", dataset=dataset, **{key: value for key, value in hold.items() if key != "at"})
            else:
                self.hold_dataset(dataset, "unsent:" + code, "paused")
            return
        if (code in JILIN_SAME_PAGE_SCOPE_STOPS and type(attempt := (detail or {}).get(JILIN_SCOPE_HOLD_ATTEMPT)) is int
                and isinstance(self.transport, ProductionTransport)):
            # Engine.request already settled the attempt. Persist the hold
            # before clearing the local stop; the failed task stays pending.
            self.hold_dataset(dataset, "unsent:" + code, "paused")
            self.transport.gate.resume_after_jilin_dataset_hold(dataset, attempt, code)
            return
        spec = self._production_specs().get(dataset) if code in JILIN_COMPREHENSIVE_UNREADY else None
        if (code in (JILIN_COMPREHENSIVE_UNPROVEN, JILIN_MEMBER_SCOPE_MISSING)
                or spec and (spec.source.get("menu_path") or [None])[0] == "综合查询"):
            self.hold_dataset(dataset, "unsent:" + code, "paused")
        else:
            super()._hold_unsent(dataset, code, detail)

    def _jilin_cold_menu_retry(self, dataset):
        historical = {"JL596": 36475}
        recorded = self.state.read("jilin_cold_menu_retries", {}).get(dataset, historical.get(dataset))
        latest = self.ledger.db.execute("SELECT id,outcome,reason FROM attempts WHERE dataset=? AND kind='collect' "
                                        "ORDER BY id DESC LIMIT 1", (dataset,)).fetchone()
        return latest is not None and tuple(latest) == (recorded, "not_sent", MENU_LEAF_NOT_LOADED)

    def _jilin_menu_failure_streak(self, dataset, attempt, failure=MENU_LEAF_NOT_LOADED):
        if (type(attempt) is not int or self.state.blocked() or self.state.control().get("stop_all")
                or self.ledger.unsettled() or pending_requests(self.ledger)):
            return 0
        spec = self._production_specs()[dataset]
        rows = self.ledger.db.execute(
            "SELECT a.*,i.identity_key FROM attempts a LEFT JOIN attempt_identities i ON i.attempt_id=a.id "
            "WHERE a.dataset=? AND a.kind='collect' ORDER BY a.id DESC LIMIT ?",
            (dataset, JILIN_MENU_HOLDS_TO_STOP),
        ).fetchall()
        if not rows or rows[0]["id"] != attempt:
            return 0
        from .production_jilin_review import _require_no_original

        streak = 0
        for row in rows:
            reason = row["reason"]
            if (dataset, row["id"], reason) == ("JL594", 36038, "jilin_report_view_not_ready"):
                review = day_recollects.member_one_page_plan(self.ledger, 35205)
                if review and review["member_one_page_review"] == row["id"]:
                    reason = MENU_LEAF_NOT_LOADED
            if ((row["outcome"], reason, row["http_status"], row["business_status"])
                    != ("not_sent", failure, None, None)
                    or row["finished_at"] is None or row["finished_at"] < row["started_at"]
                    or not row["identity_key"]
                    or not _jilin_page_requests_unsent(self.ledger, row["id"], spec.request["path"])):
                break
            if "pagination" in spec.request:
                suffix = collection_page_scope("", paging.first_page(spec.request["pagination"]))
                if row["scope"] != suffix and not row["scope"].endswith("." + suffix):
                    break
                scope = row["scope"].removesuffix(suffix).removesuffix(".")
            else:
                scope = row["scope"]
            task = self.ledger.task(dataset, row["period"], scope)
            if task is None or task["status"] != "pending" or task["artifact_sha256"] is not None:
                break
            try:
                plan = day_recollects.plan_for(self.ledger, dataset, row["period"], scope)
                if plan is not None:
                    if not day_recollects.menu_retry_unsent(self.ledger, self.instance.resolve(), row, plan):
                        break
                else:
                    if self.ledger.consumed_identity(row["identity_key"]):
                        break
                    _require_no_original(self.ledger, self.instance.resolve(), self.state, row, scope)
            except (OSError, ValueError):
                break
            streak += 1
        return streak

    def _retry_wait(self):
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

    async def tick(self):
        # Read the attached page first so a login/captcha is acted on even
        # while the site is in backoff. The common loop owns actual scheduling.
        if not (self.state.blocked() or self.state.control().get("stop_all") or self.ledger.dispatch_blocker()):
            delay = service_unavailable.wait(self) if self.province.id == "jilin" else None
            if delay is None:
                delay = self._retry_wait()
            if delay is not None:
                fault = await self.check_session() if self.check_session else None
                if fault is not None:
                    self.block(fault, decide(fault, "collect"))
                if not self.state.blocked():
                    return delay
        result = await super().tick()
        if self.province.id == "jilin" and not self.state.blocked():
            service_unavailable.wait(self)
        return result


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
            return {**requests, **rechecks.report(db, specs, include_items=recheck_items),
                    "request_budget": budget.get("request_budget"),
                    "budget_mode": budget.get("budget_mode") or ("finite" if "request_budget" in budget else None)}
    except (sqlite3.Error, OSError, ValueError):
        return {"production_metrics_error": "ledger_unreadable"}


async def accept(province, handoff, *, attach, stopped, decoder=None, browser_guard=guard_browser):
    from .cli import _held

    spec_paths = frozenset(spec.request["path"] for spec in province.datasets().values() if spec.request.get("path"))
    specs = validate_scope(province, handoff["scope"])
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
        session = engine._session()
        keeper = session.get("keepalive_dataset")
        if keeper and (keeper not in handoff["scope"] or not session.get("keepalive_period")):
            raise ValueError("production_keepalive_outside_scope_or_period_missing")
        if engine.ledger.unsettled() or pending_requests(engine.ledger):
            engine.state.block("production_unsettled_requests", category="unknown", keepalive_allowed=False)
            raise ValueError("production_unsettled_requires_review")
        if list_retry.open_checkpoint(engine.ledger.db):
            engine.state.block(list_retry.UNKNOWN_REQUEST, category="unknown", keepalive_allowed=False)
            raise ValueError("jilin_in_place_list_retry_requires_review")
        driver, page = await _attach_or_stop(attach, province, stopped)
        if driver is not None:
            log = ProductionLog(engine.ledger, uuid.uuid4().hex)
            gate = ProductionGate(page, engine, log, stopped, dataset_paths=spec_paths,
                                  background_paths=background, telemetry_paths=telemetry)
            native = ComponentSampler(page, province, gate)
            navigation = JilinNavigation(page, province, gate)
            native.select_frame = navigation.ensure_frame
            native.before_call = navigation.prepare_filters
            engine.transport = ProductionTransport(native, gate, navigation)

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
                if blocker:
                    engine._status(blocker)
                elif gate.closed and not gate.blocked and gate.reason:
                    engine._status(gate.reason)
                result.update(attempts=engine.ledger.attempts_since_handoff())
                return bool(blocker or blocked or gate.closed and not gate.blocked or engine.state.control().get("stop_all")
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
