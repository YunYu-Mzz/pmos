"""Observe one native HL236 detail window without widening request admission."""
from __future__ import annotations

import asyncio
from collections import Counter, defaultdict, deque
import hashlib
import json
import re
from urllib.parse import parse_qsl, unquote, urldefrag, urljoin, urlsplit

from . import platform, production_ownership
from .browser.popup_cdp import PopupCDP, request_frame
from .production_attachment_writes import reserved_route
from .production_candidates import LIMIT

STAGE = "attachment_file"
REASON = "candidate_attachment_file_"
FILE_MEDIA = frozenset({"application/pdf", "application/x-pdf", "application/msword", "application/vnd.ms-word",
                        "application/vnd.ms-excel", "application/zip", "application/x-zip-compressed", "application/octet-stream",
                        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"})
ADDRESS_KEYS = ("url", "downloadUrl", "fileUrl", "filePath", "downloadPath", "address", "data", "result")
FILE_ADDRESS_KEYS = frozenset({"downloadUrl", "fileUrl", "filePath", "downloadPath"})
REDIRECTS = (301, 302, 303, 307, 308)
PROTECTED_HTTP = (401, 403, 412, 429)
POPUP_PATH = "/pxf-settlement-outnetpub/nwBasicInfo"
FIELD_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,63}")
PAGE_FILTER = [{"type": "page"}, {"exclude": True}]
AUTO_ATTACH = {"autoAttach": True, "waitForDebuggerOnStart": True, "flatten": True, "filter": PAGE_FILTER}
AUTH_PREFIX = "/px-common-authcenter/"
AUTH_SEGMENT = re.compile(r"[a-zA-Z][a-zA-Z-]{0,31}|v[0-9]{1,2}")


def auth_path(path, *private_values):
    """Show auth route names only, masking opaque or parameter-like segments."""
    if path in platform.GATE_AUTH_PATHS:
        return path
    if unquote(path).lower().startswith(AUTH_PREFIX):
        parts = path.split("/")
        return AUTH_PREFIX + "/".join(part if AUTH_SEGMENT.fullmatch(part) and part not in private_values
                                      else ":part" for part in parts[2:10])
    return None


def _identity(value):
    return type(value) is str and bool(value.strip()) and len(value) <= 1024 or type(value) is int and abs(value) < 2**53


def _address(payload, media, base):
    """Read one unambiguous address from a native response, in memory only."""
    if len(payload) > 65536:
        return None, False
    try:
        if media == "text/plain":
            value = payload.decode("utf-8").strip()
        elif media in ("application/json", "text/json") or media.endswith("+json"):
            value = json.loads(payload, object_pairs_hook=production_ownership._json_fields)
        else:
            return None, False
    except (ValueError, RecursionError):
        return None, False
    found = {}

    def collect(item, depth, file_address=False):
        if depth > 4:
            return
        if isinstance(item, dict):
            for key in ADDRESS_KEYS:
                collect(item.get(key), depth + 1, key in FILE_ADDRESS_KEYS)
        elif (isinstance(item, str) and len(item) <= 4096 and not re.search(r"[\x00-\x20\x7f\\]", item)
              and item.startswith(("/", "https://", "http://"))):
            try:
                url = urljoin(base, item)
                found[url] = found.get(url, False) or file_address
            except ValueError:
                pass

    collect(value, 0)
    return next(iter(found.items())) if len(found) == 1 else (None, False)


def _container_head(payload):
    for magic, label in ((b"%PDF-", "%PDF"), (b"PK\x03\x04", "PK"),
                         (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", "OLE")):
        if payload.startswith(magic):
            return label
    return None


def _parameter_proof(url, body, parent, reference):
    """Record field names and full value matches, never parameter values."""
    parsed = urlsplit(url)
    proof = {"query_names": [], "fragment_query_names": [], "parent_matches": [], "reference_matches": []}

    def match(value, location):
        if _identity(value):
            if str(value) == parent and location not in proof["parent_matches"]:
                proof["parent_matches"].append(location)
            if str(value) == reference and location not in proof["reference_matches"]:
                proof["reference_matches"].append(location)

    def field(name):
        return name if FIELD_NAME.fullmatch(name) and name not in (parent, reference) else ":field"

    def fields(text, source, names=None):
        try:
            pairs = parse_qsl(text, keep_blank_values=True, max_num_fields=64, errors="strict")
        except ValueError:
            return
        occurrences = Counter(name for name, _ in pairs)
        for name, value in pairs:
            safe = field(name)
            if names is not None and safe not in names:
                names.append(safe)
            if occurrences[name] == 1:
                match(value, source + "." + safe)

    fields(parsed.query, "query", proof["query_names"])
    fields(parsed.fragment.partition("?")[2], "fragment", proof["fragment_query_names"])
    if isinstance(body, str) and body and len(body) <= 65536:
        if body.lstrip().startswith(("{", "[")):
            try:
                value = json.loads(body, object_pairs_hook=production_ownership._json_fields)
            except (ValueError, RecursionError):
                return proof

            def visit(value, location, depth):
                if depth > 8:
                    return
                if isinstance(value, dict):
                    for key, item in value.items():
                        visit(item, location + "." + field(key), depth + 1)
                elif isinstance(value, list):
                    for item in value:
                        visit(item, location + "[]", depth + 1)
                else:
                    match(value, location)

            visit(value, "json", 0)
        else:
            fields(body, "form")
    return proof


class AttachmentPopup:
    def __init__(self, inspection):
        self.inspection, self.gate = inspection, inspection.gate
        self.cdp = PopupCDP(self.event, self.gate.timeout)
        self.opener = self.opener_session = self.target = self.session = None
        self.existing = set()
        self.created = set()
        self.rejected = set()
        self.rejected_sessions = set()
        self.open_url = None
        self.opened = asyncio.Event()
        self.pending = {}
        self.context_frame = None
        self.permits = defaultdict(deque)
        self.permit_changed = asyncio.Event()
        self.document_seen = self.document_ok = self.business = self.file_captured = False
        self.closed = self.closing = False
        self.reason = None
        self.start = {"mode": None, "target_created": False, "waiting_for_debugger": False,
                      "guard_ready": False, "document_paused": False}
        self.receipt = {"path": POPUP_PATH, "start": self.start, "open_parameters": None, "load_chain": [], "closed": False}

    async def arm(self):
        self.opener = (await self.gate.session.send("Target.getTargetInfo"))["targetInfo"]
        if not self.opener.get("targetId") or not self.opener.get("browserContextId"):
            raise ValueError("popup_opener_unavailable")
        await self.cdp.open(self.gate.engine.province.browser_config())
        info = (await self.cdp.send("Target.getTargetInfo", {"targetId": self.opener["targetId"]}))["targetInfo"]
        if info.get("browserContextId") != self.opener["browserContextId"]:
            raise ValueError("popup_opener_unavailable")
        current = (await self.cdp.send("Target.getTargets", {"filter": PAGE_FILTER}))["targetInfos"]
        self.existing = {item["targetId"] for item in current}
        self.opener_session = (await self.cdp.send("Target.attachToTarget", {
            "targetId": self.opener["targetId"], "flatten": True}))["sessionId"]
        await self.cdp.send("Page.enable", session_id=self.opener_session)
        await self.cdp.send("Target.setAutoAttach", AUTO_ATTACH, session_id=self.opener_session)
        # Chromium does not report every new top-level window as a related
        # target of the page session, including windows opened with noopener.
        await self.cdp.send("Target.setAutoAttach", AUTO_ATTACH)
        await self.cdp.send("Target.setDiscoverTargets", {"discover": True, "filter": PAGE_FILTER})

    def window_open(self, event):
        if self.closing or self.opened.is_set() or not self.inspection.active or not event.get("userGesture"):
            return
        if event.get("windowName", "").lower() in ("_self", "_top", "_parent"):
            return
        url = event.get("url", "")
        try:
            parsed = urlsplit(url)
        except ValueError:
            return
        if url in ("", "about:blank"):
            self.start["mode"] = "about_blank"
        elif self.same_origin(parsed) and parsed.path == POPUP_PATH:
            self.start["mode"] = "direct"
            self.open_url = url
        else:
            return
        self.opened.set()

    def same_origin(self, parsed):
        return f"{parsed.scheme}://{parsed.netloc}" == self.gate.origin and parsed.username is None

    def from_opener(self, target):
        return (target.get("openerId") == self.opener["targetId"]
                and target.get("openerFrameId") == self.inspection.root
                and target.get("browserContextId") == self.opener["browserContextId"])

    def event(self, message):
        method, event = message["method"], message["params"]
        session = message.get("sessionId")
        if method == "Page.windowOpen" and session == self.opener_session:
            self.window_open(event)
        elif method == "Target.targetCreated":
            info = event["targetInfo"]
            target = info["targetId"]
            self.created.add(target)
            if (target == self.target or self.inspection.active and self.target is None
                    and target not in self.existing and self.from_opener(info)):
                self.start["target_created"] = True
        elif method == "Target.targetDestroyed":
            target = event["targetId"]
            self.created.discard(target)
            self.rejected.discard(target)
            if target == self.target:
                self.closed = self.receipt["closed"] = True
                self.permit_changed.set()
        elif method == "Target.attachedToTarget":
            self.attach(event)
        elif method == "Target.detachedFromTarget" and event["sessionId"] == self.session:
            if not self.closing:
                self.reason = self.reason or REASON + "popup_lost"
                if self.pending:
                    self.gate.stop("observation_unknown_request", source="request_handler")
            self.permit_changed.set()
        elif method == "Target.detachedFromTarget":
            self.rejected_sessions.discard(event["sessionId"])
        elif method == "Fetch.requestPaused" and session == self.session:
            self.gate._spawn(self.paused(event))
        elif method == "Fetch.requestPaused" and session in self.rejected_sessions:
            self.gate._spawn(self.refuse_extra(session, event["requestId"]))

    def attach(self, event):
        target, session = event["targetInfo"], event["sessionId"]
        ident = target["targetId"]
        if ident in self.existing or target.get("browserContextId") != self.opener["browserContextId"]:
            if event["waitingForDebugger"]:
                self.gate._spawn(self.release_unrelated(session))
            return
        if ident == self.target or ident in self.rejected:
            return
        if not self.inspection.active or self.closing or self.target is not None or not self.from_opener(target):
            self.inspection._event("popup_limit" if self.target is not None else "popup_target_refused",
                                   *self.inspection._destination(target.get("url", "")))
            self.rejected.add(ident)
            self.rejected_sessions.add(session)
            self.gate._spawn(self.reject_target(ident, session))
            return
        self.target, self.session = ident, session
        self.start.update(target_created=ident in self.created, waiting_for_debugger=event["waitingForDebugger"])
        self.gate._spawn(self.guard(target.get("url", "")))

    async def release_unrelated(self, session):
        try:
            await self.cdp.send("Runtime.runIfWaitingForDebugger", session_id=session)
        except (TimeoutError, ValueError, OSError):
            pass  # A tab in another context can close before the debugger releases it.

    async def close_target(self, target):
        try:
            await self.cdp.send("Target.closeTarget", {"targetId": target})
        except (TimeoutError, ValueError, OSError):
            pass  # Teardown also checks for targets that remain in the context.

    async def refuse_extra(self, session, request):
        try:
            await self.cdp.send("Fetch.failRequest", {"requestId": request, "errorReason": "BlockedByClient"}, session_id=session)
        except (TimeoutError, ValueError, OSError):
            pass  # Closing the target also cancels its outstanding pauses.

    async def reject_target(self, target, session):
        try:
            # Closing a paused target can release the navigation throttle
            # before the target disappears. Intercept and cancel first.
            await self.cdp.send("Fetch.enable", {"patterns": [{"urlPattern": "*", "requestStage": "Request"}]},
                                session_id=session)
        except (TimeoutError, ValueError, OSError):
            pass
        try:
            await self.cdp.send("Page.stopLoading", session_id=session)
        except (TimeoutError, ValueError, OSError):
            pass
        await self.close_target(target)

    async def guard(self, initial_url):
        started = False
        try:
            if not self.start["waiting_for_debugger"]:
                self.reason = REASON + "popup_attached_late"
                return
            await asyncio.wait_for(self.opened.wait(), min(2, self.gate.timeout))
            if initial_url not in ("", "about:blank"):
                parsed = urlsplit(initial_url)
                if not self.same_origin(parsed) or parsed.path != POPUP_PATH:
                    self.reason = REASON + "popup_target_refused"
                    return
            # Configure the paused child before letting its renderer run.
            await self.send("Fetch.enable", {"patterns": [{"urlPattern": "*", "requestStage": stage}
                                                          for stage in ("Request", "Response")]})
            if self.closing or self.closed or not self.gate.check_control():
                return
            self.start["guard_ready"] = True
            await self.send("Runtime.runIfWaitingForDebugger")
            # Without an opener relationship in the renderer (noopener), the
            # Network command can wait for the first document to commit.
            await self.send("Network.setBypassServiceWorker", {"bypass": True})
            started = True
        except (TimeoutError, ValueError, OSError):
            self.reason = self.reason or REASON + "popup_guard_unavailable"
        finally:
            if not started and not self.closed:
                if self.start["guard_ready"]:
                    await self.close_target(self.target)
                else:
                    await self.reject_target(self.target, self.session)

    async def send(self, method, params=None):
        return await self.cdp.send(method, params, session_id=self.session)

    @staticmethod
    def _wire_key(method, url, resource):
        # Fetch.requestPaused can report XHR before the Network/Playwright
        # event has identified the same request as Fetch.
        return method, url, "xhr" if resource in ("fetch", "xhr") else resource

    async def detach_route_session(self, session):
        try:
            async with asyncio.timeout(min(2, self.gate.timeout)):
                await session.detach()
        except Exception:
            pass  # The target can be destroyed before the probe detaches.

    async def context_permit(self, request):
        """Only the selected CDP target can claim a charged popup request."""
        key = self._wire_key(request.method, request.url, request.resource_type)
        try:
            async with asyncio.timeout(min(2, self.gate.timeout)):
                frame = request_frame(request)
                if frame is None or frame.parent_frame is not None:
                    return False
                if frame is not self.context_frame:
                    session = await self.gate.page.context.new_cdp_session(frame)
                    try:
                        info = (await session.send("Target.getTargetInfo"))["targetInfo"]
                    finally:
                        # Detach can wait for the first document to commit.
                        self.gate._spawn(self.detach_route_session(session))
                    if info["targetId"] != self.target:
                        return False
                    self.context_frame = frame
                while self.cdp.live and not (self.closed or self.closing) and self.gate.check_control():
                    self.permit_changed.clear()
                    if self.permits.get(key):
                        self.permits[key].popleft()
                        if not self.permits[key]:
                            del self.permits[key]
                        return True
                    await self.permit_changed.wait()
        except Exception:
            pass  # A vanished or unidentifiable frame has no permission.
        return False

    async def paused(self, event):
        self.inspection.last_activity = self.gate.clock()
        try:
            if "responseStatusCode" in event or "responseErrorReason" in event:
                await self.response(event)
            else:
                await self.request(event)
        except (ValueError, TimeoutError, OSError):
            self.reason = self.reason or REASON + "popup_guard_failed"
            try:
                await self.send("Fetch.failRequest", {"requestId": event["requestId"], "errorReason": "BlockedByClient"})
            except (ValueError, TimeoutError, OSError):
                pass

    async def request(self, event):
        gate = self.gate
        request, request_id = event["request"], event["requestId"]
        url, method, resource = request["url"], request["method"], event["resourceType"].lower()
        parsed = urlsplit(url)
        category = gate._category_for(parsed.path, method, resource)
        document = resource == "document" and parsed.path == POPUP_PATH
        same_origin = self.same_origin(parsed)
        auth_route = auth_path(parsed.path, self.inspection.parent_id, self.inspection.reference) if same_origin else None
        role = "document" if document else "auth" if auth_route else category
        path = (parsed.path if same_origin and (document or category in ("auth", "background"))
                else auth_route or self.inspection._path(parsed.path))
        first_document = resource == "document" and not self.document_seen and event.get("frameId") == self.target
        if first_document:
            self.start["document_paused"] = True
        gate.sequence += 1
        row = {"sequence": gate.sequence, "method": method, "path": path, "stage": STAGE,
               "category": "attachment_popup_" + role, "redirected": "redirectedRequestId" in event}
        proof = None
        if self.closed:
            reason = REASON + "window_closed"
        elif self.closing or not gate.check_control() or self.reason or not self.start["guard_ready"]:
            reason = gate.reason or self.reason or REASON + "popup_not_admitting"
        elif not same_origin:
            reason = REASON + "popup_off_origin"
        elif gate.is_login_route(parsed):
            gate.stop("observation_login_route", source="request_handler")
            reason = gate.reason
        elif (event.get("frameId") != self.target or row["redirected"] or category in ("target", "telemetry")
              or reserved_route(parsed.path)):
            reason = REASON + "popup_scope_refused"
        elif document:
            reason = (None if first_document and method == "GET" and (self.open_url is None or url == urldefrag(self.open_url)[0])
                      else REASON + "popup_document_refused")
        elif not self.document_ok:
            reason = REASON + "popup_document_unconfirmed"
        elif auth_route and category not in ("auth", "background"):
            reason = REASON + "popup_auth_path_unregistered"
        elif resource != "document" and (category in ("background", "auth")
                                          or category == "static" and method in ("GET", "HEAD")):
            reason = REASON + "popup_not_admitting" if self.file_captured else None
        elif self.business:
            reason = REASON + "popup_business_limit"
        elif resource not in ("xhr", "fetch", "document", "other") or method not in ("GET", "POST"):
            reason = REASON + "popup_scope_refused"
        else:
            proof = _parameter_proof(url, request.get("postData"), self.inspection.parent_id, self.inspection.reference)
            reason = None if any(not field.startswith("fragment.") for field in proof["reference_matches"]) else REASON + "popup_reference_mismatch"
            role = "business"
            row["category"] = "attachment_popup_business"
        if not gate._budget_available():
            reason = reason or LIMIT
            self.reason = self.reason or LIMIT
        if reason is None and role == "business":
            # Claim the one business request before waiting for response pacing.
            self.business = True
        if reason:
            gate.record("candidate_navigation_request_not_sent", **row, reason=reason)
            try:
                return await self.send("Fetch.failRequest", {"requestId": request_id, "errorReason": "BlockedByClient"})
            finally:
                if first_document:
                    self.reason = self.reason or reason
                    await self.close_target(self.target)

        serial = False
        try:
            if role == "business":
                serial = await gate._acquire()
                if (not serial or not await gate._spacing() or self.closed or self.closing or self.reason
                        or not gate.check_control() or not gate._budget_available()):
                    reason = gate.reason or self.reason or (LIMIT if not gate._budget_available() else
                                                           REASON + ("window_closed" if self.closed else "popup_not_admitting"))
                    gate.record("candidate_navigation_request_not_sent", **row, reason=reason)
                    self.reason = self.reason or reason
                    return await self.send("Fetch.failRequest", {"requestId": request_id, "errorReason": "BlockedByClient"})
            gate._reserve(**row)
            item = {"sequence": row["sequence"], "request_number": gate.reserved, "role": role, "method": method,
                    "path": path, "path_sha256": hashlib.sha256(parsed.path.encode()).hexdigest(),
                    "resource_type": resource, "http_status": None}
            self.receipt["load_chain"].append(item)
            if document:
                self.document_seen = True
                self.receipt["open_parameters"] = _parameter_proof(
                    self.open_url or url + request.get("urlFragment", ""), None, self.inspection.parent_id, self.inspection.reference)
            elif proof is not None:
                item.update(parameter_proof=proof, reference_matches=True, address_matches=False)
                self.inspection.result["requests"].append(item)
            done = asyncio.get_running_loop().create_future()
            self.pending[request_id] = item, category, done
            key = self._wire_key(method, url, resource)
            self.permits[key].append(request_id)
            self.permit_changed.set()
            try:
                async with asyncio.timeout(gate.timeout):
                    await self.send("Fetch.continueRequest", {"requestId": request_id})
                    outcome, reason = await done
            except (Exception, asyncio.CancelledError):
                gate.stop("observation_unknown_request", source="request_handler")
                outcome, reason = "unknown", gate.reason
            finally:
                self.pending.pop(request_id, None)
                if request_id in self.permits.get(key, ()):
                    self.permits[key].remove(request_id)
                    if not self.permits[key]:
                        del self.permits[key]
            gate._finish(row["sequence"], outcome, reason, item["http_status"])
        finally:
            self.inspection.last_activity = gate.clock()
            if serial:
                gate.last_end = self.inspection.last_activity
                gate._serial.release()

    async def response(self, event):
        gate = self.gate
        request_id, status = event["requestId"], event.get("responseStatusCode")
        item, category, done = self.pending.get(request_id, (None, None, None))
        reason, outcome = None, "finished"
        headers = {header["name"].lower(): header["value"] for header in event.get("responseHeaders", ())}
        media = headers.get("content-type", "").partition(";")[0].strip().lower()
        try:
            if status in PROTECTED_HTTP:
                gate.stop(f"observation_http_{status}", source="request_handler")
            if item is None or status is None:
                gate.stop("observation_unknown_request", source="request_handler")
                reason, outcome = gate.reason, "unknown"
            else:
                item["http_status"] = status
                if not gate.check_control():
                    reason = gate.reason
                elif status in REDIRECTS:
                    location = urljoin(event["request"]["url"], headers.get("location", ""))
                    if gate.is_login_route(urlsplit(location)):
                        gate.stop("observation_login_route", source="request_handler")
                    if headers.get("location"):
                        item["redirect_same_origin"], item["redirect_path"] = self.inspection._destination(location)
                    reason = gate.reason or REASON + "popup_redirect_refused"
                elif item["role"] == "business":
                    reason = await self.file_response(event, item, headers, media)
                else:
                    document = item["role"] == "document"
                    if ((document or category in ("auth", "background")) and status not in (204, 304)
                            and item["method"] != "HEAD" and (media in ("text/html", "text/plain", "application/json", "text/json")
                                                              or media.endswith("+json"))):
                        payload = await gate._response_body(event, session=self)
                        if protection := gate._body_protection(event, "entry" if document else category, item["path"], media, payload):
                            gate.stop(protection, source="request_handler")
                            reason = gate.reason
                    if document:
                        self.document_ok = reason is None and 200 <= status < 300 and media == "text/html"
                        if not self.document_ok:
                            reason = reason or REASON + "popup_document_unconfirmed"
            suppress_download = item and self.inspection.file_receipt is item and item["resource_type"] in ("other", "document")
            if reason or suppress_download:
                await self.send("Fetch.failRequest", {"requestId": request_id, "errorReason": "BlockedByClient"})
            else:
                await self.send("Fetch.continueRequest", {"requestId": request_id})
        except (Exception, asyncio.CancelledError):
            if self.inspection.file_receipt is item:
                self.inspection.file_receipt = self.inspection.payload = None
            gate.stop("observation_unknown_request", source="request_handler")
            reason, outcome = gate.reason, "unknown"
        finally:
            if reason and item and item["role"] in ("document", "business"):
                self.reason = reason
            if done is not None and not done.done():
                done.set_result(("stopped" if outcome == "finished" and reason else outcome, reason))

    async def file_response(self, event, item, headers, media):
        gate = self.gate
        item.update(has_content_disposition="content-disposition" in headers,
                    content_type=media if re.fullmatch(r"[a-z0-9][a-z0-9.+-]{0,79}/[a-z0-9][a-z0-9.+-]{0,79}", media) else None)
        if item["http_status"] != 200:
            return REASON + "http_status"
        payload = await gate._response_body(event, session=self)
        item["bytes"] = len(payload)
        if head := _container_head(payload):
            item.update(container_head=head, delivery="navigation_response" if item["resource_type"] in ("other", "document")
                        else "xhr_response")
            self.inspection.payload, self.inspection.file_receipt = payload, item
            self.file_captured = True
            return None
        if protection := gate._body_protection(event, STAGE, item["path"], media, payload):
            gate.stop(protection, source="request_handler")
            return gate.reason
        if address := _address(payload, media, event["request"]["url"])[0]:
            item["address_response"] = True
            item["address_same_origin"], item["address_path"] = self.inspection._destination(address)
            return REASON + "popup_address_not_followed"
        return REASON + "popup_file_container_unconfirmed"

    async def finish(self):
        self.closing = True
        self.permit_changed.set()
        try:
            if self.existing:
                async with asyncio.timeout(min(2, self.gate.timeout)):
                    for target in await self.new_targets():
                        try:
                            await self.gate.session.send("Target.closeTarget", {"targetId": target})
                        except Exception:
                            pass  # The target might have closed by itself.
                    current = await self.new_targets()
                    self.closed = self.receipt["closed"] = (self.target not in current if self.target is not None
                                                             else self.start["target_created"] and not current)
                    self.rejected = current - {self.target}
        except Exception:
            self.inspection._event("popup_cleanup_failed")
        finally:
            await self.cdp.close()

    async def new_targets(self):
        current = (await self.gate.session.send("Target.getTargets", {"filter": PAGE_FILTER}))["targetInfos"]
        return {item["targetId"] for item in current
                if item.get("browserContextId") == self.opener["browserContextId"]} - self.existing
