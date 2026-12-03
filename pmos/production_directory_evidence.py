"""One native first page for a paused directory, in a separate evidence ledger."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, closing
from dataclasses import dataclass
from datetime import datetime
import json
from pathlib import Path
import re
import sqlite3
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4

from . import paging, platform, production_ownership as ownership
from .browser.attach import AttachError
from .browser.disclosure_navigation import HOME_PATHS, OPEN_DISCLOSURE_JS, OPEN_FAILURES, disclosure_facts
from .browser.inspection import ARM_JS, DISARM_JS
from .browser.observation import EvidenceLog, ensure_unblocked, province_owner, save_bytes
from .browser.pinned_page_trace import _marked
from .contracts import canonical, reject_secrets
from .faults import Fault
from .ledger import Ledger, validate_ledger_path
from .production import pending_requests
from .production_accounting import initialize_accounting, pacing_wait
from .production_candidates import LIMIT, SCHEMA
from .production_handoff import ensure_receipt
from .production_menu_observation import ENTRY_CONFIG_NORMALIZED, ENTRY_CONFIG_PATHS, SIDE_STATUS, STATIC_SUFFIX, _refused_path
from .production_navigation_inspection import (InspectionGate, MOUNT, PORTAL_NOT_READY, REQUESTS, _monitor,
                                               _portal_ready, _post_body, _route_key, _text_protection, _unless_stopped)
from .production_quarantine import _stopped_worker, _unchanged_ledger
from .province_registry import NAVIGATION_KEY
from .recon import _alarm, _background_paths, _telemetry_paths
from .sampling import _attach_or_stop, _cancel
from .state import StateStore, now_iso
from .validate import classify_envelope

MODE = "directory_evidence"
REASON = "candidate_directory_evidence_"
MENU_TREE_NOT_READY = REASON + "menu_tree_not_ready"
QUERY = "directory_evidence_query"
MAX_ROUTES = 150
ACTION_WAIT = 12  # Bounds the wait for a native action to produce a request, not an admitted response.
QUIET = .5
SIZES = ownership.MEMBER_SIZES
DISCLOSURE = "/px-settlement-infpubquery/ipDisclosureApply/"
MEMBERS = ownership.MEMBER_TARGET
CONFIG = ownership.MEMBER_CONFIGURATION
TARGET_CONFIG = {DISCLOSURE + "getData": CONFIG + "ByPublishType", DISCLOSURE + "getDataJY": CONFIG + "ByPublishType",
                 MEMBERS: CONFIG}
MEMBER_ANCHORS = ownership.MEMBER_ANCHORS
ATTACHMENT_PREFIXES = ("/px-settlement-infpubmeex/", "/px-settlement-infpubquery/ipattachment/")
METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "CONNECT", "TRACE"})
PROBE = Path(__file__).with_name("browser").joinpath("directory_evidence.js").read_text(encoding="utf-8")
CONFIG_MAX_BYTES = 2**20


def _held(state, dataset):
    holds = state.read("dataset_holds", {})
    hold = holds.get(dataset) if isinstance(holds, dict) else None
    return (isinstance(hold, dict) and hold.get("status") in ("paused", "quarantined")
            and hold.get("until") is None and isinstance(hold.get("reason"), str) and bool(hold["reason"]))


@dataclass(frozen=True)
class EvidencePlan:
    dataset: str
    request: dict
    spec_sha256: str
    model_sha256: str
    configuration: str
    row_field: str
    column_sha256: str | None
    foreign_columns: dict
    sizes: tuple[int, ...]
    member_anchor_sha256: str | None = None

    @property
    def member(self):
        return self.row_field == "memberType"

    def receipt(self):
        nav = self.request[NAVIGATION_KEY]
        return {"dataset": self.dataset, "spec_sha256": self.spec_sha256, "menu_sha256": nav["menu_sha256"],
                "menu_path": nav["path"], "component": nav["binding"]["component"], "page": 1,
                "page_sizes": self.sizes, "configuration_path": self.configuration,
                "target": {"method": "POST", "path": self.request["path"], "limit": 1}, "row_field": self.row_field,
                **({"member_anchor_sha256": self.member_anchor_sha256} if self.member_anchor_sha256 else {})}


def plan_directory_evidence(rules, specs, dataset, handoff, ledger, state):
    spec = specs.get(dataset)
    if (spec is None or dataset not in handoff["scope"] or dataset in ledger.retired_datasets()
            or spec.status != "enabled" or spec.scopes or spec.documents is not None or spec.keepalive):
        raise ValueError(REASON + "registered_dataset_required")
    if not _held(state, dataset):
        raise ValueError(REASON + "dataset_hold_required")
    request = spec.request
    path = request.get("path")
    member = path == MEMBERS
    contract = spec.source.get("decoder_contract") or {}
    row_field = "memberType" if member else "informationId"
    if (path not in TARGET_CONFIG or path not in rules.shared_directory_paths or spec.period["kind"] != "snapshot"
            or request.get("transport") != "component" or request.get("method") != "POST"
            or request.get("capture", "response") != "response" or spec.response.get("kind", "json") != "json"
            or contract.get("profile") != "directory"):
        raise ValueError(REASON + "shared_directory_required")
    pagination = request.get("pagination") or {}
    if ((pagination.get("first_page", 1), pagination.get("records"), pagination.get("total")) != (1, "data.list", "data.total")
            or pagination.get("page_size") not in SIZES):
        raise ValueError(REASON + "first_page_contract_required")
    nav = rules.plan(spec)
    binding = (nav or {}).get("binding", {})
    if (not nav or not nav.get("disclosure") or nav["entry"] != request["frame"]
            or binding.get("component") != ("marketShowQueryZHC" if member else "operationOrganizationQuery")
            or not isinstance(binding.get("queryText"), str) or not binding["queryText"].strip()
            or any(other.id != dataset and (other.source.get("menu_identity_sha256") == nav["menu_sha256"]
                                            or other.source.get("menu_path") == spec.source.get("menu_path"))
                   for other in specs.values())):
        raise ValueError(REASON + "unique_menu_required")
    rule = ownership.rule(rules, specs, spec)
    if (rule is None or not rule.query_model_sha256 or rule.configuration_path != TARGET_CONFIG[path]
            or (rule.response_sha256 and (rule.row_field != row_field or rule.envelope_field))
            or (rule.configuration_column and (rule.configuration_column.array_path, rule.configuration_column.field)
                != ("data", "memberType" if member else "guid"))):
        raise ValueError(REASON + "configuration_contract_required")
    foreign = {}
    for other in specs.values():
        if other.id == dataset or other.request.get("path") not in TARGET_CONFIG:
            continue
        prior = ownership.rule(rules, specs, other)
        if prior and prior.row_field == row_field and prior.response_sha256:
            foreign.setdefault(prior.response_sha256, []).append(other.id)
    anchor = None
    if member:
        for name, (_, digest) in MEMBER_ANCHORS.items():
            if name != dataset and name not in foreign.setdefault(digest, []):
                foreign[digest].append(name)
        if dataset in MEMBER_ANCHORS:
            menu, anchor = MEMBER_ANCHORS[dataset]
            if menu != nav["menu_sha256"] or anchor in foreign or rule.response_sha256 not in (None, anchor):
                raise ValueError(REASON + "member_configuration_unverified")
    shape = {key: request[key] for key in ("frame", "path", "args")}
    shape[NAVIGATION_KEY] = nav
    return EvidencePlan(dataset, shape, ownership.sha(canonical(spec.to_json())), rule.query_model_sha256,
                        rule.configuration_path, row_field, rule.response_sha256, foreign,
                        tuple(sorted({20, pagination["page_size"]})), anchor)


def _strict_json(raw):
    def nonfinite(_):
        raise ValueError("nonfinite_json")

    return json.loads(raw.decode("utf-8"), object_pairs_hook=ownership._json_fields, parse_constant=nonfinite)


def _scalar_digest(value):
    if (type(value) is str and 0 < len(value) <= 256 and value.strip()
            and not re.search(r"[\ud800-\udfff]", value)) or (type(value) is int and abs(value) < 2**53):
        return ownership.sha(canonical(value))


class EvidenceGate(InspectionGate):
    def __init__(self, *args, plan, formal, root, **kwargs):
        super().__init__(*args, **kwargs)
        self.plan, self.formal, self.root = plan, formal, root
        self.dataset = plan.dataset
        self.directory_evidence_leaf_marker = "pmosDirectoryLeaf_" + self.log.run
        self.member_evidence_anchor = plan.member_anchor_sha256
        self.query_marker = "pmosDirectoryQuery_" + self.log.run
        self.initiators = {}
        self.initiators_changed = asyncio.Event()
        self.trace_overflow = False
        self.configuration_started = asyncio.Event()
        self.configurations = []
        self.target_evidence = None
        self.target_seen = asyncio.Event()
        self.document_id = self.frame_id = self.armed_model = self.wire_model = None
        self.wire_member = None
        self.target_payload = None
        self.target_id = self.config_id = None
        self.query_reason = None
        self.entry_tree, self.entry_expanded_through = None, 0
        nav = plan.request[NAVIGATION_KEY]
        binding = nav["binding"]
        self.probe_plan = {"origin": self.origin, "run": self.log.run, "documentPath": binding["documentPath"],
                           "route": binding["route"], "component": binding["component"], "queryText": binding["queryText"],
                           "menuSha256": nav["menu_sha256"], "member": plan.member, "sizes": plan.sizes,
                           "memberAnchorSha256": plan.member_anchor_sha256}
        self.auxiliary = platform.NATIVE_BACKGROUND_PATHS | platform.GATE_AUTH_PATHS | self.background_paths
        self.entry_path = urlsplit(plan.request["frame"]).path
        self.known_paths = (self.dataset_paths | frozenset(TARGET_CONFIG.values()) | {self.entry_path, SIDE_STATUS}
                            | HOME_PATHS | self.auxiliary)

    def check_control(self):
        if super().check_control():
            if not _held(self.engine.state, self.dataset):
                self.stop(REASON + "hold_changed", block=False)
            elif blocker := self.formal.dispatch_blocker():
                self.stop(blocker, block=False)
        return not self.closed

    def _budget_available(self):
        return self.reserved < self.max_requests

    def _serial_route(self, category):
        return True  # Every allowed route is serialized, including entry resources.

    @asynccontextmanager
    async def navigation(self, stage, request):
        async with super().navigation(stage, request):
            yield
            if stage == "leaf" and self._leaf_scope() and self._budget_available():
                # The first pause can arrive after the native click returns.
                # Leave only this leaf armed until its marked config starts.
                try:
                    await asyncio.wait_for(self.configuration_started.wait(), min(ACTION_WAIT, self.timeout))
                except TimeoutError:
                    pass

    async def open_entry(self, page, url):
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=self.timeout * 1000)
        except Exception:
            raise Fault(self.reason or REASON + "entry_unverified", "local", unsent=True) from None

    async def prepare_disclosure_entry(self, args):
        # Keep entry admission until the native tree can resolve the full leaf
        # chain. Expand via ElTree here because lazy ancestors can hide the leaf.
        # The leaf phase will recheck the live chain before clicking it.
        if not self.check_control():
            raise Fault(self.reason, "local", unsent=True)
        if not args or self.stage != "entry":
            self.entry_tree = {"ready": False, "reason": "disclosure_tree_path_mismatch"}
            return False
        try:
            async with asyncio.timeout(min(5, self.timeout)):
                result = await self.page.evaluate(OPEN_DISCLOSURE_JS, {
                    **args, "action": "prepare_entry", "waitMs": 0, "expandedThrough": self.entry_expanded_through})
        except TimeoutError:
            # An expansion might already have run. Do not retry it.
            self.entry_tree = {"ready": False, "reason": "probe_timeout"}
            raise Fault(MENU_TREE_NOT_READY, "local", unsent=True) from None
        result = result if isinstance(result, dict) else {}
        prepared = result.get("prepared") is True
        expanded = result.get("expandedThrough")
        if type(expanded) is int and self.entry_expanded_through < expanded < len(args["chain"]):
            self.entry_expanded_through = expanded
        problem = result.get("reason")
        reason = problem if isinstance(problem, str) and problem in OPEN_FAILURES else "disclosure_tree_node_missing"
        self.entry_tree = {**disclosure_facts(result), "ready": prepared, "reason": None if prepared else reason}
        if not self.check_control():
            raise Fault(self.reason, "local", unsent=True)
        return prepared

    def _receipt_path(self, url, category):
        parsed = urlsplit(url)
        if (f"{parsed.scheme}://{parsed.netloc}" == self.origin
                and (parsed.path in self.known_paths or parsed.path.lower() in ENTRY_CONFIG_NORMALIZED)):
            return parsed.path
        return _refused_path(url, self.origin)

    def record(self, event, **fields):
        if event in ("candidate_request_reserved", "candidate_navigation_request_not_sent"):
            method = fields.get("method")
            if method not in METHODS:
                fields["method"] = "other"
        return super().record(event, **fields)

    def _category_for(self, path, method, resource):
        if _route_key(path).startswith(ATTACHMENT_PREFIXES):
            return "attachment"
        return super()._category_for(path, method, resource)

    def observe_initiator(self, event):
        request = event.get("request", {})
        if (request.get("url") not in (self.origin + self.plan.configuration, self.origin + self.plan.request["path"])
                or request.get("method") != "POST" or event.get("frameId") != self.frame_id
                or event.get("type") not in ("XHR", "Fetch") or not event.get("requestId")):
            return
        if len(self.initiators) >= 2 * self.max_requests:
            self.trace_overflow = True
        else:
            initiator = event.get("initiator", {})
            stack = initiator.get("stack") if initiator.get("type") == "script" else None
            self.initiators[event.get("requestId")] = (event.get("frameId"), event.get("loaderId"),
                event.get("redirectResponse") is None and _marked(stack, self.directory_evidence_leaf_marker),
                event.get("redirectResponse") is None and _marked(stack, self.query_marker))
        self.initiators_changed.set()

    async def _initiator(self, event):
        key = event.get("networkId")
        if not key:
            return None
        try:
            async with asyncio.timeout(.35):
                while key not in self.initiators and not self.trace_overflow:
                    self.initiators_changed.clear()
                    await self.initiators_changed.wait()
        except TimeoutError:
            return None
        if not self.trace_overflow:
            observed = self.initiators.get(key)
            if observed is not None and observed[0] == event.get("frameId") and observed[1]:
                return observed

    async def document(self, frame):
        if (frame != self.page.main_frame or frame.is_detached()
                or [item for item in self.page.frames if not item.is_detached() and self.navigation_registration.same_route(
                    item.url, self.plan.request["frame"], self.origin)] != [frame]):
            return None
        async with asyncio.timeout(min(3, self.timeout)):
            node = (await self.session.send("Page.getFrameTree"))["frameTree"]["frame"]
        if self.navigation_registration.same_route(node["url"] + node.get("urlFragment", ""), self.plan.request["frame"], self.origin):
            return node["id"], node.get("loaderId")

    def _leaf_scope(self):
        leaf = self.disclosure_leaf
        return bool(self.stage == "leaf" and leaf is not None and leaf.clicking and leaf.request is self.navigation_request
                    and leaf.request[NAVIGATION_KEY] is self.plan.request[NAVIGATION_KEY])

    async def member_evidence_ready(self, frame):
        # At this point the native leaf initiated the configuration and its
        # response could initialize the model. Do not arm a target here.
        if self.query_reason:
            raise Fault(self.query_reason, "local", unsent=True)
        if not self._leaf_scope() or len(self.configurations) != 1:
            return False
        config, = self.configurations
        if "mount" not in config or not _completed(self.requests(), config["sequence"]):
            return False
        document = await self.document(frame)
        if not document or config["document_sha256"] != ownership.sha(canonical(document)):
            return False
        model = _model(await self.probe("ready", expected=config["mount"]), self.plan)
        return bool(model and self._leaf_scope() and await self.document(frame) == document)

    def _route_refusal(self, event, parsed, category, receipt):
        method, path = receipt["method"], parsed.path
        stage = self.stage
        resource = event["resourceType"].lower()
        xhr = resource in ("xhr", "fetch")
        exact = event["request"]["url"] == self.origin + path and not receipt["redirected"]
        if event.get("frameId") != self.frame_id:
            return REASON + "frame_unverified"
        if category == "target":
            if self.targets_sent or self.target_seen.is_set():
                return REASON + "target_limit"
            if (stage != QUERY or self.armed_model is None or path != self.plan.request["path"]
                    or not (exact and method == "POST" and xhr)):
                return REASON + "target_not_armed"
            return None
        if path == self.plan.configuration:
            if not (exact and method == "POST" and xhr and self._leaf_scope()):
                return REASON + "configuration_outside_leaf"
            return None
        if _route_key(path) in ENTRY_CONFIG_NORMALIZED:
            # Use the reviewed disclosure boot routes also during leaf navigation:
            # the native page may still be initializing when this stage starts.
            receipt.setdefault("stage", stage)
            if (stage in ("entry", "leaf") and stage == receipt["stage"]
                    and exact and path in ENTRY_CONFIG_PATHS and method == "POST" and xhr):
                return None
            return REASON + "route_outside_scope"
        if stage == "entry" and not receipt["redirected"] and (
                (path == self.entry_path and not parsed.query and method == "GET" and resource == "document")
                or (exact and path == SIDE_STATUS and method == "POST" and xhr)):
            return None
        if self._leaf_scope() and exact and path in HOME_PATHS and method in ("GET", "POST") and xhr:
            return None
        if (stage in ("entry", "leaf") and category == "static" and method in ("GET", "HEAD")
                and not receipt["redirected"] and resource in platform.GATE_STATIC_TYPES - {"document"} and STATIC_SUFFIX.search(path)):
            return None
        if (stage in ("entry", "leaf", QUERY) and exact and path in self.auxiliary and method in ("GET", "POST") and xhr):
            return None
        return REASON + "route_outside_scope"

    async def _request_proof_refusal(self, event, receipt):
        # A queued request cannot cross a stage or borrow a changed mount.
        parsed = urlsplit(event["request"]["url"])
        if reason := self._route_refusal(event, parsed, receipt["category"], receipt):
            return reason
        if receipt["category"] == "target":
            trace = await self._initiator(event)
            if not trace or not trace[3] or trace[:2] != self.document_id:
                return REASON + "target_initiator_unverified"
            self.target_seen.set()
            try:
                observed = _model(await self.probe("wire", expected=self.armed_model["mount"]), self.plan)
                if observed != self.armed_model or await self.document(self.page.main_frame) != self.document_id:
                    self.query_reason = REASON + "target_mount_changed"
                    return self.query_reason
                raw = _post_body(event["request"])
                body = _strict_json(raw)
                self.wire_model = ownership.sha(raw)
                if self.plan.member:
                    page = paging.get_path(body, "pageInfo.pageNum")
                    size = paging.get_path(body, "pageInfo.pageSize")
                    member = paging.get_path(body, "data.memberType")
                    member_sha = _scalar_digest(member) if type(member) is str else None
                    menu = paging.get_path(body, "data.menuId")
                    if (type(page) is not int or type(size) is not int or (page, size) != (1, self.armed_model["size"])
                            or member_sha != self.armed_model["member_type_sha256"]
                            or (menu is not None and (not _scalar_digest(menu) or type(menu) is not str
                                or ownership.sha(menu.encode()) != self.plan.request[NAVIGATION_KEY]["menu_sha256"]))):
                        raise ValueError()
                    self.wire_member = {"member_type_sha256": member_sha, "page": page, "size": size}
                elif (not isinstance(body, dict) or body.keys() != {"publicKey", "authKey"}
                      or not isinstance(body["publicKey"], str) or not body["publicKey"]
                      or not isinstance(body["authKey"], dict) or body["authKey"].keys() != {"sm2", "sm4"}
                      or any(not isinstance(v, str) or not v for v in body["authKey"].values())):
                    raise ValueError()
            except (KeyError, TypeError, ValueError, RecursionError):
                self.query_reason = REASON + "target_wire_model_unverified"
                return self.query_reason
            return None
        if parsed.path == self.plan.configuration:
            trace = await self._initiator(event)
            if trace and trace[2] and trace[:2] == await self.document(self.page.main_frame) and not self.trace_overflow:
                if self.configuration_started.is_set():
                    self.query_reason = REASON + "configuration_not_unique"
                    return self.query_reason
                return None
            return REASON + "configuration_initiator_unverified"

    def _route_reserved(self, event, receipt):
        key = event["requestId"]
        if receipt["category"] == "target":
            self.target_id = key
            self.target_evidence = {"sequence": receipt["sequence"], "request_body_sha256": self.wire_model,
                                    "model": dict(self.armed_model), "configuration_sequence": self.configurations[0]["sequence"],
                                    "document_sha256": self.configurations[0]["document_sha256"]}
            if self.wire_member is not None:
                self.target_evidence["wire_member"] = self.wire_member
        elif (event["request"]["url"] == self.origin + self.plan.configuration
              and event["request"]["method"] == "POST"):
            self.config_id = key
            document = self.initiators[event["networkId"]][:2]
            self.configurations.append({"sequence": receipt["sequence"], "document_sha256": ownership.sha(canonical(document))})
            self.configuration_started.set()

    def _redirect_refusal(self, event, location, *, refusal=None):
        return super()._redirect_refusal(event, location, refusal=REASON + "redirect_refused")

    def _original(self, event, path, media, payload, item):
        try:
            value = _strict_json(payload)
        except (ValueError, RecursionError):
            if protection := self._body_protection(event, "target", path, media, payload):
                self.stop(protection, source="request_handler")
                return None, self.reason
            return None, REASON + "response_json_invalid"
        status = event["responseStatusCode"]
        fault = classify_envelope(value, status)
        protection = _text_protection(platform.message_text(value))
        if fault:
            protection = protection or {"auth": "observation_business_unauthenticated",
                "permission": "observation_business_denied", "rate_limit": "observation_rate_limited"}.get(fault.category)
        if platform.business_status(value) == "412" or (fault and fault.business_status == "412"):
            protection = "observation_business_protection"
        if protection:
            self.stop(protection, source="request_handler")
            return None, self.reason
        if (status != 200 or media == "text/html" or fault or type(value) is not dict
                or value.keys() != {"status", "message", "data"} or type(value["status"]) is not int
                or value["status"] != 0 or type(value["message"]) is not str):
            return None, REASON + "response_envelope_unverified"
        try:
            reject_secrets(value)
        except (ValueError, RecursionError):
            return None, REASON + "response_fields_forbidden"
        digest = ownership.sha(payload)
        try:
            save_bytes(self.root / (digest + ".json"), payload)
        except OSError:
            self.stop("observation_evidence_write_failed", source="request_handler")
            return None, self.reason
        item.update(sha256=digest, bytes=len(payload), original=(self.root / (digest + ".json")).relative_to(self.instance).as_posix(),
                    http_status=status, business_status=value["status"])
        return value, None

    async def _configuration_body(self, event, path, media, payload):
        if event["requestId"] != self.config_id:
            return None
        item, = self.configurations
        if len(payload) > CONFIG_MAX_BYTES:
            if self.member_evidence_anchor:
                self.query_reason = REASON + "configuration_too_large"
            return REASON + "configuration_too_large"
        value, reason = self._original(event, path, media, payload, item)
        if reason:
            if self.member_evidence_anchor:
                self.query_reason = reason
            return reason
        rows = value["data"]
        if (not isinstance(rows, list) or len(rows) > 100 or any(not isinstance(row, dict) for row in rows)):
            if self.member_evidence_anchor:
                self.query_reason = REASON + "configuration_array_unverified"
            return REASON + "configuration_array_unverified"
        candidates = [{"index": index, "guid_sha256": _scalar_digest(row.get("guid")),
                       **({"member_type_sha256": _scalar_digest(row.get("memberType"))} if self.plan.member else {})}
                      for index, row in enumerate(rows)]
        if self.member_evidence_anchor:
            if (len(candidates) != 1 or candidates[0]["member_type_sha256"] != self.member_evidence_anchor
                    or self.member_evidence_anchor in self.plan.foreign_columns):
                item.update(rows=len(rows), candidates=candidates)
                self.query_reason = REASON + "member_configuration_unverified"
                return self.query_reason
        if any(not row["guid_sha256"] for row in candidates):
            if self.member_evidence_anchor:
                self.query_reason = REASON + "configuration_guid_unverified"
            return REASON + "configuration_guid_unverified"
        item.update(rows=len(rows), candidates=candidates)
        # Pin the native owner before delivering this response to the page.
        # A replacement view with the same menu and frame is still a new mount.
        mount = await self.probe("configuration")
        if not isinstance(mount, str) or not MOUNT.fullmatch(mount) or not self._leaf_scope():
            if self.member_evidence_anchor:
                self.query_reason = REASON + "configuration_mount_unverified"
            return REASON + "configuration_mount_unverified"
        item["mount"] = mount
        return None

    def _attachment_response(self, event, media, payload):
        # The shared inspector's single target response hook; only this run's
        # explicitly armed directory target can get here.
        if event["requestId"] != self.target_id:
            return REASON + "target_untracked"
        self.target_payload, reason = self._original(event, self.plan.request["path"], media, payload, self.target_evidence)
        return reason

    async def probe(self, phase, *, expected=None):
        try:
            async with asyncio.timeout(min(5, self.timeout)):
                return await self.page.main_frame.evaluate(PROBE, {"phase": phase, "plan": self.probe_plan,
                                                                   "expected": expected, "marker": self.query_marker})
        except Exception:
            return None

    @asynccontextmanager
    async def page_boundary(self):
        # A page CDP session cannot intercept the first navigation of a new
        # tab (including noopener). Keep a context backstop for other targets.
        context = self.page.context
        existing = set(context.pages) - {self.page}

        async def owned_page_only(route):
            request = route.request
            try:
                frame = request.frame
            except Exception:
                frame = None
            if frame and (frame == self.page.main_frame or frame.page in existing):
                return await route.continue_()
            self.sequence += 1
            try:
                self.record("candidate_navigation_request_not_sent", sequence=self.sequence, category="navigation",
                            method=request.method, path=self._receipt_path(request.url, "navigation"),
                            redirected=request.redirected_from is not None, reason=REASON + "frame_unverified")
            finally:
                await self._abort_route(route)

        context.on("page", self._popup)
        try:
            await context.route("**/*", owned_page_only)
            try:
                yield
            finally:
                try:
                    await context.unroute("**/*", owned_page_only)
                except Exception as error:
                    if self.pending or any(row["outcome"] in ("reserved", "unknown") for row in self.requests()):
                        self.stop("sampling_browser_guard_failed", source="browser_guard")
                    self.record("candidate_navigation_guard_cleanup_error", phase="context_route", error_type=type(error).__name__)
        finally:
            context.remove_listener("page", self._popup)

    @asynccontextmanager
    async def trace(self):
        self.session.on("Network.requestWillBeSent", self.observe_initiator)
        try:
            await self.session.send("Network.enable")
            await self.session.send("Network.setCacheDisabled", {"cacheDisabled": True})
            await self.session.send("Debugger.enable")
            await self.session.send("Debugger.setSkipAllPauses", {"skip": True})
            await self.session.send("Debugger.setAsyncCallStackDepth", {"maxDepth": 12})
            self.frame_id = (await self.session.send("Page.getFrameTree"))["frameTree"]["frame"]["id"]
            yield
        finally:
            self.session.remove_listener("Network.requestWillBeSent", self.observe_initiator)

    def _popup(self, _):
        self.stop("observation_new_page_attempted")


def _model(value, plan, *, after=False):
    keys = {"mount", "model_sha256", "member_type_sha256", "page", "size"}
    if after:
        keys.add("empty_ui")
    if (type(value) is not dict or value.keys() != keys or not isinstance(value["mount"], str)
            or not MOUNT.fullmatch(value["mount"]) or value["model_sha256"] != (plan.member_anchor_sha256 or plan.model_sha256)
            or type(value["page"]) is not int or value["page"] != 1 or type(value["size"]) is not int
            or value["size"] not in plan.sizes
            or (plan.member_anchor_sha256 and value["member_type_sha256"] != plan.member_anchor_sha256)
            or (not ownership.is_digest(value["member_type_sha256"]) if plan.member else value["member_type_sha256"] is not None)):
        return None
    if after and (ui := value["empty_ui"]) is not None and (
            type(ui) is not dict or ui.keys() != {"marker_sha256", "total"} or not ownership.is_digest(ui["marker_sha256"])
            or type(ui["total"]) is not int or ui["total"] != 0):
        return None
    return value


def _completed(rows, sequence):
    return any(row["sequence"] == sequence and row["request_number"] is not None and row["outcome"] == "finished"
               and row["reason"] is None and row["http_status"] == 200 and row["ended_at"] is not None for row in rows)


def _column_matches(plan, config, target, envelope, after):
    data = envelope["data"]
    page, size, total, rows = (data.get("pageNum"), data.get("pageSize"), data.get("total"), data.get("list")) if isinstance(data, dict) else (
        None, None, None, None)
    def count(n):
        return type(n) is int and 0 <= n < 2**53

    target.update(source_page=page if count(page) else None, source_size=size if count(size) else None,
                  source_total=total if count(total) else None, data_null=data is None)
    candidates = config["candidates"]
    if data is not None and (type(data) is not dict or not all(map(count, (page, size, total)))
            or (page, size) != (1, target["model"]["size"])
            or "list" not in data or (rows is not None and type(rows) is not list) or len(rows or []) != min(size, total)):
        return "pending", REASON + "target_page_unverified"

    if total in (None, 0):
        target["rows"] = 0
        ui = after["empty_ui"]
        if ui is None:
            return "pending", REASON + "empty_ui_unverified"
        target["empty_ui"] = {**ui, "page": after["page"], "size": after["size"], "mount": after["mount"],
                              "target_sha256": target["sha256"], "configuration_sha256": config["sha256"]}
        target["empty_basis"] = "ui_total_zero_source_total_absent" if data is None else "wire_and_ui_total_zero"
        if plan.member:
            return "empty_observed", REASON + "member_row_anchor_unverified"
        if plan.column_sha256:
            matches = [entry for entry in candidates if entry["guid_sha256"] == plan.column_sha256]
        else:
            matches = candidates if len(candidates) == 1 else []
        if matches and (len(matches) != 1 or matches[0]["guid_sha256"] in plan.foreign_columns):
            return "pending", REASON + "configuration_column_unverified"
        if len(matches) != 1 and (candidates or plan.column_sha256):
            return "pending", REASON + "configuration_column_unverified"
        config["match"] = matches[0] if matches else None
        return ("empty_observed", REASON + "source_total_absent") if data is None else ("empty_proved", None)

    if any(type(row) is not dict for row in rows):
        return "pending", REASON + "target_rows_unverified"
    row_indexes = {}
    for index, row in enumerate(rows):
        digest = _scalar_digest(row.get(plan.row_field))
        row_indexes.setdefault(digest, []).append(index)
    target.update(rows=len(rows), row_field=plan.row_field,
                  row_values=[{"sha256": digest, "indexes": indexes, "other_datasets": plan.foreign_columns.get(digest, [])}
                              for digest, indexes in row_indexes.items()])
    if len(row_indexes) != 1 or None in row_indexes:
        return "pending", REASON + "row_column_mismatch"
    column, = row_indexes
    match_key = "member_type_sha256" if plan.member else "guid_sha256"
    matches = [entry for entry in candidates if entry[match_key] == column]
    if (len(matches) != 1 or column in plan.foreign_columns or (plan.column_sha256 and plan.column_sha256 != column)
            or (plan.member and column != target["model"]["member_type_sha256"])):
        return "pending", REASON + "row_column_mismatch"
    config["match"] = matches[0]
    target["rows_matching_configuration"] = len(rows)
    return ("member_anchor_candidate" if plan.member else "rows_bound"), None


async def _query_once(gate):
    request = dict(gate.plan.request)
    frame = await gate.navigation_registration.select_frame(gate.page, gate.engine.province, gate)(request)
    document = await gate.document(frame) if frame is not None else None
    if not document or not gate.last_disclosure_leaf or not gate.last_disclosure_leaf.clicking:
        return "pending", REASON + "fresh_leaf_required"
    await gate.wait_idle()
    if gate.query_reason:
        return "pending", gate.query_reason
    configs = gate.configurations
    if (len(configs) != 1 or "mount" not in configs[0] or configs[0]["document_sha256"] != ownership.sha(canonical(document))
            or not _completed(gate.requests(), configs[0]["sequence"])):
        return "pending", REASON + "configuration_unverified"
    config = configs[0]
    if gate.plan.column_sha256:
        field = "member_type_sha256" if gate.plan.member else "guid_sha256"
        matches = [candidate for candidate in config["candidates"] if candidate[field] == gate.plan.column_sha256]
        if len(matches) != 1 or gate.plan.column_sha256 in gate.plan.foreign_columns:
            return "pending", REASON + "configuration_column_unverified"
        config["match"] = matches[0]
    model = None
    deadline = gate.clock() + min(ACTION_WAIT, gate.timeout)
    while not gate.query_reason and gate.check_control() and gate.clock() < deadline and await gate.document(frame) == document:
        model = _model(await gate.probe("ready", expected=config["mount"]), gate.plan)
        if model is not None:
            break
        await asyncio.sleep(.15)
    if model is None or gate.query_reason:
        return "pending", gate.query_reason or REASON + "mount_or_model_unverified"
    if gate.plan.member:
        matches = [candidate for candidate in config["candidates"] if candidate["member_type_sha256"] == model["member_type_sha256"]]
        if (len(matches) != 1 or model["member_type_sha256"] in gate.plan.foreign_columns
                or (gate.plan.column_sha256 and model["member_type_sha256"] != gate.plan.column_sha256)):
            return "pending", REASON + "member_configuration_unverified"
        config["match"] = matches[0]
    gate.document_id, gate.armed_model = document, model
    if not gate._budget_available():
        return "pending", LIMIT
    await _alarm(gate.page, gate.engine.province, gate)
    if not gate.check_control():
        return "pending", gate.reason

    # The navigator disarms its popup guard after menu selection; keep the
    # same protection over the one native query and the settled read.
    await frame.evaluate(ARM_JS)
    try:
        async with gate.navigation(QUERY, request):
            if await gate.probe("click", expected=model["mount"]) is not True:
                return "pending", REASON + "query_control_unverified"
            try:
                async with asyncio.timeout(min(ACTION_WAIT, gate.timeout)):
                    await gate.target_seen.wait()
            except TimeoutError:
                return "pending", REASON + "native_target_unobserved"
        await _alarm(gate.page, gate.engine.province, gate)
        target = gate.target_evidence
        if gate.query_reason or not (target and gate.target_payload and _completed(gate.requests(), target["sequence"])):
            return "pending", gate.query_reason or REASON + "target_unverified"
        deadline = gate.clock() + min(gate.timeout, 5)
        sequence, quiet_since = gate.sequence, gate.clock()
        while not gate.query_reason and gate.check_control() and gate.clock() < deadline:
            await asyncio.sleep(.15)
            await gate.wait_idle()
            if sequence != gate.sequence:
                sequence, quiet_since = gate.sequence, gate.clock()
            if gate.clock() - quiet_since < QUIET:
                continue
            after = _model(await gate.probe("after", expected=model["mount"]), gate.plan, after=True)
            if (after is None or {key: after[key] for key in model} != model or await gate.document(frame) != document
                    or gate.sequence != sequence or gate.pending):
                continue
            outcome, reason = _column_matches(gate.plan, config, target, gate.target_payload, after)
            if reason != REASON + "empty_ui_unverified":
                return outcome, reason
        return "pending", gate.reason or gate.query_reason or REASON + "same_mount_or_empty_ui_unverified"
    finally:
        if not gate.page.is_closed():
            await frame.evaluate(DISARM_JS)


async def _inspect(engine, formal, log, plan, max_requests, paths, root, attach, stopped, require_ready_portal):
    base = {"outcome": "pending", "targets_sent": 0, "requests_reserved": 0, "requests": [],
            "entry_menu_tree": None, "initialization_refusals": [], "configuration": [], "target": None, "block": None}
    try:
        driver, page = await _attach_or_stop(attach, engine.province, stopped)
    except Exception as error:
        reason = PORTAL_NOT_READY if (require_ready_portal and isinstance(error, AttachError)
                    and str(error) in ("site_page_missing", "site_page_not_unique")) else REASON + "attach_failed"
        return {**base, "reason": reason, "block": engine.state.blocked()}
    if driver is None:
        return {**base, "reason": "production_interrupted"}
    try:
        gate = EvidenceGate(page, engine, log, stopped, max_requests=max_requests, dataset_paths=paths,
                            background_paths=_background_paths(engine.province), telemetry_paths=_telemetry_paths(engine.province),
                            require_ready_portal=require_ready_portal, plan=plan, formal=formal, root=root)
        if any(other != page and not other.is_closed() and other.url.startswith(gate.origin + "/")
               for other in page.context.pages):
            return {**base, "reason": REASON + "site_page_not_unique"}
        outcome, reason = "pending", None
        watcher = None
        try:
            async with gate.page_boundary(), gate.armed(), gate.trace():
                try:
                    if require_ready_portal and not (gate.check_control() and await _portal_ready(gate, [plan])):
                        reason = gate.reason or PORTAL_NOT_READY
                    else:
                        watcher = asyncio.create_task(_monitor(gate))
                        delay = pacing_wait(formal, engine.policy)
                        if delay > 0:
                            await _unless_stopped(gate, asyncio.sleep(delay), delay + gate.timeout)
                        outcome, reason = await _unless_stopped(gate, _query_once(gate),
                            gate.timeout * (gate.navigation_registration.navigation_stages + 4) + gate.interval * max_requests)
                finally:
                    # Keep the Fetch guard refusing new requests while the
                    # admitted response and the temporary DOM marker drain.
                    gate.closed = True
                    if watcher is not None:
                        await _cancel(watcher)
                    await gate.wait_idle()
                    if not page.is_closed() and gate.configurations:
                        await gate.probe("cleanup")
        except Fault as fault:
            reason = MENU_TREE_NOT_READY if fault.code == "heilongjiang_entry_menu_not_ready" else fault.code
            if reason == MENU_TREE_NOT_READY and gate.entry_tree is None:
                gate.entry_tree = {"ready": False, "reason": fault.code}
        except Exception:
            gate.stop("sampling_browser_guard_failed", source="browser_guard")
        rows = gate.requests()
        if gate.blocked or gate.closed and gate.reason:
            outcome, reason = "pending", gate.reason or reason
        return {**base, "outcome": outcome, "reason": reason, "requests_reserved": gate.reserved,
                "targets_sent": gate.targets_sent, "requests": rows, "entry_menu_tree": gate.entry_tree,
                "initialization_refusals": [{key: row[key] for key in ("sequence", "path", "method", "stage", "at", "reason")}
                    for row in rows if row["outcome"] == "not_sent" and _route_key(row["path"]) in ENTRY_CONFIG_NORMALIZED],
                "configuration": gate.configurations,
                "target": gate.target_evidence, "navigation": gate.last_disclosure_leaf.diagnostic() if gate.last_disclosure_leaf else None,
                "block": engine.state.blocked()}
    finally:
        await driver.stop()


def _prior_inspection(root, formal, interval):
    # A nonterminal candidate wire row must never be treated as permission to
    # replay on a second run. A later approval can authorize another completed
    # observation; it cannot implicitly settle an interrupted one.
    latest = 0.0
    for path in root.glob("*/routes.sqlite3"):
        if path.resolve() != path or not path.is_file():
            raise ValueError(REASON + "prior_ledger_unverified")
        with closing(Ledger(path, read_only=True)) as ledger:
            if (not ledger._table_exists("production_candidate_runs") or ledger.db.execute(
                    "SELECT 1 FROM production_candidate_runs WHERE finished_at IS NULL").fetchone()):
                raise ValueError(REASON + "prior_run_unsettled")
            for row in ledger.db.execute("SELECT outcome,ended_at FROM production_candidate_navigation_requests WHERE request_number IS NOT NULL"):
                if row["outcome"] not in ("finished", "response_headers", "stopped") or not row["ended_at"]:
                    raise ValueError(REASON + "prior_run_unsettled")
                latest = max(latest, datetime.fromisoformat(row["ended_at"]).timestamp())
    return max(0, latest + interval - formal.clock())


async def run_directory_evidence(province, rules, names, max_requests, approval, *, attach, stopped, require_ready_portal):
    if max_requests > MAX_ROUTES:
        raise ValueError(REASON + "budget_above_150")
    if len(names) != 1 or not isinstance(names[0], str) or not names[0].isidentifier():
        raise ValueError(REASON + "one_dataset_required")
    instance = province.instance().resolve()
    path = instance / "ledger.sqlite3"
    if not path.is_file() or path.is_symlink():
        raise ValueError("production_handoff_required")
    validate_ledger_path(path)
    with province_owner(province.id, create=False), _stopped_worker(instance), _unchanged_ledger(path) as formal:
        handoff = ensure_receipt(formal, province)
        state = StateStore(instance / "state")
        ensure_unblocked(instance)
        if state.control().get("stop_all"):
            raise ValueError("stop_all_requested")
        if formal.unsettled() or pending_requests(formal):
            raise ValueError("production_unsettled_requires_review")
        if blocker := formal.dispatch_blocker():
            raise ValueError(blocker)
        specs = province.datasets()
        plan = plan_directory_evidence(rules, specs, names[0], handoff, formal, state)
        paths = frozenset(spec.request["path"] for spec in specs.values() if spec.request.get("path"))
        root = instance / "evidence" / "directory_inspections"
        if root.resolve() != root:
            raise ValueError(REASON + "evidence_directory_invalid")
        delay = _prior_inspection(root, formal, province.policy.response_interval_seconds)
        if delay:
            try:
                await asyncio.wait_for(stopped.wait(), delay)
            except TimeoutError:
                pass
        if stopped.is_set():
            raise ValueError("production_interrupted")
        run = uuid4().hex
        root /= run
        receipt = {"mode": MODE, "at": now_iso(), "province": province.id, "account_alias": handoff["account_alias"],
                   "run": run, "handoff_receipt_sha256": handoff["receipt_sha256"], "approval": approval,
                   "max_requests": max_requests, "require_ready_portal": require_ready_portal, "targets": [plan.receipt()]}
        raw = canonical(receipt)
        digest = ownership.sha(raw)
        root.mkdir(parents=True, mode=0o700, exist_ok=False)
        save_bytes(root / "intent.json", raw)
        db_path = root / "routes.sqlite3"
        db_path.touch(mode=0o600, exist_ok=False)
        log = EvidenceLog(root / "events.jsonl")
        log.run = run
        with closing(Ledger(db_path)) as ledger:
            initialize_accounting(ledger)
            ledger.db.execute(SCHEMA)
            ledger._write("INSERT INTO production_candidate_runs(run,receipt_json,receipt_sha256) VALUES(?,?,?)",
                          (run, raw.decode(), digest))
            engine = SimpleNamespace(province=province, instance=instance, state=state, ledger=ledger,
                                     policy=province.policy, clock=ledger.clock)
            # Create the route table before attaching, even for an empty or
            # refused run, so audit can distinguish zero routes from a lost log.
            ledger.db.execute(REQUESTS)
            result = await _inspect(engine, formal, log, plan, max_requests, paths, root, attach, stopped, require_ready_portal)
            report = {"mode": MODE, "run": run, "receipt_sha256": digest, "max_requests": max_requests,
                      "started_at": receipt["at"], "finished_at": now_iso(),
                      "receipt": (root / "receipt.json").relative_to(instance).as_posix(),
                      "menu": plan.receipt(), **result}
            content = canonical(report)
            save_bytes(root / "receipt.json", content)
            ledger._write("UPDATE production_candidate_runs SET finished_at=?,result_json=? WHERE run=?",
                          (ledger.clock(), content.decode(), run))
        return {**report, "result_sha256": ownership.sha(content)}


def retained_rows_bound(instance, plan, handoff, run, result_sha256):
    """Verify an existing local candidate receipt, route journal and both bodies."""
    invalid = REASON + "rows_bound_receipt_unverified"
    root = instance / "evidence" / "directory_inspections" / run

    def read(path, limit):
        if path.resolve() != path or not path.is_file():
            raise ValueError(invalid)
        with path.open("rb") as stream:
            raw = stream.read(limit + 1)
        if len(raw) > limit:
            raise ValueError(invalid)
        return raw

    def original(item, limit):
        digest = item["sha256"]
        if not ownership.is_digest(digest):
            raise ValueError(invalid)
        path = root / (digest + ".json")
        raw = read(path, limit)
        if (item["original"], item["bytes"], item["http_status"], item["business_status"], ownership.sha(raw)) != (
                path.relative_to(instance).as_posix(), len(raw), 200, 0, digest):
            raise ValueError(invalid)
        body = _strict_json(raw)
        if (body.keys() != {"status", "message", "data"} or type(body["status"]) is not int or body["status"] != 0
                or not isinstance(body["message"], str) or classify_envelope(body, 200) or _text_protection(body["message"])):
            raise ValueError(invalid)
        reject_secrets(body)
        return body

    try:
        from .browser.transport import MAX_RESPONSE_BYTES

        if not MOUNT.fullmatch(run) or not ownership.is_digest(result_sha256) or plan.member or not plan.column_sha256:
            raise ValueError(invalid)
        intent_raw = read(root / "intent.json", CONFIG_MAX_BYTES)
        result_path = root / "receipt.json"
        result_raw = read(result_path, CONFIG_MAX_BYTES)
        if ownership.sha(result_raw) != result_sha256:
            raise ValueError(invalid)
        intent, report = _strict_json(intent_raw), _strict_json(result_raw)
        menu = json.loads(canonical(plan.receipt()))
        budget = intent["max_requests"]
        if ((intent["mode"], intent["run"], intent["province"], intent["account_alias"], intent["handoff_receipt_sha256"],
             intent["targets"]) != (MODE, run, handoff["province"], handoff["account_alias"], handoff["receipt_sha256"], [menu])
                or not isinstance(intent["approval"], str) or not intent["approval"].strip()
                or type(budget) is not int or not 1 <= budget <= MAX_ROUTES
                or (report["mode"], report["run"], report["receipt_sha256"], report["receipt"], report["menu"],
                    report["max_requests"], report["outcome"], report["reason"], report["targets_sent"], report["block"]) !=
                (MODE, run, ownership.sha(intent_raw), result_path.relative_to(instance).as_posix(), menu,
                 budget, "rows_bound", None, 1, None)
                or intent["at"] != report["started_at"] or report["navigation"]["disclosure_tree_node_found"] is not True):
            raise ValueError(invalid)
        started = datetime.fromisoformat(report["started_at"])
        finished = datetime.fromisoformat(report["finished_at"])
        if started.tzinfo is None or finished.tzinfo is None or finished < started:
            raise ValueError(invalid)
        db_path = root / "routes.sqlite3"
        if db_path.resolve() != db_path or not db_path.is_file():
            raise ValueError(invalid)
        with _unchanged_ledger(db_path) as log:
            row = log.db.execute("SELECT * FROM production_candidate_runs WHERE run=?", (run,)).fetchone()
            if (row is None or not started.timestamp() <= row["finished_at"] < finished.timestamp() + 1
                    or (row["receipt_json"].encode(), row["result_json"].encode(),
                    row["receipt_sha256"]) != (intent_raw, result_raw, report["receipt_sha256"])):
                raise ValueError(invalid)
            routes = [dict(row) for row in log.db.execute(
                "SELECT sequence,request_number,dataset,stage,category,method,path,at,ended_at,redirected,outcome,reason,http_status "
                "FROM production_candidate_navigation_requests WHERE run=? ORDER BY sequence", (run,))]
        charged = [row for row in routes if row["request_number"] is not None]
        config, = report["configuration"]
        target = report["target"]
        if (routes != report["requests"] or len(charged) != report["requests_reserved"] or len(charged) > budget
                or sorted(row["request_number"] for row in charged) != list(range(1, len(charged) + 1))
                or any(row["ended_at"] is None or row["outcome"] not in ("finished", "response_headers") for row in charged)):
            raise ValueError(invalid)
        bounds = []
        for item, path, category, stage in ((config, plan.configuration, "configuration", "leaf"),
                                           (target, plan.request["path"], "target", QUERY)):
            route, = [row for row in charged if row["path"] == path or (category == "target" and row["category"] == "target")]
            expected_route = (item["sequence"], plan.dataset, "POST", path, category, stage, 0)
            if (route["sequence"], route["dataset"], route["method"], route["path"], route["category"],
                    route["stage"], route["redirected"]) != expected_route or not _completed([route], item["sequence"]):
                raise ValueError(invalid)
            bounds.extend(datetime.fromisoformat(route[key]) for key in ("at", "ended_at"))
        times = [started, *bounds]
        if any(value.tzinfo is None for value in times) or times != sorted(times) or (bounds[-1] - finished).total_seconds() >= 1:
            raise ValueError(invalid)
        model = _model(target["model"], plan)
        if (model is None or model["mount"] != config["mount"] or not ownership.is_digest(target["request_body_sha256"])
                or not ownership.is_digest(config["document_sha256"]) or target["document_sha256"] != config["document_sha256"]
                or target["configuration_sequence"] != config["sequence"] or config["sequence"] >= target["sequence"]):
            raise ValueError(invalid)
        rows = original(config, CONFIG_MAX_BYTES)["data"]
        if not isinstance(rows, list) or not 1 <= len(rows) <= 100 or any(not isinstance(row, dict) for row in rows):
            raise ValueError(invalid)
        candidates = [{"index": index, "guid_sha256": _scalar_digest(row.get("guid"))} for index, row in enumerate(rows)]
        if any(entry["guid_sha256"] is None for entry in candidates) or (config["rows"], config["candidates"]) != (len(rows), candidates):
            raise ValueError(invalid)
        config_copy, target_copy = dict(config), dict(target)
        outcome, reason = _column_matches(plan, config_copy, target_copy, original(target, MAX_RESPONSE_BYTES), {"empty_ui": None})
        if (outcome, reason, config_copy, target_copy) != ("rows_bound", None, config, target):
            raise ValueError(invalid)
        return {"run": run, "result_sha256": result_sha256, "configuration_sha256": config["sha256"],
                "target_sha256": target["sha256"], "observed_rows": target["rows"], "observed_total": target["source_total"],
                "started_at": report["started_at"], "target_at": bounds[2].isoformat(), "finished_at": report["finished_at"]}
    except (AttributeError, KeyError, TypeError, ValueError, OSError, OverflowError, RuntimeError, sqlite3.Error):
        raise ValueError(invalid) from None
