"""Bounded, evidence-only observation of one native attachment control."""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
from pathlib import Path
import re
from urllib.parse import parse_qsl, unquote, urljoin, urlsplit

from . import directory_scan, paging, platform, production_attachment_writes as writes, production_ownership
from .browser.observation import save_bytes
from .contracts import canonical
from .production_candidates import LIMIT
from .production_attachment_popup import (
    AttachmentPopup, FILE_MEDIA, POPUP_PATH, PROTECTED_HTTP, REASON, REDIRECTS, STAGE, _address, _container_head, _identity,
    _parameter_proof, auth_path,
)

FILE_EXT = re.compile(r"\.(pdf|docx?|xlsx?|zip)$", re.I)
PATH_PATTERN = re.compile(r"/(?:[A-Za-z0-9_/:.-]{0,511})")
PREOPEN_CONFIG_PATH = re.compile(r"/px-settlement-infpub(?:meex|query)/([A-Za-z][A-Za-z0-9_]{0,63})/([A-Za-z][A-Za-z0-9_]{0,63})")
OPAQUE_PATH_PART = re.compile(r"[a-f0-9]{16,}|.*[0-9]{8,}.*", re.I)
DETAIL = re.compile(r"(?:^|[/_-])details?(?:$|[/_-])", re.I)


def _digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


class AttachmentFileInspection:
    def __init__(self, gate, plan):
        self.gate, self.plan = gate, plan
        self.row = plan.click_row
        self.result = {"row": self.row, "click": None, "mechanism": None, "reason": REASON + "query_unverified",
                       "requests": [], "parent_auth": [], "events": [], "original": None}
        self.parent_id = self.reference = None
        self.wire = None
        self.active = self.admitting = False
        self.next_url = self.payload = self.file_receipt = None
        self.next_file_address = False
        self.root = self.evaluate = None
        self.context_guard = False
        self.events_from_page = []
        self.opened = False
        self.popup = None
        self.parent_claimed = False
        self.parent_refusals = []
        self.parent_auth_paths = set()
        self.parent_auth = []
        self.preopen_config_paths = {}
        self.mouse_release_started = False
        self.action_status = None
        self.write_starts = None
        self.write_receipts = {}
        self.static_parts = set()
        self.last_activity = gate.clock()

    def bind(self, rows, query_sequence, query_sha256):
        """Position is only a selector. The live row must match both wire IDs."""
        if self.row >= len(rows):
            return
        controls = self.plan.controls
        id_path = controls["parentIdPath"]
        row = rows[self.row]
        parent = paging.get_path(row, id_path)
        if not _identity(parent) or sum(paging.get_path(item, id_path) == parent for item in rows) != 1:
            return
        try:
            refs = directory_scan.references(row, controls["attachmentPath"])
        except (ValueError, RecursionError):
            return
        ref = paging.get_path(refs[0], controls["idPath"]) if len(refs) == 1 else None
        if not _identity(ref):
            return
        try:
            self.wire = {"row": self.row, "parent_sha256": _digest(parent), "reference_sha256": _digest(ref)}
        except (ValueError, UnicodeError):
            return
        self.parent_id, self.reference = str(parent), str(ref)
        self.result.update(query_sequence=query_sequence, query_sha256=query_sha256, **self.wire)

    def _private_path_part(self, value):
        return any(private is not None and (value == private or len(private) >= 6 and private in value)
                   for private in (self.parent_id, self.reference))

    def _path(self, path):
        def mask(part):
            value = unquote(part)
            if ext := FILE_EXT.search(value):
                return ":file." + ext[1].lower()
            if self._private_path_part(value):
                return ":part"
            if (part and part not in self.static_parts and part.lower() not in {"detail", "details"}
                    and not re.fullmatch(r"px-[a-z-]{1,64}", part)):
                return ":part"
            return part

        path = "/".join(mask(part) for part in (path or "/").split("/"))
        return path if PATH_PATTERN.fullmatch(path) else "/:part"

    def _preopen_config_path(self, path):
        # Evidence only: the route category is not proof of a configuration API.
        match = PREOPEN_CONFIG_PATH.fullmatch(path)
        if (match and not any(self._private_path_part(part) for part in path[1:].split("/"))
                and not any(OPAQUE_PATH_PART.fullmatch(part) for part in match.groups())):
            return path
        return None

    def _destination(self, url):
        try:
            parsed = urlsplit(url)
        except ValueError:
            return None, None
        if parsed.scheme not in ("http", "https"):
            return None, None
        return f"{parsed.scheme}://{parsed.netloc}" == self.gate.origin, self._path(parsed.path)

    def _event(self, kind, same_origin=None, path=None):
        self.last_activity = self.gate.clock()
        if len(self.result["events"]) < 32:
            self.result["events"].append({"kind": kind, "same_origin": same_origin, "path": path})

    def window_open(self, event):
        if self.active and event.get("windowName", "").lower() not in ("_self", "_top", "_parent"):
            self.opened = True
            self.admitting = False
            url = event.get("url", "")
            if url.startswith(("blob:", "data:")):
                self._event("blob")
            else:
                self._event("new_tab", *self._destination(url))

    async def _close_popup(self, page):
        try:
            if not page.is_closed():
                await page.close()
        except Exception:
            self._event("popup_cleanup_failed")

    def _popup(self, page):
        # Playwright can report the about:blank page before its first document
        # pause. The flattened CDP session owns popup identity and cleanup.
        if self.active and not self.popup:
            self.gate._spawn(self._close_popup(page))

    async def _context_route(self, route):
        # Context routing catches a popup's initial navigation even when it
        # has no opener (noopener). The owned page still uses its Fetch gate.
        task = asyncio.current_task()
        self.gate._handlers.add(task)
        try:
            request = route.request
            try:
                owner = request.frame.page
            except Exception:
                owner = None
            if owner in self.existing_pages:
                await route.continue_()
            elif self.popup and await self.popup.context_permit(request):
                await route.continue_()
            else:
                self._event("new_tab", *self._destination(request.url))
                await route.abort()
                if owner is not None and self.opened and not self.popup:
                    self.gate._spawn(self._close_popup(owner))
        finally:
            self.gate._handlers.discard(task)

    def _file_navigation(self, path, category):
        return category == "attachment" or FILE_EXT.search(unquote(path)) is not None

    def _ref_matches(self, request):
        url = urlsplit(request["url"])
        reference = self.reference
        if (reference in (unquote(part) for part in url.path.split("/"))
                or any(value == reference for _, value in parse_qsl(url.query))):
            return True
        body = request.get("postData", "")
        if not body or len(body) > 65536:
            return False
        try:
            value = json.loads(body, object_pairs_hook=production_ownership._json_fields)
        except (ValueError, RecursionError):
            return any(value == reference for _, value in parse_qsl(body))
        stack = [value]
        while stack:
            value = stack.pop()
            if isinstance(value, dict):
                stack.extend(value.values())
            elif isinstance(value, list):
                stack.extend(value)
            elif _identity(value) and str(value) == reference:
                return True
        return False

    async def _deny(self, event, receipt, reason):
        gate = self.gate
        gate.record("candidate_navigation_request_not_sent", **receipt, reason=reason)
        try:
            await self._suppress(event)
        except Exception as error:
            if "Invalid InterceptionId" not in str(error):
                raise
            gate.record("candidate_navigation_guard_cleanup_error", phase="attachment_refuse", error_type=type(error).__name__)

    async def _suppress(self, event):
        # A locally supplied empty navigation response keeps the parent in the
        # report. Failing a Document request can commit a Chrome error page.
        gate = self.gate
        if event["resourceType"].lower() == "document":
            await gate.session.send("Fetch.fulfillRequest", {"requestId": event["requestId"], "responseCode": 204})
        else:
            await gate._fail(event["requestId"])

    def _before_open(self):
        return self.admitting and not self.opened and self.popup is not None and self.popup.target is None

    async def _request_started(self, event, path):
        """Read the same-loader Network start for one exact parent POST."""
        return await self.write_starts.start(event, path, self.gate.timeout) if self.write_starts else None

    async def _click_window(self, started_at):
        """Require that the recorded start followed this trusted click."""
        if started_at is None:
            return False
        try:
            window = await self.evaluate("attachment_write_window", min(1, self.gate.timeout))
        except Exception:
            window = None
        if (not isinstance(window, dict) or window.get("open_called") is not False
                or type(clicked_at := window.get("click_at_ms")) not in (int, float)
                or not math.isfinite(clicked_at) or not 0 < clicked_at < started_at or not self._before_open()):
            return False
        return True

    async def write_request(self, event, parsed, category, receipt):
        """Continue one native write only after reserving its own route charge."""
        gate = self.gate
        path, request = parsed.path, event["request"]
        receipt.update(stage=STAGE, category=writes.CATEGORY, path=path if path in writes.PATHS else "/:part")
        self.last_activity = gate.clock()

        async def deny(reason):
            if (self._before_open() and len(self.parent_refusals) < 16
                    and request["url"] == gate.origin + path and path in writes.PATHS):
                self.parent_refusals.append({"sequence": receipt["sequence"], "path": path, "exact_path": path,
                                             "method": request["method"], "reason": reason, "category": writes.CATEGORY,
                                             "reference_matches": None})
            await self._deny(event, receipt, reason)

        if (path not in writes.PATHS or request["url"] != gate.origin + path or receipt["redirected"]
                or request["method"] != "POST" or event["resourceType"].lower() not in ("xhr", "fetch")
                or event.get("frameId") != self.root or category != "configuration"):
            reason = REASON + "preopen_write_scope_refused"
        elif not self.plan.preopen_writes:
            reason = REASON + "preopen_write_approval_missing"
        elif not self._before_open() or not self.mouse_release_started:
            reason = REASON + "preopen_write_outside_click"
        elif not gate.check_control():
            reason = gate.reason
        elif path in self.write_receipts:
            reason = REASON + "preopen_write_limit"
        else:
            reason = None
        if reason:
            return await deny(reason)
        started_at = await self._request_started(event, path)
        if started_at is None:
            return await deny(REASON + "preopen_write_start_unverified")

        serial = await gate._acquire()
        try:
            if not serial or not await gate._spacing() or not gate.check_control():
                return await deny(gate.reason or REASON + "not_admitting")
            if path in self.write_receipts:
                return await deny(REASON + "preopen_write_limit")
            if not self._before_open():
                return await deny(REASON + "preopen_write_outside_click")
            if not await self._click_window(started_at):
                return await deny(REASON + "preopen_write_outside_click")
            if not gate.check_control() or not gate._budget_available():
                return await deny(gate.reason or LIMIT)

            gate._reserve(**receipt)
            item = {"role": "preopen_write", "method": "POST", "exact_path": path, "approval_ref": writes.APPROVAL_REF,
                    "sequence": receipt["sequence"], "request_number": gate.reserved, "http_status": None,
                    "business_status": None, "response_shape": {"type": "not_read"}}
            self.write_receipts[path] = item  # Charged writes, including unknown ones, cannot be retried in this click.
            outcome, reason, status = await self._continue_and_wait(event["requestId"], item)
            item.update(outcome=outcome, reason=reason, http_status=status)
            gate._finish(receipt["sequence"], outcome, reason, status)
        finally:
            self.last_activity = gate.clock()
            if serial:
                gate.last_end = self.last_activity
                gate._serial.release()

    async def _popup_parent_admission(self, event, parsed, category, resource, same_origin, auth):
        gate, request = self.gate, event["request"]
        if not self.admitting or self.opened or self.popup.target is not None:
            return REASON + "parent_not_admitting", None, None
        if not same_origin or parsed.username is not None:
            return REASON + "off_origin", None, None
        if gate.is_login_route(parsed):
            gate.stop("observation_login_route", source="request_handler")
            return gate.reason, None, None
        if auth:
            if parsed.path not in platform.GATE_AUTH_PATHS:
                return REASON + "parent_auth_route_unregistered", None, None
            if (event.get("frameId") != self.root or "redirectedRequestId" in event or parsed.fragment
                    or category not in ("auth", "background") or resource not in ("xhr", "fetch")
                    or request["method"] != "POST"):
                return REASON + "parent_scope_refused", None, None
            if parsed.path in self.parent_auth_paths:
                return REASON + "parent_auth_limit", None, None
            try:
                status = await self.evaluate("attachment_action_status", min(1, gate.timeout))
            except Exception:
                status = None
            if not isinstance(status, dict) or status.get("trusted_click") is not True or status.get("open_called") is not False:
                return REASON + "parent_action_unverified", None, None
            if not self.admitting or self.opened or self.popup.target is not None:
                return REASON + "parent_not_admitting", None, None
            if not gate._budget_available():
                return LIMIT, None, None
            self.parent_auth_paths.add(parsed.path)
            return None, None, parsed.path
        if (event.get("frameId") != self.root or "redirectedRequestId" in event or parsed.fragment
                or category not in ("attachment", "configuration") or resource not in ("xhr", "fetch")
                or request["method"] not in ("GET", "POST")):
            return REASON + "parent_scope_refused", None, None
        if self.plan.preopen_writes:
            return REASON + "preopen_write_route_refused", None, None  # The business slot belongs to the detail window.
        proof = _parameter_proof(request["url"], request.get("postData"), self.parent_id, self.reference)
        if self.parent_claimed or self.popup.business:
            return REASON + "parent_request_limit", proof, None
        if not proof["reference_matches"]:  # Fragments are excluded above.
            return REASON + "parent_reference_mismatch", proof, None
        try:
            status = await self.evaluate("attachment_action_status", min(1, gate.timeout))
        except Exception:
            status = None
        if not isinstance(status, dict) or status.get("trusted_click") is not True or status.get("open_called") is not False:
            return REASON + "parent_action_unverified", proof, None
        if not self.admitting or self.opened or self.popup.target is not None or self.parent_claimed or self.popup.business:
            return REASON + "parent_not_admitting", proof, None
        if not gate._budget_available():
            return LIMIT, proof, None
        self.parent_claimed = True
        self.popup.business = True  # The attachment has one business slot across both pages.
        return None, proof, None

    async def request(self, event, parsed, category, receipt):
        gate = self.gate
        request, request_id = event["request"], event["requestId"]
        resource = event["resourceType"].lower()
        same_origin, path = self._destination(request["url"])
        auth_route = auth_path(parsed.path, self.parent_id, self.reference) if self.popup and same_origin else None
        path = auth_route or path
        receipt.update(stage=STAGE, category=STAGE, path=path or "/:part")
        self.last_activity = gate.clock()
        parent = self.popup is not None
        follow = not parent and bool(self.result["requests"])
        linked = follow and self.next_url == request["url"] and request["method"] == "GET"
        proof = None
        auth_allowed = None
        auth_started_at = None
        denied = None
        if parent:
            if gate.check_control():
                denied, proof, auth_allowed = await self._popup_parent_admission(
                    event, parsed, category, resource, same_origin, auth_route)
            else:
                denied = gate.reason or REASON + "parent_not_admitting"
        elif not self.admitting or not gate.check_control():
            denied = gate.reason or REASON + "not_admitting"
        elif not same_origin:
            denied = REASON + "off_origin"
        elif gate.is_login_route(parsed):
            gate.stop("observation_login_route", source="request_handler")
            denied = gate.reason
        elif event.get("frameId") != self.root or category in ("target", "auth", "background", "telemetry"):
            denied = REASON + "scope_refused"
        elif (DETAIL.search(unquote(parsed.path)) or resource in ("document", "other")
              and not (self._file_navigation(parsed.path, category) or linked and self.next_file_address)):
            self._event("detail_page", same_origin, path)
            denied = REASON + "detail_page_blocked"
        elif resource not in ("xhr", "fetch", "document", "other") or request["method"] not in ("GET", "POST"):
            denied = REASON + "scope_refused"
        elif (follow and not linked) or (not follow and receipt["redirected"]):
            denied = REASON + "request_limit"
        elif not gate._budget_available():
            denied = LIMIT
        reference_matches = bool(proof["reference_matches"]) if proof is not None else None
        if not denied and auth_allowed is not None:
            auth_started_at = await self._request_started(event, auth_allowed)
            if auth_started_at is None:
                denied = REASON + "parent_auth_start_unverified"
        if denied:
            if parent:
                if (not self.opened and self.popup.target is None and len(self.parent_refusals) < 16
                        and same_origin and resource in ("xhr", "fetch")):
                    self.parent_refusals.append({"sequence": receipt["sequence"], "path": receipt["path"], "method": request["method"],
                                                 "reason": denied, "category": "auth" if auth_route else category,
                                                 "reference_matches": reference_matches})
                    if (self.mouse_release_started and denied == REASON + "parent_reference_mismatch"
                            and category == "configuration" and request["method"] == "POST"
                            and (exact_path := self._preopen_config_path(parsed.path))):
                        self.preopen_config_paths[receipt["sequence"]] = exact_path
            elif not follow or denied == LIMIT:
                self.result["reason"] = self.result["reason"] or denied
                self.admitting = False
            return await self._deny(event, receipt, denied)

        # Occupy the next hop synchronously. A second paused request cannot
        # borrow the slot while headers from the first are still unknown.
        self.next_url = None
        item = {"sequence": receipt["sequence"], "method": request["method"], "path": path, "resource_type": resource,
                "same_origin": True, "reference_matches": reference_matches if parent else self._ref_matches(request),
                "address_matches": follow,
                "http_status": None, "content_type": None, "has_content_disposition": None, "bytes": None}
        if auth_allowed is not None:
            receipt["category"] = "attachment_parent_auth"
            item.update(role="parent_auth", auth_path=auth_allowed)
        elif parent:
            item.update(role="parent_business", parameter_proof=proof)
            receipt["category"] = "attachment_parent_business"
        if auth_allowed is None:
            self.result["requests"].append(item)
        serial = await gate._acquire()
        try:
            if not serial or not await gate._spacing() or not self.admitting or not gate.check_control() or not gate._budget_available():
                reason = gate.reason or (LIMIT if not gate._budget_available() else REASON + "not_admitting")
                self.result["reason"] = reason
                return await self._deny(event, receipt, reason)
            if auth_allowed is not None and not await self._click_window(auth_started_at):
                return await self._deny(event, receipt, REASON + "parent_auth_outside_click")
            gate._reserve(**receipt)
            item["request_number"] = gate.reserved
            if auth_allowed is not None:
                self.parent_auth.append(item)
                self.result.setdefault("parent_auth", []).append(item)
            outcome, reason, status = await self._continue_and_wait(request_id, item)
            if auth_allowed is not None:
                item.update(outcome=outcome, reason=reason, http_status=status)
            self.result["reason"] = reason
            gate._finish(receipt["sequence"], outcome, reason, status)
        finally:
            self.last_activity = gate.clock()
            if serial:
                gate.last_end = self.last_activity
                gate._serial.release()

    async def _continue_and_wait(self, request_id, item):
        gate = self.gate
        done = asyncio.get_running_loop().create_future()
        gate.pending[request_id] = (STAGE, item, done)
        try:
            async with asyncio.timeout(gate.timeout):
                await gate._continue(request_id)
                return await done
        except (Exception, asyncio.CancelledError):
            self.admitting = False
            gate.stop("observation_unknown_request", source="request_handler")
            return "unknown", gate.reason, item["http_status"] if item.get("role") == "preopen_write" else None
        finally:
            del gate.pending[request_id]

    def _allow_address(self, url, resource, *, redirected=False, file_address=False):
        gate = self.gate
        try:
            parsed = urlsplit(url or "")
        except ValueError:
            return False
        if f"{parsed.scheme}://{parsed.netloc}" != gate.origin or not parsed.path or parsed.fragment:
            return False
        if gate.engine.province.id == "heilongjiang" and writes.reserved_route(parsed.path):
            return False
        category = gate._category_for(parsed.path, "GET", resource)
        if gate.is_login_route(parsed):
            if redirected:
                gate.stop("observation_login_route", source="request_handler")
            return False
        if category in ("target", "auth", "background", "telemetry"):
            return False
        if (DETAIL.search(unquote(parsed.path)) or redirected and resource in ("document", "other")
                and not self._file_navigation(parsed.path, category)):
            self._event("detail_page", True, self._path(parsed.path))
            return False
        self.next_url, self.next_file_address = url, file_address
        return True

    async def response(self, event, item, done):
        if item.get("role") == "preopen_write":
            return await self._write_response(event, item, done)
        gate = self.gate
        status = event.get("responseStatusCode")
        item["http_status"] = status
        outcome, reason = "finished", None
        parent = item.get("role") in ("parent_business", "parent_auth")
        try:
            headers = {field["name"].lower(): field["value"] for field in event.get("responseHeaders", ())}
            media = headers.get("content-type", "").split(";", 1)[0].strip().lower()
            disposition = headers.get("content-disposition", "").split(";", 1)[0].strip().lower()
            item["has_content_disposition"] = "content-disposition" in headers
            item["content_type"] = media if re.fullmatch(r"[a-z0-9][a-z0-9.+-]{0,79}/[a-z0-9][a-z0-9.+-]{0,79}", media) else None
            if parent and status is None:
                gate.stop("observation_unknown_request", source="request_handler")
                outcome, reason = "unknown", gate.reason
            elif status in PROTECTED_HTTP:
                gate.stop(f"observation_http_{status}", source="request_handler")
                reason = gate.reason
            elif gate.closed:
                reason = gate.reason or REASON + "not_admitting"
            elif status in REDIRECTS:
                location = headers.get("location", "")
                url = urljoin(event["request"]["url"], location) if location else None
                # Preserve browser redirect semantics. Only a GET second hop
                # can be admitted, and only to this response's exact address.
                if parent and url and gate.is_login_route(urlsplit(url)):
                    gate.stop("observation_login_route", source="request_handler")
                if (parent or item["address_matches"]
                        or (item["method"] != "GET" and status not in (301, 302, 303))
                        or not gate._budget_available() or not self._allow_address(url, item["resource_type"], redirected=True)):
                    reason = gate.reason or REASON + "redirect_refused"
            elif status != 200:
                reason = REASON + ("response_unavailable" if status is None else "http_status")
            else:
                payload = await gate._response_body(event)
                item["bytes"] = len(payload)
                is_file = media in FILE_MEDIA or disposition == "attachment"
                if item.get("role") == "parent_auth":
                    _, _, protection = writes.response_evidence(payload, media)
                    protection = protection or gate._body_protection(event, "auth", item["path"], media, payload)
                    if protection:
                        gate.stop(protection, source="request_handler")
                        reason = gate.reason
                elif not is_file or media in ("text/html", "text/plain", "application/json", "text/json") or media.endswith("+json"):
                    protection = gate._body_protection(event, STAGE, item["path"], media, payload)
                    if protection:
                        gate.stop(protection, source="request_handler")
                        reason = protection
                if not reason:
                    if is_file and payload and parent and not _container_head(payload):
                        reason = REASON + "popup_file_container_unconfirmed"
                    elif is_file and payload:
                        self.payload, self.file_receipt = payload, item
                    elif is_file:
                        reason = REASON + "empty_file"
                    elif not parent:
                        url, file_address = _address(payload, media, event["request"]["url"])
                        if item["address_matches"] or not self._allow_address(url, item["resource_type"], file_address=file_address):
                            reason = REASON + "response_unrecognized"
        except Exception:
            reason = REASON + "response_unavailable"
        except asyncio.CancelledError:
            reason = REASON + "response_unavailable"
            raise
        finally:
            if reason:
                self.admitting = False
                self.next_url = None
            try:
                if reason or self.file_receipt is item and item["resource_type"] not in ("xhr", "fetch"):
                    await self._suppress(event)
                else:
                    await gate._continue(event["requestId"])
            except Exception:
                self.admitting = False
                self.next_url = self.payload = None
                reason = REASON + "response_release_failed"
            finally:
                if not done.done():
                    done.set_result(("stopped" if reason and outcome == "finished" else outcome, reason, status))

    async def _write_response(self, event, item, done):
        gate = self.gate
        status = item["http_status"] = event.get("responseStatusCode")
        outcome, reason = "finished", None
        try:
            headers = {field["name"].lower(): field["value"] for field in event.get("responseHeaders", ())}
            if status is None:
                gate.stop("observation_unknown_request", source="request_handler")
                outcome, reason = "unknown", gate.reason
            elif status in REDIRECTS:
                item["response_shape"] = {"type": "redirect", "has_location": bool(headers.get("location"))}
                if location := headers.get("location"):
                    if gate.is_login_route(urlsplit(urljoin(event["request"]["url"], location))):
                        gate.stop("observation_login_route", source="request_handler")
                reason = gate.reason or REASON + "preopen_write_redirect_refused"
            else:
                if status in PROTECTED_HTTP:
                    gate.stop(f"observation_http_{status}", source="request_handler")
                media = headers.get("content-type", "").partition(";")[0].strip().lower()
                payload = b"" if status in (204, 304) else await gate._response_body(event)
                code, shape, protection = writes.response_evidence(payload, media)
                item.update(business_status=code, response_shape=shape)
                if not gate.blocked:
                    evidence_media = "text/html" if shape["type"] == "html" else ""
                    protection = protection or gate._body_protection(event, STAGE, item["exact_path"], evidence_media, payload)
                    if protection:
                        gate.stop(protection, source="request_handler")
                reason = gate.reason or (REASON + "preopen_write_http_status" if not 200 <= status < 300 else None)
        except Exception:
            reason = gate.reason or REASON + "preopen_write_response_unavailable"
        except asyncio.CancelledError:
            reason = gate.reason or REASON + "preopen_write_response_unavailable"
            raise
        finally:
            try:
                if reason:
                    self.admitting = False
                    self.result["reason"] = reason
                    await self._suppress(event)
                else:
                    await gate._continue(event["requestId"])
            except Exception:
                self.admitting = False
                gate.stop("observation_unknown_request", source="request_handler")
                outcome, reason = "unknown", gate.reason
                self.result["reason"] = reason
            finally:
                if not done.done():
                    done.set_result(("stopped" if reason and outcome == "finished" else outcome, reason, status))

    async def inspect(self, evaluate, mount, controls_result):
        gate = self.gate
        self.result["reason"] = REASON + "controls_unverified"
        row = next((row for row in controls_result["rows"] if row["row"] == self.row), None)
        if not row or row["status"] != "inspected" or len(row["controls"]) != 1:
            return
        if not self.wire:
            self.result["reason"] = REASON + "wire_row_unconfirmed"
            return
        if not gate.check_control() or not gate._budget_available():
            self.result["reason"] = gate.reason or LIMIT
            return
        self.evaluate = evaluate
        control = row["controls"][0]
        handler = control.get("handler", {})
        reviewed_paths = [control.get("path"), self.plan.download_path, *handler.get("paths", ())]
        self.static_parts = {part for path in reviewed_paths if path for part in path.split("/")
                             if part and not part.startswith(":")}
        follow_popup = (gate.engine.province.id == "heilongjiang" and gate.attachment_menu.dataset == "HL236"
                        and POPUP_PATH in handler.get("paths", ()) and "window_open" in handler.get("signals", ()))
        if self.plan.preopen_writes and not follow_popup:
            self.result["reason"] = REASON + "popup_scope_unverified"
            return
        self.existing_pages = set(gate.page.context.pages)
        try:
            async with asyncio.timeout(gate.timeout):
                root = (await gate.session.send("Page.getFrameTree"))["frameTree"]["frame"]
                self.root = root["id"]
                if not gate.navigation_registration.same_route(root["url"] + root.get("urlFragment", ""),
                                                               gate.attachment_menu.request["frame"], gate.origin):
                    self.result["reason"] = REASON + "frame_unproven"
                    return
                gate.session.on("Page.windowOpen", self.window_open)
                gate.page.on("popup", self._popup)
                self.context_guard = True
                await gate.session.send("Page.enable")
                await gate.page.context.route("**/*", self._context_route)
                if follow_popup:
                    self.popup = AttachmentPopup(self)
                    self.result["popup"] = self.popup.receipt
                    await self.popup.arm()
                    self.write_starts = writes.WriteStarts(
                        gate.origin, self.root, root.get("loaderId"),
                        paths=(*writes.PATHS, *platform.GATE_AUTH_PATHS))
                    gate.session.on("Network.requestWillBeSent", self.write_starts.observe)
                    await gate.session.send("Network.enable", {"maxPostDataSize": 0})
        except Exception:
            self.result["reason"] = REASON + "guard_unavailable"
            return
        if not gate.check_control() or not gate._budget_available():
            self.result["reason"] = gate.reason or LIMIT
            return
        self.active, self.admitting = True, True
        self.last_activity = gate.clock()
        self.result["reason"] = None
        try:
            action = await evaluate(STAGE, gate.timeout, expectedMount=mount, attachmentPlan=self.plan.controls, wireRow=self.wire,
                                    **({"attachmentPopup": {"path": POPUP_PATH, "named": self.existing_pages == {gate.page},
                                                            "preopenWrites": self.plan.preopen_writes}}
                                       if follow_popup else {}))
            if isinstance(action, dict) and action.keys() == {"x", "y"} and all(type(v) is int and 0 <= v < 16384 for v in action.values()):
                if not gate.check_control() or not gate._budget_available():
                    self.result["reason"] = gate.reason or LIMIT
                    self.admitting = False
                    return
                async with asyncio.timeout(gate.timeout):
                    for kind, buttons in (("mousePressed", 1), ("mouseReleased", 0)):
                        if kind == "mouseReleased":
                            self.mouse_release_started = True
                        await gate.session.send("Input.dispatchMouseEvent", dict(action, type=kind, button="left",
                                                                                buttons=buttons, clickCount=1))
                    await self.read_action_status()
                action = "clicked" if self.action_status and self.action_status["trusted_click"] else "control_hit_unconfirmed"
        except Exception:
            action = "click_failed"
        if action not in ("clicked", "already_clicked", "control_not_unique", "control_changed", "control_disabled", "guard_unavailable",
                          "wire_row_unconfirmed", "view_unconfirmed", "table_unconfirmed", "rows_unavailable",
                          "row_ownership_unconfirmed", "control_hit_unconfirmed"):
            action = "click_failed"
        self.result["click"] = action
        if action != "clicked":
            self.admitting = False
            self.result["reason"] = REASON + action
            return
        deadline = gate.clock() + gate.timeout * 2 + gate.interval
        while gate.check_control() and gate.clock() < deadline:
            await asyncio.sleep(min(0.1, max(0, deadline - gate.clock())))
            await self.read_events("attachment_events")
            events = self.result["events"]
            if self.popup:
                terminal = self.file_receipt or self.popup.reason or not self.popup.cdp.live or (
                    self.plan.preopen_writes and self.result["reason"])
            else:
                terminal = self.file_receipt or self.result["reason"] or any(e["kind"] in ("blob", "new_tab", "detail_page") for e in events)
            if terminal and not (gate.pending or self.popup and self.popup.pending) and gate.clock() - self.last_activity >= 1:
                break
            if not (self.result["requests"] or self.write_receipts) and gate.clock() - self.last_activity >= gate.timeout:
                break
        self.admitting = False

    async def read_events(self, phase):
        try:
            rows = await self.evaluate(phase, min(1, self.gate.timeout))
        except Exception:
            if phase == "attachment_cleanup":
                self._event("page_cleanup_failed")
            return
        if not isinstance(rows, list) or len(rows) > 16:
            return
        for entry in rows[len(self.events_from_page):]:
            if (isinstance(entry, dict) and entry.get("kind") in ("blob", "detail_page", "repeat_click", "popup_limit", "popup_off_origin",
                                                                 "popup_path_refused", "control_hit_refused", "popup_without_trusted_click")
                    and (entry.get("same_origin") is None or type(entry["same_origin"]) is bool)
                    and (entry.get("path") is None or isinstance(entry["path"], str) and PATH_PATTERN.fullmatch(entry["path"]))):
                self._event(entry["kind"], entry.get("same_origin"), entry.get("path"))
        self.events_from_page = rows

    async def read_action_status(self):
        try:
            status = await self.evaluate("attachment_action_status", min(1, self.gate.timeout))
        except Exception:
            return
        flags = {"trusted_click", "open_called", "open_accepted", "noopener"}
        optional = {"popup_handle", "activation_at_open"}
        if (isinstance(status, dict) and status.keys() == flags | optional
                and all(type(status[key]) is bool for key in flags)
                and all(status[key] is None or type(status[key]) is bool for key in optional)):
            self.action_status = self.result["action"] = status

    def _popup_outcome(self):
        popup, action = self.popup, self.action_status or {}
        if popup.start["target_created"] or popup.target is not None:
            return "attached" if popup.start["guard_ready"] else "opened_unattached"
        if (action.get("open_accepted") and action.get("popup_handle") is False
                and not action.get("noopener") and not popup.opened.is_set()):
            return "popup_blocked"
        if action.get("trusted_click") and action.get("open_called") is False and self.parent_refusals:
            return "parent_request_refused_before_open"
        if action.get("open_called"):
            return "open_without_target"
        return "window_open_not_observed"

    async def finish(self):
        self.admitting = False
        if not self.context_guard:
            return
        if self.write_starts:
            self.gate.session.remove_listener("Network.requestWillBeSent", self.write_starts.observe)
            self.write_starts = None
        if self.active:
            await self.read_action_status()
        if self.popup:
            await self.popup.finish()
            outcome = self._popup_outcome()
            if outcome == "parent_request_refused_before_open":
                # Reuse the action receipt; an extra page evaluation could affect user activation.
                for refusal in self.parent_refusals:
                    if exact_path := self.preopen_config_paths.get(refusal["sequence"]):
                        refusal["exact_path"] = exact_path
            self.popup.receipt.update(outcome=outcome, guard_reason=self.popup.reason,
                                      parent_refusals=self.parent_refusals, parent_auth=self.parent_auth)
            if (self.popup.start["target_created"] and not self.popup.closed) or self.popup.rejected:
                self._event("popup_cleanup_failed")
        if self.active:
            await self.read_events("attachment_cleanup")
        self.gate.page.remove_listener("popup", self._popup)
        self.gate.session.remove_listener("Page.windowOpen", self.window_open)
        await self.gate.page.context.unroute("**/*", self._context_route)
        if self.result["click"] != "clicked":
            if self.plan.preopen_writes and self.popup:
                self._write_outcome()
            return
        kinds = {event["kind"] for event in self.result["events"]}
        if "blob" in kinds and not self.popup:
            self.result.update(mechanism="blob", reason=REASON + "generated_file_not_saved")
        elif self.payload is not None:
            mechanism = ("same_origin_direct" if self.file_receipt.get("role") == "parent_business" else
                         "window_open_response" if self.popup else
                         "address_then_download" if self.file_receipt["address_matches"] else "same_origin_direct")
            digest = hashlib.sha256(self.payload).hexdigest()
            original = Path("evidence", "navigation_inspections", self.gate.log.run, "attachments", digest)
            try:
                save_bytes(self.gate.engine.instance / original, self.payload)
            except OSError:
                self.result["reason"] = REASON + "evidence_write_failed"
            else:
                reason = (REASON + "popup_cleanup_failed" if self.popup and (
                    self.popup.target is not None and not self.popup.closed or self.popup.rejected) else None)
                self.result.update(mechanism=mechanism, reason=reason, original={"path": original.as_posix(), "sha256": digest,
                                    "bytes": len(self.payload), "sequence": self.file_receipt["sequence"],
                                    "container_head": _container_head(self.payload)})
        elif self.popup:
            outcome = self.popup.receipt["outcome"]
            reason = (REASON + outcome if outcome in ("popup_blocked", "parent_request_refused_before_open", "opened_unattached")
                      else self.popup.reason or self.result["reason"] or (
                          REASON + "popup_guard_unavailable" if self.popup.opened.is_set() and not self.popup.target
                          else REASON + "popup_reference_not_observed" if self.popup.document_ok
                          else REASON + "popup_document_not_observed"))
            if self.plan.preopen_writes and self.result["reason"]:
                reason = self.result["reason"]
            self.result.update(mechanism="window_open", reason=self.gate.reason or reason)
        elif "new_tab" in kinds:
            self.result.update(mechanism="new_tab", reason=REASON + "new_tab_blocked")
        elif "detail_page" in kinds:
            self.result.update(mechanism="detail_page", reason=REASON + "detail_page_blocked")
        elif not self.result["reason"]:
            self.result["reason"] = REASON + ("followup_missing" if self.next_url else "no_effect")
        if self.plan.preopen_writes and self.popup:
            self._write_outcome()
        self.payload = self.next_url = None

    def _write_outcome(self):
        action = self.action_status or {}
        rows = list(self.write_receipts.values())
        chain = {"approval_ref": writes.APPROVAL_REF, "requests": rows,
                 "writes_finished": sum(row["outcome"] == "finished" for row in rows),
                 "file_sequence": None, "delivery": None}
        if self.result["original"] and self.result["mechanism"] == "window_open_response":
            chain.update(outcome="original_saved", file_sequence=self.result["original"]["sequence"],
                         delivery=self.file_receipt["delivery"])
        elif self.popup.start["target_created"]:
            chain["outcome"] = "opened_no_file"
        elif action.get("open_called") or self.popup.opened.is_set() or self.opened:
            chain["outcome"] = "open_called_no_target"
        elif not rows:
            chain["outcome"] = "writes_not_sent"
        elif action.get("open_called") is False:
            chain["outcome"] = "open_not_called"
        else:
            chain["outcome"] = "open_unverified"
        self.result["preopen_writes"] = chain
