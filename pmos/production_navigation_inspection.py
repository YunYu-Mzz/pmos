"""Inspect reviewed report mounts and retain bounded attachment query evidence."""
from __future__ import annotations

import asyncio
import base64
from contextlib import asynccontextmanager
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import sqlite3
from urllib.parse import unquote, urljoin, urlsplit

from . import directory_scan, paging, platform, production_attachment_writes as attachment_writes, production_ownership
from .browser.attach import AttachError
from .browser.disclosure_navigation import LEAF_FAILURES
from .browser.navigation_inspection import inspection_expression
from .browser.observation import save_bytes, timestamp
from .browser.transport import MAX_RESPONSE_BYTES
from .contracts import ParsedArtifact, canonical
from .faults import Fault
from .production_accounting import pacing_wait
from .production_attachment_inspection import AttachmentFileInspection, PATH_PATTERN, REASON as FILE_REASON, STAGE as FILE_STAGE
from .production_candidates import INSPECT_NAVIGATION, LIMIT, CandidateGate
from .province_registry import NAVIGATION_KEY
from .recon import _alarm
from .sampling import _attach_or_stop, _cancel
from .validate import classify_envelope

MOUNT = re.compile(r"[0-9a-f]{32}")
DIGEST = re.compile(r"[0-9a-f]{64}")
FIELD = re.compile(r"\$(data|props)(\.[A-Za-z_][A-Za-z0-9_]*){1,8}")
SCALAR = {"string", "empty", "number", "boolean", "null"}
UNAVAILABLE = {"missing", "array", "object", "number", "string"}
REDIRECTS = (301, 302, 303, 307, 308)
PROTECTED_HTTP = (401, 403, 412, 429)
BUSINESS_PROTECTION = {"auth": "observation_business_unauthenticated", "rate_limit": "observation_rate_limited",
                       "permission": "observation_business_denied"}
PORTAL_NOT_READY = "candidate_navigation_portal_not_ready"
MENU_NOT_READY = "candidate_navigation_menu_not_ready"
FRAME_NOT_UNIQUE = "candidate_navigation_frame_not_unique"
COMPONENT_NOT_UNIQUE = "candidate_navigation_component_not_unique"
FIRST_READ_FAILED = "candidate_navigation_first_read_failed"
FIRST_READ_MISSING = "candidate_navigation_first_read_missing"
STABLE_READ_FAILED = "candidate_navigation_stable_read_failed"
STABLE_READ_MISSING = "candidate_navigation_stable_read_missing"
STABLE_READ_TIMEOUT = "candidate_navigation_stable_read_timeout"
MOUNT_CHANGED = "candidate_navigation_mount_changed"
MOUNT_REUSED = "candidate_navigation_mount_reused"
READ_INVALID = "candidate_navigation_inspection_read_invalid"
INSPECTION_TIMEOUT = "candidate_navigation_inspection_timeout"
ATTACHMENT_QUERY = "candidate_attachment_query_"
ATTACHMENT_CLICK = "attachment_query"
ATTACHMENT_AUTO = "attachment_auto"
PHASE_FAILURE = {"baseline": FIRST_READ_FAILED, "navigation": MENU_NOT_READY,
                 "first": FIRST_READ_FAILED, "stable": STABLE_READ_FAILED,
                 ATTACHMENT_CLICK: ATTACHMENT_QUERY + "click_failed",
                 FILE_STAGE: FILE_REASON + "inspection_failed",
                 "attachments": "candidate_navigation_attachment_read_failed"}
READ_STATUS = {"component_not_unique": COMPONENT_NOT_UNIQUE, "mount_changed": MOUNT_CHANGED,
               "not_settled": STABLE_READ_TIMEOUT, "read_unavailable": None}
ATTACHMENT_STATUS = {"view_unconfirmed", "query_unverified", "table_unconfirmed", "rows_unavailable", "row_ownership_unconfirmed"}
ATTACHMENT_ROW_STATUS = {"inspected", "row_unavailable", "references_unavailable", "controls_unconfirmed", "no_controls"}
CONTROL_NAME = re.compile(r"[^\x00-\x1f\x7f\ud800-\udfff]{1,80}")
CONTROL_KEYS = {"element_type", "anchor_has_href", "same_origin", "path", "query_names", "data_attributes",
                "target", "target_blank", "download", "has_click_handler", "vue_method", "href_kind", "pdf_path",
                "expected_behavior", "query_id_matches", "data_id_matches", "path_id_matches"}
CONTROL_TARGETS = (None, "", "_self", "_blank", "_parent", "_top", "_unfencedtop", ":named")
CONTROL_BEHAVIORS = {"direct_download", "new_tab", "named_window", "popup", "blob", "detail_page", "navigation",
                     "handler_unresolved", "unknown"}
ATTACHMENT_PATH = "/px-settlement-infpubmeex/fileService/download"
REQUESTS = """
CREATE TABLE IF NOT EXISTS production_candidate_navigation_requests(
    run TEXT NOT NULL REFERENCES production_candidate_runs(run), sequence INTEGER NOT NULL,
    request_number INTEGER, dataset TEXT, stage TEXT, category TEXT NOT NULL,
    method TEXT NOT NULL, path TEXT NOT NULL, at TEXT NOT NULL, ended_at TEXT,
    redirected INTEGER NOT NULL, outcome TEXT NOT NULL, reason TEXT, http_status INTEGER,
    PRIMARY KEY(run, sequence), UNIQUE(run, request_number))
"""


@dataclass(frozen=True)
class AttachmentPlan:
    controls: dict
    proof: production_ownership.Rule
    rows_path: str
    download_path: str | None
    click_row: int | None = None
    preopen_writes: bool = False


@dataclass(frozen=True)
class MenuPlan:
    dataset: str
    spec_sha256: str
    request: dict
    attachments: AttachmentPlan | None = None

    def receipt(self):
        navigation = self.request[NAVIGATION_KEY]
        receipt = {"dataset": self.dataset, "spec_sha256": self.spec_sha256,
                   "menu_sha256": navigation["menu_sha256"], "menu_path": navigation["path"]}
        if self.attachments:
            receipt.update(attachment_rows=self.attachments.controls["positions"],
                           attachment_query={"method": "POST", "path": self.attachments.proof.path, "limit": 1})
            if self.attachments.click_row is not None:
                receipt["attachment_file"] = {"row": self.attachments.click_row, "click_limit": 1, "file_limit": 1, "hop_limit": 2}
                if self.attachments.preopen_writes:
                    receipt["attachment_file"]["preopen_writes"] = {
                        "approval_ref": attachment_writes.APPROVAL_REF,
                        "routes": [{"method": "POST", "path": path, "limit": 1} for path in attachment_writes.PATHS]}
        return receipt


def _route_key(path):
    return "/".join(part.split(";", 1)[0] for part in unquote(path).split("/")).rstrip("/").lower()


def _attachment_plan(rules, specs, spec, navigation, positions, click_row, *, preopen_writes=False):
    proof = production_ownership.rule(rules, specs, spec)
    rows_path = spec.request.get("pagination", {}).get("records", spec.response.get("data_field", "data"))
    contract = spec.source.get("attachment_metadata_contract")
    meta = contract.get("attachments") if isinstance(contract, dict) else None
    query_text = navigation["binding"].get("queryText")
    if (not rules.directory_file or spec.id not in rules.production_directory_files or not navigation["disclosure"]
            or not proof or proof.shared or not proof.row_field or not proof.request_field
            or spec.request.get("method", "POST") != "POST" or spec.response.get("kind", "json") != "json"
            or not isinstance(query_text, str) or not query_text.strip()
            or not directory_scan.path(rows_path)
            or not isinstance(meta, dict) or not all(directory_scan.path(meta.get(key)) for key in ("path", "id"))):
        raise ValueError("candidate_attachment_controls_reviewed_parent_required:" + spec.id)
    endpoint = _route_key(proof.path)
    if (any(endpoint == _route_key(path) for path in rules.shared_directory_paths)
            or any(other.id != spec.id and (path := other.request.get("path")) and _route_key(path) == endpoint
                   for other in specs.values())):
        raise ValueError("candidate_attachment_controls_reviewed_parent_required:" + spec.id)
    controls = {"positions": list(positions), "columnPath": proof.row_field, "columnSha256": proof.response_sha256,
                "modelPath": "queryParam." + proof.request_field, "modelSha256": proof.request_sha256,
                "attachmentPath": meta["path"], "idPath": meta["id"], "queryText": query_text}
    if click_row is not None:
        fields = contract.get("fields")
        if not isinstance(fields, dict) or not directory_scan.path(fields.get("id")):
            raise ValueError("candidate_attachment_click_parent_identity_required:" + spec.id)
        controls["parentIdPath"] = fields["id"]
        controls["clickRow"] = click_row
    return AttachmentPlan(controls, proof, rows_path, spec.directory_file["route"]["path"] if spec.directory_file else None,
                          click_row, preopen_writes)


def plan_inspection(province, rules, names, specs, *, attachment_rows=None, attachment_click=None, approval=None):
    if not (script_name := rules.navigation_inspection_script) or not rules.navigation_inspection_directory_snapshots:
        raise ValueError("candidate_navigation_not_registered")
    if not names or not all(isinstance(name, str) and name in specs for name in names):
        raise ValueError("candidate_navigation_dataset_not_registered")
    if len(set(names)) != len(names):
        raise ValueError("candidate_run_datasets_invalid")
    plans = []
    for name in names:
        spec = specs[name]
        if (spec.status != "enabled" or spec.period["kind"] != "snapshot"
                or (spec.source.get("decoder_contract") or {}).get("profile") != "directory"):
            raise ValueError("candidate_navigation_dataset_not_registered:" + name)
        if spec.request.get("transport") != "component" or not (plan := rules.plan(spec)) or not plan.get("entry"):
            raise ValueError("candidate_navigation_requires_reviewed_menu:" + name)
        if plan.get("disclosure") is True:
            if plan["entry"] != spec.request["frame"] or not plan.get("binding", {}).get("component"):
                raise ValueError("candidate_navigation_requires_reviewed_disclosure:" + name)
        elif plan.get("disclosure") is not False:
            raise ValueError("candidate_navigation_requires_reviewed_menu:" + name)
        request = {key: spec.request[key] for key in ("frame", "path", "args") if key in spec.request}
        request[NAVIGATION_KEY] = plan
        preopen_writes = (province.id == "heilongjiang" and name == "HL236" and attachment_click is not None
                          and approval == attachment_writes.APPROVAL)
        attachments = (_attachment_plan(rules, specs, spec, plan, attachment_rows, attachment_click, preopen_writes=preopen_writes)
                       if attachment_rows is not None else None)
        plans.append(MenuPlan(name, hashlib.sha256(canonical(spec.to_json())).hexdigest(), request, attachments))
    script = province.scripts().get(script_name, "")
    if not script.strip():
        raise ValueError("candidate_navigation_script_missing:" + script_name)
    return plans, script


def _login_route(url, province):
    current = (url.path.lower(), "#" + url.fragment.split("?", 1)[0].lower())
    return any(value == route or value.startswith(route.rstrip("/") + "/") for value in current
               for route in map(lambda item: str(item).lower(),
                                province.browser.get("login_routes", ["#/outNet", "#/login", "/login", "/signin"])))


def _post_body(request):
    entries = request.get("postDataEntries")
    if entries is not None:
        # File entries lack bytes. A partial body cannot prove the wire column.
        body = b"".join(base64.b64decode(entry["bytes"], validate=True) for entry in entries)
    else:
        body = request["postData"].encode("utf-8")
    if not body or len(body) > MAX_RESPONSE_BYTES:
        raise ValueError("attachment_query_body_unavailable")
    return body


def _text_protection(text):
    if re.search(r"访问频繁|稍后再试", text) or platform.RATE_LIMIT_TEXT.search(text):
        return "observation_rate_limited"
    if platform.AUTH_TEXT.search(text):
        return "observation_business_unauthenticated"
    if re.search(r"无权限|无权访问|未登[录陆]", text):
        return "observation_business_denied"
    return None


class InspectionGate(CandidateGate):
    """Use one Chromium Fetch session so redirect hops get their own admission."""

    def __init__(self, *args, require_ready_portal=False, attachment_menu=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.require_ready_portal = require_ready_portal
        self.dataset = None
        self.sequence = 0
        self.pending = {}
        self.session = None
        self.targets = frozenset(_route_key(path) for path in self.dataset_paths)
        self.attachment_menu = attachment_menu
        self._attachment_leaf_request = None
        self.targets_sent = 0
        self.attachment_query_seen = asyncio.Event()
        self.attachment_query = {"sequence": None, "request_matches": None, "response_matches": None,
                                 "reason": ATTACHMENT_QUERY + "not_observed"}
        self.file_inspection = (AttachmentFileInspection(self, attachment_menu.attachments)
                                if attachment_menu and attachment_menu.attachments.click_row is not None else None)
        self.attachment_paths = set()
        if attachment_menu:
            self.attachment_paths.add(_route_key(ATTACHMENT_PATH))
            if download := attachment_menu.attachments.download_path:
                self.attachment_paths.add(_route_key(download))
        self.target_prefixes = tuple(path.lower() for path in self.navigation_registration.navigation_inspection_target_prefixes)
        self.engine.ledger.db.execute(REQUESTS)

    @asynccontextmanager
    async def navigation(self, stage, request):
        # The page can leave the disclosure route after preflight. Never open
        # the entry in a reuse-only run, even if the navigator would fall back.
        if stage == "entry" and self.require_ready_portal:
            raise Fault(PORTAL_NOT_READY, "local", unsent=True)
        self._attachment_leaf_request = None
        async with super().navigation(stage, request):
            yield
        leaf = self.last_disclosure_leaf
        if (stage == "leaf" and self.attachment_menu and leaf is not None
                and leaf.request is request and leaf.clicking):
            # A native query can be scheduled after the navigator has drained
            # its leaf requests. Keep only this menu's attachment scope alive
            # through the initial and stable reads.
            self._attachment_leaf_request = request

    def record(self, event, **fields):
        if event not in ("candidate_request_reserved", "candidate_navigation_request_not_sent"):
            return super().record(event, **fields)
        reserved = event == "candidate_request_reserved"
        self.write("""INSERT INTO production_candidate_navigation_requests
            (run, sequence, request_number, dataset, stage, category, method, path, at, redirected, outcome, reason)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""", (
            self.log.run, fields["sequence"], fields.get("request_number"), self.dataset, fields.get("stage", self.stage),
            fields["category"], fields["method"], fields["path"], timestamp(), int(fields["redirected"]),
            "reserved" if reserved else "not_sent", fields.get("reason")))

    def write(self, sql, args):
        try:
            return self.engine.ledger._write(sql, args)
        except (sqlite3.Error, OSError) as error:
            self.stop("observation_evidence_write_failed", source="request_handler")
            raise ValueError("observation_evidence_write_failed") from error

    def _finish(self, sequence, outcome, reason, status):
        self.write("""UPDATE production_candidate_navigation_requests
            SET ended_at=?, outcome=?, reason=?, http_status=? WHERE run=? AND sequence=?""",
            (timestamp(), outcome, reason, status, self.log.run, sequence))

    def requests(self):
        return [dict(row) for row in self.engine.ledger.db.execute("""SELECT sequence,request_number,dataset,
            stage,category,method,path,at,ended_at,redirected,outcome,reason,http_status
            FROM production_candidate_navigation_requests WHERE run=? ORDER BY sequence""", (self.log.run,))]

    def check_control(self):
        if self.user_stop.is_set():
            self.stop("production_interrupted", block=False)
        elif self.engine.state.control().get("stop_all"):
            self.stop("stop_all_requested", block=False)
        elif self.engine.state.blocked():
            self.stop("province_blocked", block=False)
        elif blocker := self.engine.ledger.dispatch_blocker():
            self.stop(blocker, block=False)
        return not self.closed

    def _budget_available(self):
        if self.attachment_menu:
            # Keep the Fetch guard armed for DOM reads even at the wire cap.
            return self.reserved < self.max_requests
        return super()._budget_available()

    def is_login_route(self, parsed):
        return _login_route(parsed, self.engine.province)

    def _category_for(self, path, method, resource):
        normalized = _route_key(path)
        if normalized in self.attachment_paths:
            return "attachment"
        if normalized in self.targets or normalized.startswith(self.target_prefixes):
            return "target"
        if path in self.TELEMETRY_PATHS or path in self.telemetry_paths:
            return "telemetry"
        if path in platform.NATIVE_BACKGROUND_PATHS or path in self.background_paths:
            return "background"
        if path in platform.GATE_AUTH_PATHS:
            return "auth"
        if resource == "document":
            return "entry" if self.stage == "entry" else "navigation"
        if method not in ("GET", "HEAD") or resource in ("xhr", "fetch"):
            return "configuration"
        return "static" if resource in platform.GATE_STATIC_TYPES else "other"

    def _receipt_path(self, url, category):
        return urlsplit(url).path or "/"

    def _serial_route(self, category):
        return category in ("target", "configuration")

    def _route_refusal(self, event, parsed, category, receipt):
        return "candidate_navigation_target_not_sent" if category == "target" and not self.attachment_menu else None

    async def _request_proof_refusal(self, event, receipt):
        return None

    def _route_reserved(self, event, receipt):
        pass

    async def _configuration_body(self, event, path, media, payload):
        return None

    async def _fail(self, request_id):
        await self.session.send("Fetch.failRequest", {"requestId": request_id, "errorReason": "BlockedByClient"})

    async def _continue(self, request_id):
        await self.session.send("Fetch.continueRequest", {"requestId": request_id})

    async def _note_disclosure_home(self, event):
        leaf = self.disclosure_leaf
        request = event["request"]
        if (leaf is None or leaf.home_request_seen or self.stage != "leaf" or leaf.request is not self.navigation_request
                or not leaf.observes(request["url"], request["method"], event["resourceType"], self.origin)):
            return
        try:
            async with asyncio.timeout(self.timeout):
                root = (await self.session.send("Page.getFrameTree"))["frameTree"]["frame"]
                route = root["url"] + root.get("urlFragment", "")
            root_id = root["id"]
        except (KeyError, TimeoutError):
            return
        if (self.disclosure_leaf is leaf and root_id and root_id == event.get("frameId")
                and self.navigation_registration.same_route(route, leaf.request["frame"], self.origin)):
            leaf.home_request_seen = True

    async def _refuse(self, request_id, reason, receipt):
        if self.attachment_query["sequence"] == receipt["sequence"]:
            self.attachment_query.update(reason=reason,
                                         request_matches=False if reason in (ATTACHMENT_QUERY + "request_column_mismatch",
                                                                            ATTACHMENT_QUERY + "request_mismatch") else None)
        try:
            self.record("candidate_navigation_request_not_sent", **receipt, reason=reason)
        finally:
            try:
                await self._fail(request_id)
            except Exception as error:
                if "Invalid InterceptionId" not in str(error):
                    raise
                self.record("candidate_navigation_guard_cleanup_error", phase="refuse", error_type=type(error).__name__)

    def _attachment_scope(self, event):
        menu = self.attachment_menu
        stage, navigation = self.stage, self.navigation_request
        if stage is None and self._attachment_leaf_request is not None:
            stage, navigation = ATTACHMENT_AUTO, self._attachment_leaf_request
        if stage not in ("leaf", ATTACHMENT_AUTO, ATTACHMENT_CLICK):
            return stage, "stage_unproven"
        if (menu is None or self.dataset != menu.dataset or navigation is None
                or navigation.get(NAVIGATION_KEY) is not menu.request[NAVIGATION_KEY]):
            return stage, "menu_unproven"
        if "redirectedRequestId" in event:
            return stage, "redirected"
        if event["resourceType"].lower() not in ("xhr", "fetch"):
            return stage, "resource_mismatch"
        if event["request"]["method"] != "POST":
            return stage, "method_mismatch"
        if event["request"]["url"] != self.origin + menu.attachments.proof.path:
            return stage, "url_mismatch"
        return stage, None

    async def _attachment_request_refusal(self, event, stage):
        if self.targets_sent:
            return ATTACHMENT_QUERY + "limit"
        try:
            async with asyncio.timeout(self.timeout):
                root = (await self.session.send("Page.getFrameTree"))["frameTree"]["frame"]
            root_id, root_url = root["id"], root["url"] + root.get("urlFragment", "")
        except Exception:
            return ATTACHMENT_QUERY + "frame_unproven"
        if (self._attachment_scope(event) != (stage, None) or not root_id or root_id != event.get("frameId")
                or not self.navigation_registration.same_route(root_url, self.attachment_menu.request["frame"], self.origin)):
            return ATTACHMENT_QUERY + "frame_unproven"
        proof = self.attachment_menu.attachments.proof
        try:
            body = json.loads(_post_body(event["request"]), object_pairs_hook=production_ownership._json_fields)
            if not production_ownership._column_matches(body, proof.request_field, proof.request_sha256):
                return ATTACHMENT_QUERY + "request_column_mismatch"
        except (KeyError, TypeError, ValueError, RecursionError):
            return ATTACHMENT_QUERY + "request_body_unavailable"
        return None

    async def _request(self, event):
        request_id, request = event["requestId"], event["request"]
        parsed = urlsplit(request["url"])
        self.sequence += 1
        method, path = request["method"], parsed.path or "/"
        category = self._category_for(path, method, event["resourceType"].lower())
        receipt = {"sequence": self.sequence, "category": category, "method": method,
                   "path": self._receipt_path(request["url"], category), "redirected": "redirectedRequestId" in event}
        if self.engine.province.id == "heilongjiang" and attachment_writes.reserved_route(path):
            if self.file_inspection and self.file_inspection.active:
                return await self.file_inspection.write_request(event, parsed, category, receipt)
            receipt.update(category=attachment_writes.CATEGORY, path=path if path in attachment_writes.PATHS else "/:part")
            return await self._refuse(request_id, FILE_REASON + "preopen_write_outside_click", receipt)
        if self.file_inspection and self.file_inspection.active:
            return await self.file_inspection.request(event, parsed, category, receipt)
        target = category == "target"
        click_phase = self.stage == ATTACHMENT_CLICK
        click_mismatch = click_phase and category in ("configuration", "navigation", "other")
        menu = self.attachment_menu
        if (menu and self.dataset == menu.dataset and not self.attachment_query_seen.is_set()
                and (_route_key(path) == _route_key(menu.attachments.proof.path)
                     or (click_phase and (target or click_mismatch)))):
            # Claim the one observation even if the request cannot be admitted.
            # A refusal must never trigger a native click or allow a second try.
            self.attachment_query["sequence"] = receipt["sequence"]
            self.attachment_query_seen.set()
        if f"{parsed.scheme}://{parsed.netloc}" != self.origin:
            return await self._refuse(request_id, "candidate_navigation_off_origin", receipt)
        if self.is_login_route(parsed):
            self.stop("observation_login_route")
            return await self._refuse(request_id, self.reason, receipt)
        await self._note_disclosure_home(event)
        attachment_stage = None
        if target and menu:
            attachment_stage, mismatch = self._attachment_scope(event)
            if attachment_stage == ATTACHMENT_AUTO:
                receipt["stage"] = attachment_stage
            if mismatch and receipt["sequence"] == self.attachment_query["sequence"]:
                self.attachment_query["scope_refusal"] = mismatch
            if mismatch:
                reason = ATTACHMENT_QUERY + "request_mismatch" if click_phase else "candidate_navigation_target_not_sent"
                return await self._refuse(request_id, reason, receipt)
        if click_mismatch:
            return await self._refuse(request_id, ATTACHMENT_QUERY + "request_mismatch", receipt)
        if target and menu and receipt["sequence"] != self.attachment_query["sequence"]:
            return await self._refuse(request_id, ATTACHMENT_QUERY + "limit", receipt)
        if category == "attachment":
            return await self._refuse(request_id, "candidate_navigation_attachment_not_sent", receipt)
        if category == "telemetry":
            return await self._refuse(request_id, "page_telemetry_suppressed", receipt)
        if reason := self._route_refusal(event, parsed, category, receipt):
            return await self._refuse(request_id, reason, receipt)
        if not self.check_control() or not self._budget_available():
            return await self._refuse(request_id, self.reason or LIMIT, receipt)

        serial = False
        try:
            if self._serial_route(category):
                serial = await self._acquire()
                if not serial or not await self._spacing():
                    return await self._refuse(request_id, self.reason, receipt)
            if reason := await self._request_proof_refusal(event, receipt):
                return await self._refuse(request_id, reason, receipt)
            if target and menu and (reason := await self._attachment_request_refusal(event, attachment_stage)):
                return await self._refuse(request_id, reason, receipt)
            if not self.check_control() or not self._budget_available():
                return await self._refuse(request_id, self.reason or LIMIT, receipt)
            try:
                self._reserve(**receipt)
            except ValueError:
                if target:
                    self.attachment_query.update(reason=self.reason)
                return await self._fail(request_id)
            if target:
                # Reserve the only target slot before the Fetch continuation.
                self.targets_sent += 1
                if menu:
                    self.attachment_query.update(request_matches=True, reason=None)
            self._route_reserved(event, receipt)
            done = asyncio.get_running_loop().create_future()
            self.pending[request_id] = (category, path, done)
            try:
                async with asyncio.timeout(self.timeout):
                    await self._continue(request_id)
                    outcome, reason, status = await done
            except (Exception, asyncio.CancelledError):
                self.stop("observation_unknown_request", source="request_handler")
                outcome, reason, status = "unknown", self.reason, None
            finally:
                del self.pending[request_id]
            if target and menu:
                self.attachment_query.update(http_status=status, reason=reason,
                                             response_matches=None if status is None else outcome == "finished" and reason is None)
            self._finish(receipt["sequence"], outcome, reason, status)
            if not self.pending:
                self._budget_available()
        finally:
            if serial:
                self.last_end = self.clock()
                self._serial.release()

    async def _response_body(self, event, *, session=None):
        response = await (session or self.session).send("Fetch.getResponseBody", {"requestId": event["requestId"]})
        body = response["body"]
        if len(body) > MAX_RESPONSE_BYTES:
            raise ValueError("response_too_large")
        payload = base64.b64decode(body, validate=True) if response["base64Encoded"] else body.encode("utf-8")
        if len(payload) > MAX_RESPONSE_BYTES:
            raise ValueError("response_too_large")
        return payload

    def _body_protection(self, event, category, path, media, payload):
        body = payload.decode("utf-8", errors="replace")
        if media == "text/html":
            if re.search(r"<input\b[^>]*\btype\s*=\s*['\"]?password\b", body, re.I):
                return "observation_login_form"
            if category == "configuration":
                return "production_business_html"
            return None  # Visible messages and CAPTCHA on documents are checked on the page.
        if protection := _text_protection(body):
            return protection
        try:
            envelope = json.loads(body)
        except ValueError:
            if category == "configuration" and (media in ("application/json", "text/json") or media.endswith("+json")):
                self._complete_failure("observation_business_json_invalid")
            return None
        status = platform.business_status(envelope)
        fault = classify_envelope(envelope, event["responseStatusCode"])
        if protection := BUSINESS_PROTECTION.get(fault.category if fault else None):
            # Native keepalive has a known background-only 40302 response.
            if not (category == "background" and status == "40302"):
                return protection
        if status == "412":
            return "observation_business_protection"
        if category == "configuration" and fault:
            rules = self.navigation_registration
            if status is None and media not in ("application/json", "text/json") and not media.endswith("+json"):
                return None
            if (status is None or not self.stage or event["responseStatusCode"] != 200 or
                    not ((path, status) in rules.navigation_business_status_allowlist or rules.navigation_tolerate_side_business_status)):
                self._complete_failure("observation_unexpected_business_status")
            elif self._navigation_status_count >= 20:
                self._complete_failure("navigation_tolerated_status_limit")
            else:
                self._navigation_status_count += 1
                self.record("candidate_navigation_side_status", path=path, business_status=status)
        return None

    def _attachment_response(self, event, media, payload):
        digest = hashlib.sha256(payload).hexdigest()
        relative = Path("evidence", "navigation_inspections", self.log.run, digest)
        try:
            save_bytes(self.engine.instance / relative, payload)
        except OSError:
            self.stop("observation_evidence_write_failed", source="request_handler")
            return self.reason
        self.attachment_query.update(sha256=digest, original=relative.as_posix(), bytes=len(payload))

        status = event["responseStatusCode"]
        try:
            envelope = json.loads(payload, object_pairs_hook=production_ownership._json_fields)
        except (ValueError, RecursionError):
            if protection := self._body_protection(event, "target", self.attachment_menu.attachments.proof.path, media, payload):
                self.stop(protection, source="request_handler")
                return self.reason
            return ATTACHMENT_QUERY + "response_json_invalid"
        fault = classify_envelope(envelope, status)
        protection = _text_protection(platform.message_text(envelope)) or BUSINESS_PROTECTION.get(fault.category if fault else None)
        if platform.business_status(envelope) == "412" or (fault and fault.business_status == "412"):
            protection = "observation_business_protection"
        if protection:
            self.stop(protection, source="request_handler")
            return self.reason
        if status != 200:
            return ATTACHMENT_QUERY + "response_http_status"
        if media == "text/html":
            return ATTACHMENT_QUERY + "response_html"
        if fault:
            return ATTACHMENT_QUERY + "response_business_status"
        plan = self.attachment_menu.attachments
        rows = paging.get_path(envelope, plan.rows_path)
        if not isinstance(rows, list) or not rows:
            return ATTACHMENT_QUERY + "response_column_unproven"
        try:
            # Use wire rows. A decoder may discard a wrong or missing column.
            plan.proof.check_response(payload, ParsedArtifact(rows, empty=False))
        except Fault as fault:
            return ATTACHMENT_QUERY + fault.detail["ownership_reason"]
        if self.file_inspection:
            self.file_inspection.bind(rows, self.attachment_query["sequence"], digest)
        return None

    def _redirect_refusal(self, event, location, *, refusal=None):
        request = event["request"]
        destination = urlsplit(urljoin(request["url"], location))
        if _login_route(destination, self.engine.province):
            self.stop("observation_login_route")
        elif f"{destination.scheme}://{destination.netloc}" != self.origin:
            self.stop("sampling_redirect_refused")
        elif self.check_control() and self._budget_available() and not refusal:
            return None
        reason = self.reason or refusal or LIMIT
        # Suppress a redirect at the parent response when no next request can be admitted.
        # Chromium could otherwise schedule the follow-up while the finished run detaches.
        status, method = event["responseStatusCode"], request["method"]
        if (status == 303 and method != "HEAD") or (status in (301, 302) and method == "POST"):
            method = "GET"
        path = destination.path or "/"
        category = self._category_for(path, method, event["resourceType"].lower())
        self.sequence += 1
        self.record("candidate_navigation_request_not_sent", sequence=self.sequence, category=category, method=method,
                    path=self._receipt_path(destination.geturl(), category), redirected=True, reason=reason)
        return reason

    async def _response(self, event):
        request_id, request = event["requestId"], event["request"]
        status = event.get("responseStatusCode")
        pending = self.pending.get(request_id)
        if pending and pending[0] == FILE_STAGE:
            return await self.file_inspection.response(event, pending[1], pending[2])
        if status in PROTECTED_HTTP:
            self.stop(f"observation_http_{status}", source="request_handler")
        if request_id not in self.pending:
            # Pre-existing in-flight loads are not authorized by this receipt.
            if request["url"].startswith(self.origin + "/") and not self.closed:
                self.stop("observation_untracked_request", source="request_handler")
            return await self._fail(request_id)
        category, path, done = self.pending[request_id]
        outcome, reason = "response_headers", None
        try:
            if status is None:
                self.stop("observation_unknown_request", source="request_handler")
                outcome, reason = "unknown", self.reason
                await self._fail(request_id)
                return
            headers = {header["name"].lower(): header["value"] for header in event.get("responseHeaders", [])}
            media = headers.get("content-type", "").partition(";")[0].strip().lower()
            if status in REDIRECTS and (location := headers.get("location")):
                refusal = ATTACHMENT_QUERY + "redirect_refused" if category == "target" else None
                if reason := self._redirect_refusal(event, location, refusal=refusal):
                    outcome = "stopped"
                    await self._fail(request_id)
                    return
            elif status in PROTECTED_HTTP:
                pass  # The HTTP protection is already set and takes precedence.
            elif category == "target":
                if status in (204, 304, *REDIRECTS):
                    reason = ATTACHMENT_QUERY + "response_http_status"
                else:
                    payload = await self._response_body(event)
                    reason = self._attachment_response(event, media, payload)
                    outcome = "finished"
            elif category == "configuration" and status >= 400:
                self.stop("observation_http_error", source="request_handler")
            elif (status not in (204, 304, *REDIRECTS) and request["method"] != "HEAD" and
                    (category == "configuration" or category in ("entry", "navigation", "auth", "background")
                     and (media in ("text/html", "application/json", "text/json", "text/plain") or media.endswith("+json")))):
                payload = await self._response_body(event)
                if protection := self._body_protection(event, category, path, media, payload):
                    self.stop(protection, source="request_handler")
                elif category == "configuration" and not self.closed:
                    reason = await self._configuration_body(event, path, media, payload)
                outcome = "finished"
            if self.blocked or (self.reason and self.reason != LIMIT and self.closed):
                outcome, reason = "stopped", self.reason
            await self._continue(request_id)
        except (Exception, asyncio.CancelledError):
            self.stop("observation_unknown_request", source="request_handler")
            outcome, reason = "unknown", self.reason
            await self._fail(request_id)
        finally:
            if not done.done():
                done.set_result((outcome, reason, status))

    async def _paused(self, event):
        try:
            if "responseStatusCode" in event or "responseErrorReason" in event:
                await self._response(event)
            else:
                await self._request(event)
        except Exception:
            self.stop("sampling_browser_guard_failed", source="browser_guard")
            try:
                await self._fail(event["requestId"])
            except Exception:
                pass

    @asynccontextmanager
    async def armed(self):
        page, context = self.page, self.page.context
        if any(worker.url.startswith(self.origin + "/") for worker in context.service_workers):
            raise Fault("sampling_active_service_worker", "local", unsent=True)
        self.session = await context.new_cdp_session(page)

        def worker_started(worker):
            if worker.url.startswith(self.origin + "/"):
                self.stop("sampling_active_service_worker")

        def frame_changed(frame):
            if _login_route(urlsplit(frame.url), self.engine.province):
                self.stop("observation_login_route")

        def paused(event):
            self._spawn(self._paused(event))

        listeners = [(self.session, "Fetch.requestPaused", paused), (context, "serviceworker", worker_started),
                     (page, "framenavigated", frame_changed)]
        installed = []
        armed = False
        try:
            for emitter, name, callback in listeners:
                emitter.on(name, callback)
                installed.append((emitter, name, callback))
            await self.session.send("Network.setBypassServiceWorker", {"bypass": True})
            await self.session.send("Fetch.enable", {"patterns": [
                {"urlPattern": "*", "requestStage": stage} for stage in ("Request", "Response")]})
            armed = True
            yield
        finally:
            self.closed = True
            self.stopped.set()

            async def cleanup(phase, action):
                try:
                    await action()
                except Exception as error:
                    if not armed or self.pending or any(row["outcome"] in ("reserved", "unknown") for row in self.requests()):
                        self.stop("sampling_browser_guard_failed", source="browser_guard")
                    self.record("candidate_navigation_guard_cleanup_error", phase=phase, error_type=type(error).__name__)

            try:
                await cleanup("drain", self.wait_idle)
                if self.file_inspection:
                    await cleanup("attachment", self.file_inspection.finish)
                await cleanup("disable", lambda: self.session.send("Fetch.disable"))
                await cleanup("drain", self.wait_idle)
                await cleanup("restore_worker", lambda: self.session.send("Network.setBypassServiceWorker", {"bypass": False}))
            finally:
                try:
                    for emitter, name, callback in installed:
                        emitter.remove_listener(name, callback)
                finally:
                    await cleanup("detach", self.session.detach)


def _validate_read(value, previous, *, classify_reuse=True):
    if isinstance(value, str) and value in READ_STATUS:
        return None, READ_STATUS[value]
    if (not isinstance(value, dict) or value.keys() not in ({"mount_generation", "at_ms", "fields"},
                                                               {"mount_generation", "at_ms", "fields", "menu_matches"})
            or not isinstance(mount := value["mount_generation"], str) or not MOUNT.fullmatch(mount)
            or type(value["at_ms"]) is not int or not 0 < value["at_ms"] < 2**53
            or not isinstance(fields := value["fields"], list) or len(fields) > 144
            or ("menu_matches" in value and type(value["menu_matches"]) is not bool)):
        raise Fault(READ_INVALID, "local", unsent=True)
    seen = set()
    for field in fields:
        if (not isinstance(field, dict) or field.keys() != {"path", "type", "sha256"}
                or not isinstance(path := field["path"], str) or len(path) > 160 or not FIELD.fullmatch(path)
                or path in seen or not isinstance(kind := field["type"], str)
                or not ((kind in SCALAR and isinstance(field["sha256"], str) and DIGEST.fullmatch(field["sha256"]))
                        or (kind in UNAVAILABLE and field["sha256"] is None))):
            raise Fault(READ_INVALID, "local", unsent=True)
        seen.add(path)
    if classify_reuse and mount in previous:
        return {**value, "fields": sorted(fields, key=lambda field: field["path"])}, MOUNT_REUSED
    return {**value, "fields": sorted(fields, key=lambda field: field["path"])}, None


def _attachment_result(value, positions):
    def valid_names(control, names_key, matches_key, prefix=""):
        names, matches = control[names_key], control[matches_key]
        return (type(names) is list and len(names) <= 32
                and all(isinstance(name, str) and name.startswith(prefix) and CONTROL_NAME.fullmatch(name) for name in names)
                and len(set(names)) == len(names) and type(matches) is dict and matches.keys() == set(names)
                and all(type(flag) is bool for flag in matches.values()))

    def valid_handler(value):
        return (type(value) is dict and value.keys() == {"methods", "paths", "signals"}
                and all(type(value[key]) is list and len(value[key]) <= 16 for key in value)
                and all(isinstance(name, str) and re.fullmatch(r"[A-Za-z_$][\w$]{0,79}", name, re.ASCII) for name in value["methods"])
                and all(isinstance(path, str) and PATH_PATTERN.fullmatch(path) for path in value["paths"])
                and all(signal in ("window_open", "location", "create_object_url", "anchor_download", "router") for signal in value["signals"]))

    def valid_control(control):
        return (type(control) is dict and control.keys() in (CONTROL_KEYS, CONTROL_KEYS | {"handler"})
                and ("handler" not in control or control["has_click_handler"] and valid_handler(control["handler"]))
                and isinstance(control["element_type"], str) and re.fullmatch(r"[a-z][a-z0-9-]{0,63}", control["element_type"])
                and all(type(control[key]) is bool for key in ("anchor_has_href", "target_blank", "path_id_matches",
                                                              "download", "has_click_handler"))
                and all(control[key] is None or type(control[key]) is bool for key in ("same_origin", "vue_method", "pdf_path"))
                and control["target"] in CONTROL_TARGETS and control["target_blank"] == (control["target"] == "_blank")
                and control["href_kind"] in (None, "http", "blob", "data", "other")
                and isinstance(control["expected_behavior"], str) and control["expected_behavior"] in CONTROL_BEHAVIORS
                and (control["path"] is None or isinstance(control["path"], str) and len(control["path"]) <= 512
                     and re.fullmatch(r"/[^?#\\\x00-\x20\x7f]*", control["path"]))
                and valid_names(control, "query_names", "query_id_matches")
                and valid_names(control, "data_attributes", "data_id_matches", "data-"))

    if isinstance(value, str) and value in ATTACHMENT_STATUS:
        return {"status": value, "rows": []}
    if (type(value) is list and len(value) == len(positions) and all(
            type(row) is dict and row.keys() == {"row", "status", "controls"}
            and type(row["row"]) is int and row["row"] == position
            and isinstance(row["status"], str) and row["status"] in ATTACHMENT_ROW_STATUS
            and type(row["controls"]) is list and len(row["controls"]) <= 32
            and bool(row["controls"]) == (row["status"] == "inspected") and all(map(valid_control, row["controls"]))
            for row, position in zip(value, positions))):
        return {"status": "inspected", "rows": value}
    return {"status": "read_invalid", "rows": []}


def _changed_paths(left, right):
    if left is None or right is None:
        return None
    earlier = {field["path"]: (field["type"], field["sha256"]) for field in left["fields"]}
    later = {field["path"]: (field["type"], field["sha256"]) for field in right["fields"]}
    return sorted(path for path in earlier.keys() | later.keys() if earlier.get(path) != later.get(path))


def _compare(left, right):
    if left is None or right is None:
        return None
    earlier = {field["path"]: (field["type"], field["sha256"]) for field in left["fields"]}
    later = {field["path"]: (field["type"], field["sha256"]) for field in right["fields"]}
    shared = earlier.keys() & later.keys()
    return {path: earlier[path] == later[path] if earlier[path][1] and later[path][1] else None for path in sorted(shared)}


async def _monitor(gate):
    while gate.check_control():
        try:
            await _alarm(gate.page, gate.engine.province, gate)
        except Exception as error:
            # A full document navigation destroys the context of an in-progress DOM read.
            if gate.stage != "entry" or "Execution context was destroyed" not in str(error):
                gate.stop("observation_page_unknown")
        await asyncio.sleep(0.1)


async def _unless_stopped(gate, work, timeout):
    task = asyncio.create_task(work)
    stopped = asyncio.create_task(gate.stopped.wait())
    try:
        done, _ = await asyncio.wait((task, stopped), timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        if gate.closed:
            raise Fault(gate.reason, "local", unsent=True)
        if task not in done:
            raise Fault(INSPECTION_TIMEOUT, "local", unsent=True)
        return task.result()
    finally:
        await _cancel(task)
        await _cancel(stopped)


async def _click_attachment_query(gate, evaluate, request, mount, controls):
    await gate.wait_idle()
    if gate.attachment_query_seen.is_set() or not gate.check_control():
        return
    if not gate._budget_available():
        gate.attachment_query["reason"] = LIMIT
        return
    async with gate.navigation(ATTACHMENT_CLICK, request):
        if gate.attachment_query_seen.is_set() or not gate.check_control():
            return
        deadline = gate.clock() + gate.timeout
        try:
            action = await evaluate(ATTACHMENT_CLICK, gate.timeout, expectedMount=mount, attachmentPlan=controls)
        except Fault:
            action = "click_failed"
        if action not in ("clicked", "view_unconfirmed", "button_not_found", "button_not_unique", "already_clicked"):
            action = "click_failed"
        gate.attachment_query["click"] = action
        if action != "clicked":
            if not gate.attachment_query_seen.is_set():
                gate.attachment_query["reason"] = ATTACHMENT_QUERY + action
            return
        try:
            async with asyncio.timeout(max(0, deadline - gate.clock())):
                await gate.attachment_query_seen.wait()
        except TimeoutError:
            if not gate.attachment_query_seen.is_set():
                gate.attachment_query["reason"] = ATTACHMENT_QUERY + "click_no_request"


async def _read_menu(gate, select, plan, expression, previous, prior_stable, result):
    page, rules = gate.page, gate.navigation_registration
    request = dict(plan.request)
    navigation = request[NAVIGATION_KEY]
    binding = navigation["binding"]
    if not navigation["disclosure"]:
        # Portal layouts such as HL073 use a report iframe without the shared
        # disclosure component. Confirm native menu selection and its frame;
        # component ownership reads apply only to the disclosure layout.
        result["phase"] = "navigation"
        await _alarm(page, gate.engine.province, gate)
        if not gate.check_control():
            raise Fault(gate.reason, "local", unsent=True)
        try:
            selected = await select(request)
        except Fault as fault:
            if gate.closed or fault.code == PORTAL_NOT_READY:
                raise
            reason = (FRAME_NOT_UNIQUE if fault.code in ("heilongjiang_report_frame_not_ready", "heilongjiang_report_frame_ambiguous")
                      else MENU_NOT_READY)
            raise Fault(reason, "local", unsent=True) from None
        await gate.wait_idle()
        await _alarm(page, gate.engine.province, gate)
        if gate.check_control():
            def matches():
                return (selected is not None and selected != page.main_frame and selected in page.frames
                        and not selected.is_detached() and rules.same_route(selected.url, request["frame"], gate.origin))

            if not matches() or not await (await selected.frame_element()).is_visible() or not matches():
                raise Fault(FRAME_NOT_UNIQUE, "local", unsent=True)
            if gate.check_control():
                result.update(outcome="navigation_confirmed", phase=None, ownership_eligible=False)
        return
    frame = page.main_frame  # Reviewed disclosure menus are in the owned main frame.

    def uniquely_selected_frame():
        matches = [item for item in page.frames if not item.is_detached()
                   and rules.same_route(item.url, request["frame"], gate.origin)]
        return matches == [frame] and page.main_frame == frame

    async def evaluate(phase, timeout, **extra):
        failure = {"before": FIRST_READ_FAILED, "component": MENU_NOT_READY,
                   "first": FIRST_READ_FAILED, "stable": STABLE_READ_FAILED,
                   ATTACHMENT_CLICK: PHASE_FAILURE[ATTACHMENT_CLICK],
                   FILE_STAGE: PHASE_FAILURE[FILE_STAGE], "attachment_events": PHASE_FAILURE[FILE_STAGE],
                   "attachment_action_status": PHASE_FAILURE[FILE_STAGE],
                   "attachment_write_window": PHASE_FAILURE[FILE_STAGE],
                   "attachment_cleanup": PHASE_FAILURE[FILE_STAGE],
                   "attachments": PHASE_FAILURE["attachments"]}[phase]
        try:
            async with asyncio.timeout(timeout):
                return await frame.evaluate(expression, {"phase": phase, "run": gate.log.run, "component": binding["component"],
                    "origin": gate.origin, "documentPath": binding["documentPath"], "route": binding["route"],
                    "menuSha256": navigation["menu_sha256"], "previous": sorted(previous), **extra})
        except TimeoutError:
            code = STABLE_READ_TIMEOUT if phase == "stable" else failure
            raise Fault(code, "local", unsent=True) from None
        except Exception as error:
            if phase == "first" and gate.stage == "entry" and "Execution context was destroyed" in str(error):
                return "read_unavailable"
            raise Fault(failure, "local", unsent=True) from None

    await _alarm(page, gate.engine.province, gate)
    if not gate.check_control():
        raise Fault(gate.reason, "local", unsent=True)
    baseline = await evaluate("before", gate.timeout)
    if (not isinstance(baseline, list) or len(baseline) > 64
            or any(not isinstance(mount, str) or not MOUNT.fullmatch(mount) for mount in baseline)):
        raise Fault(READ_INVALID, "local", unsent=True)
    previous.update(baseline)

    async def first_read():
        reason = FIRST_READ_MISSING
        deadline = gate.clock() + gate.timeout
        while not gate.closed and gate.clock() < deadline:
            if uniquely_selected_frame():
                remaining = deadline - gate.clock()
                if remaining <= 0:
                    break
                value = await evaluate("first", remaining)
                if uniquely_selected_frame():
                    read, unavailable = _validate_read(value, previous)
                    if read is not None:
                        result["first"] = read
                        result["mount_reused"] = unavailable == MOUNT_REUSED
                        if result["mount_reused"]:
                            result["ownership_eligible"] = False
                        return None
                    reason = unavailable or FIRST_READ_MISSING
            await asyncio.sleep(min(0.05, max(0, deadline - gate.clock())))
        return reason

    result["phase"] = "navigation"
    try:
        try:
            selected = await select(request)
        except Fault as fault:
            if gate.closed or fault.code == PORTAL_NOT_READY or fault.code in LEAF_FAILURES:
                raise
            if fault.code in ("heilongjiang_report_frame_not_ready", "heilongjiang_report_frame_ambiguous"):
                raise Fault(FRAME_NOT_UNIQUE, "local", unsent=True) from None
            if fault.code in ("heilongjiang_report_selection_not_ready", "heilongjiang_report_content_not_ready"):
                # The navigator's readiness check combines menu selection and
                # component presence. Separate those two without clicking again.
                if not uniquely_selected_frame():
                    raise Fault(FRAME_NOT_UNIQUE, "local", unsent=True) from None
                if await evaluate("component", gate.timeout) is False and uniquely_selected_frame():
                    raise Fault(COMPONENT_NOT_UNIQUE, "local", unsent=True) from None
            raise Fault(MENU_NOT_READY, "local", unsent=True) from None
        finally:
            if (leaf := gate.last_disclosure_leaf) is not None and leaf.request is request:
                result["disclosure_navigation"] = leaf.diagnostic()
        if selected != frame or not uniquely_selected_frame():
            raise Fault(FRAME_NOT_UNIQUE, "local", unsent=True)
        result["phase"] = "first"
        first_reason = await first_read()
    except BaseException:
        raise

    # Give queued front-end updates one quiet interval after navigation has drained.
    result["phase"] = "stable"
    stable_reason = STABLE_READ_TIMEOUT
    deadline = gate.clock() + gate.timeout
    while gate.clock() < deadline and not gate.closed:
        await gate.wait_idle()
        count = gate.sequence
        await asyncio.sleep(min(0.25, max(0, deadline - gate.clock())))
        if not gate.check_control():
            break
        if not uniquely_selected_frame():
            stable_reason = FRAME_NOT_UNIQUE
            continue
        if gate.sequence != count or gate.pending:
            stable_reason = STABLE_READ_TIMEOUT
            continue
        remaining = deadline - gate.clock()
        if remaining <= 0:
            break
        value = await evaluate("stable", remaining, **({"attachmentPlan": plan.attachments.controls} if plan.attachments else {}))
        if not uniquely_selected_frame():
            stable_reason = FRAME_NOT_UNIQUE
            continue
        if gate.sequence != count or gate.pending:
            stable_reason = STABLE_READ_TIMEOUT
            continue
        stable, unavailable = _validate_read(value, previous, classify_reuse=False)
        if stable is None:
            stable_reason = unavailable or STABLE_READ_MISSING
            if stable_reason != STABLE_READ_TIMEOUT:
                break
            continue
        await _alarm(page, gate.engine.province, gate)
        if gate.check_control():
            if not uniquely_selected_frame():
                stable_reason = FRAME_NOT_UNIQUE
                continue
            if gate.sequence != count or gate.pending:
                stable_reason = STABLE_READ_TIMEOUT
                continue
            if result["first"] is not None and stable["mount_generation"] != result["first"]["mount_generation"]:
                stable_reason = MOUNT_CHANGED
            else:
                result["stable"] = stable
        break
    gate._attachment_leaf_request = None
    mounted, stable = result["first"], result["stable"]
    if mounted is not None:
        previous.add(mounted["mount_generation"])
    if stable is None:
        result["outcome"] = ("reads_not_from_same_mount" if mounted and stable_reason == MOUNT_CHANGED
                             else "stable_read_missing")
        result["reason"] = MOUNT_REUSED if result["mount_reused"] and stable_reason == STABLE_READ_MISSING else stable_reason
        return
    previous.add(stable["mount_generation"])
    if mounted is None:
        result["outcome"] = "first_read_missing"
        result["phase"], result["reason"] = "first", first_reason
    elif mounted["at_ms"] >= stable["at_ms"]:
        result["stable"] = None
        raise Fault(READ_INVALID, "local", unsent=True)
    else:
        result["outcome"] = "inspected_reused" if result["mount_reused"] else "inspected"
        if result["mount_reused"]:
            result["reason"] = MOUNT_REUSED
            result["changed_paths"] = _changed_paths(prior_stable, stable)
            if mounted.get("menu_matches") is True and stable.get("menu_matches") is True:
                result["outcome"] = "inspected_reused"
            else:
                result["outcome"] = "mount_reused_menu_unconfirmed"
        result["phase"] = None
        result["fields_same"] = _compare(mounted, stable)
        if mounted["fields"] != stable["fields"]:
            result["same"] = False
        elif stable["fields"] and all(field["sha256"] is not None for field in stable["fields"]):
            result["same"] = True
        if plan.attachments:
            value = "view_unconfirmed"
            if (mounted.get("menu_matches") is True and stable.get("menu_matches") is True
                    and uniquely_selected_frame() and gate.check_control()):
                value = "query_unverified"
                if not gate.attachment_query_seen.is_set():
                    result["phase"] = ATTACHMENT_CLICK
                    await _click_attachment_query(gate, evaluate, request, stable["mount_generation"], plan.attachments.controls)
                    result["phase"] = None
                if gate.attachment_query["response_matches"] is True:
                    result["phase"] = "attachments"
                    if gate.attachment_query.get("click") == "clicked":
                        # Let the page apply the completed response before the read-only DOM probe.
                        await asyncio.sleep(0.25)
                        await gate.wait_idle()
                    count = gate.sequence
                    try:
                        value = await evaluate("attachments", gate.timeout, expectedMount=stable["mount_generation"],
                                               attachmentPlan=plan.attachments.controls)
                    except Fault:
                        result["attachment_controls"] = {"status": "read_failed", "rows": []}
                        raise
                    if not (uniquely_selected_frame() and gate.check_control() and gate.sequence == count and not gate.pending):
                        value = "view_unconfirmed"
                    result["phase"] = None
            result["attachment_controls"] = _attachment_result(value, plan.attachments.controls["positions"])
            if gate.file_inspection and gate.attachment_query["request_matches"] is True and gate.attachment_query["response_matches"] is True:
                result["phase"] = FILE_STAGE
                await gate.file_inspection.inspect(evaluate, stable["mount_generation"], result["attachment_controls"])
                result["phase"] = None


async def _portal_ready(gate, plans):
    navigations = [plan.request[NAVIGATION_KEY] for plan in plans]

    def on_entry():
        return all(gate.navigation_registration.same_route(gate.page.url, nav["entry"], gate.origin)
                   for nav in navigations)

    if not on_entry():
        return False
    if any(nav["disclosure"] != navigations[0]["disclosure"] for nav in navigations):
        return False
    try:
        # Use the registered navigator's loaded-tree probe. Check the live
        # route inside the page as well, in case its cached URL is stale.
        from .browser import inspection

        entry = urlsplit(navigations[0]["entry"])
        tree_script = inspection.DISCLOSURE_TREE_JS if navigations[0]["disclosure"] else inspection.TREE_JS
        probe = """({origin, path, route}) => {
          if (location.origin !== origin || location.pathname !== path ||
              location.hash.slice(1).split('?')[0] !== route) return null;
          return (""" + tree_script + """)();
        }"""
        args = {"origin": gate.origin, "path": entry.path, "route": entry.fragment}
        tree = await asyncio.wait_for(gate.page.evaluate(probe, args), gate.timeout)
        if not tree or tree.get("truncated") or not on_entry():
            return False
        loaded = [(tuple(label.strip() for label in item["path"]), hashlib.sha256(item["id"].encode()).hexdigest())
                  for item in tree["menus"] if item.get("id")]
    except Exception:
        return False  # An unreadable or changing page supplies no readiness proof.
    return all(loaded.count((tuple(nav["path"]), nav["menu_sha256"])) == 1 for nav in navigations)


async def inspect_menus(engine, log, plans, script, max_requests, paths, background, telemetry, attach, stopped,
                        *, require_ready_portal=False):
    items = [{"dataset": plan.dataset, "outcome": "not_entered", "phase": None, "reason": None,
              "mount_reused": False, "ownership_eligible": None, "changed_paths": None,
              "first": None, "stable": None, "same": None,
              **({"attachment_controls": {"status": "not_read", "rows": []}} if plan.attachments else {})}
             for plan in plans]
    base = {"mode": INSPECT_NAVIGATION, "items": items, "targets_sent": 0}
    try:
        driver, page = await _attach_or_stop(attach, engine.province, stopped)
    except Exception as error:
        reason = "candidate_navigation_attach_failed"
        if (require_ready_portal and isinstance(error, AttachError)
                and str(error) in ("site_page_missing", "site_page_not_unique")):
            reason = PORTAL_NOT_READY
        return {**base, "requests_reserved": 0, "requests": [], "reason": reason,
                "block": engine.state.blocked()}
    if driver is None:
        return {**base, "requests_reserved": 0, "requests": [], "reason": "production_interrupted", "block": None}
    try:
        attachment_menu = next((plan for plan in plans if plan.attachments), None)
        gate = InspectionGate(page, engine, log, stopped, max_requests=max_requests, dataset_paths=paths,
                              background_paths=background, telemetry_paths=telemetry, require_ready_portal=require_ready_portal,
                              attachment_menu=attachment_menu)
        if require_ready_portal:
            ready = gate.check_control() and await _portal_ready(gate, plans)
            if not gate.check_control() or not ready:
                return {**base, "requests_reserved": 0, "requests": [], "reason": gate.reason or PORTAL_NOT_READY,
                        "block": engine.state.blocked()}
        select = gate.navigation_registration.select_frame(page, engine.province, gate)
        expression = inspection_expression(script, attachments=attachment_menu is not None)
        previous, previous_stable, reason = set(), None, None
        try:
            async with gate.armed():
                watcher = asyncio.create_task(_monitor(gate))
                try:
                    if (delay := pacing_wait(engine.ledger, engine.policy)) > 0 and gate.check_control():
                        await _unless_stopped(gate, asyncio.sleep(delay), delay + gate.timeout)
                    for plan, item in zip(plans, items):
                        await gate.wait_idle()
                        if not gate.check_control() or not gate._budget_available():
                            break
                        gate.dataset = plan.dataset
                        item["outcome"] = "stopped"
                        item["phase"] = "baseline"
                        if plan.attachments:
                            item["attachment_query"] = gate.attachment_query
                        if gate.file_inspection:
                            item["attachment_file"] = gate.file_inspection.result
                        try:
                            await _unless_stopped(gate, _read_menu(gate, select, plan, expression, previous,
                                                                    previous_stable, item),
                                                  gate.timeout * (gate.navigation_registration.navigation_stages + 2
                                                                  + 3 * int(bool(plan.attachments))
                                                                  + 4 * int(bool(gate.file_inspection)))
                                                  + gate.interval * int(bool(gate.file_inspection)))
                            if item["stable"] is not None:
                                previous_stable = item["stable"]
                        except Fault as fault:
                            reason = fault.code if fault.code != INSPECTION_TIMEOUT else (
                                STABLE_READ_TIMEOUT if item["phase"] == "stable" else PHASE_FAILURE[item["phase"]])
                            item["reason"] = reason
                            break
                        except Exception:
                            item["reason"] = reason = PHASE_FAILURE[item["phase"]]
                            break
                        finally:
                            gate._attachment_leaf_request = None
                finally:
                    await _cancel(watcher)
        except Fault as fault:
            reason = fault.code
        except Exception:
            gate.stop("sampling_browser_guard_failed", source="browser_guard")
        reads = {item["dataset"]: item["stable"] for item in items}
        comparisons = _compare(reads.get("HL081"), reads.get("HL082"))
        return {**base, "targets_sent": gate.targets_sent, "requests_reserved": gate.reserved, "requests": gate.requests(),
                "reason": gate.reason or (LIMIT if gate.reserved == max_requests else reason),
                "block": engine.state.blocked(), **({"stable_fields_HL081_vs_HL082": comparisons} if comparisons is not None else {})}
    finally:
        await driver.stop()
