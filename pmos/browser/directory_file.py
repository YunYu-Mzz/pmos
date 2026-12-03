"""Capture the original of one gated native action via Fetch's bounded IO stream."""
from __future__ import annotations

import asyncio
import base64
from collections import defaultdict
from dataclasses import dataclass
import hashlib
import re
from urllib.parse import urlsplit

from .. import directory_file as files
from ..directory_scan import digest
from ..platform import GATE_AUTH_PATHS, NATIVE_BACKGROUND_PATHS
from .observation import request_structure
from .sampling import GUARD_REQUEST_GONE
from .transport import _FIND

CHUNK = 64 * 1024
OUTSIDE = "directory_file_request_outside_scope"
UNKNOWN = "directory_file_response_unknown"
REDIRECT = "directory_file_redirect_refused"
MOUNT = "directory_file_active_view_unverified"

# Run synchronously in the current component. Recheck the model, pager, parent
# row and uniquely matched original control in the same turn as the click.
CLICK = "args => {" + _FIND + r"""
  const config = args.view;
  const vm = pmosOne(config.component, config.match);
  const read = (value, field) => field.split('.').reduce((obj, key) => obj?.[key], value);
  const visible = e => e?.isConnected && e.getClientRects().length && getComputedStyle(e).visibility === 'visible' &&
    !e.closest('[hidden],[inert],[aria-hidden="true"]');
  if (location.href !== args.frame_url || !visible(vm.$el)) return false;
  if (!Object.entries(config.model).every(([k, v]) => JSON.stringify(read(vm, k)) === JSON.stringify(v))) return false;
  if (config.page_size !== null && (read(vm, config.fields.page) !== config.page ||
                                     read(vm, config.fields.size) !== config.page_size)) return false;
  if (config.fields.total && read(vm, config.fields.total) !== args.total) return false;
  const rows = read(vm, config.fields.rows);
  const ids = row => config.id_fields.map(field => read(row, field));
  if (!Array.isArray(rows) || rows.length > (config.page_size ?? 10000) ||
      JSON.stringify(rows.map(ids)) !== JSON.stringify(args.visible_ids)) return false;
  let refs = read(rows[args.row_position], args.attachment_field);
  if (typeof refs === 'string') { try { refs = JSON.parse(refs); } catch { return false; } }
  const ref = Array.isArray(refs) && refs[args.reference_position];
  if (!ref || read(ref, args.id_field) !== args.reference ||
      args.version_field && read(ref, args.version_field) !== args.version) return false;
  const action = args.action;
  const roots = [...vm.$el.querySelectorAll(action.root)].filter(visible);
  if (vm.$el.matches(action.root)) roots.push(vm.$el);
  if (roots.length !== 1) return false;
  const parents = [...roots[0].querySelectorAll(action.row)].filter(e => visible(e) &&
    action.parent_attributes.every((key, index) => e.getAttribute(key) === String(args.parent[index])));
  if (parents.length !== 1) return false;
  const controls = [...parents[0].querySelectorAll(action.control)].filter(e => visible(e) &&
    e.closest(action.row) === parents[0] && !e.disabled && e.getAttribute('aria-disabled') !== 'true' &&
    e.getAttribute(action.reference_attribute) === String(args.reference) &&
    (!action.version_attribute || e.getAttribute(action.version_attribute) === String(args.version)));
  if (controls.length !== 1) return false;
  const control = controls[0];
  if (control.tagName === 'A') {
    const target = control.getAttribute('target') ?? document.querySelector('base[target]')?.getAttribute('target');
    if (target && target !== '_self' || control.hasAttribute('ping') || !control.hasAttribute('href')) return false;
    const url = new URL(control.href);
    if (args.method !== 'GET' || url.origin !== location.origin || url.username || url.password ||
        url.hash || url.pathname !== args.path || [...url.searchParams].length !== Object.keys(args.query).length ||
        !Object.entries(args.query).every(([k, v]) => url.searchParams.getAll(k).length === 1 && url.searchParams.get(k) === v))
      return false;
  } else if (control.tagName !== 'BUTTON' || control.type !== 'button') return false;
  control.click();
  return true;
}"""


async def browser_frame(session, frame):
    info = await session.send("Page.getFrameTree")
    matches = []

    def walk(tree):
        node = tree["frame"]
        if node["url"] + node.get("urlFragment", "") == frame.url:
            matches.append(node["id"])
        for child in tree.get("childFrames", ()):
            walk(child)

    walk(info["frameTree"])
    if len(matches) == 1:
        return matches[0]
    return None


@dataclass(frozen=True)
class Answer:
    status: int | None
    media: str
    length: int | None
    payload: bytes
    bytes_received: int
    reason: str | None = None


async def read_answer(session, event, limit):
    """Only complete identity-encoded responses become originals. No eager body API."""
    status = event["responseStatusCode"]
    headers = defaultdict(list)
    for header in event.get("responseHeaders", ()):
        headers[header["name"].lower()].append(header["value"])
    media = headers.get("content-type", [""])[0].partition(";")[0].strip().lower()
    media = media if files.MEDIA.fullmatch(media) else ""
    length = None
    reason = None
    if "content-length" in headers:
        values = headers["content-length"]
        if len(values) == 1 and re.fullmatch(r"[0-9]{1,18}", values[0]):
            length = int(values[0])
        else:
            reason = "directory_file_content_length_invalid"
    if 300 <= status < 400 or event.get("redirectedRequestId") or "location" in headers:
        reason = REDIRECT
    elif "content-encoding" in headers and [v.lower() for v in headers["content-encoding"]] != ["identity"]:
        reason = "directory_file_content_encoding_unreviewed"
    elif status == 206 or "content-range" in headers:
        reason = "directory_file_partial_response"
    elif length is not None and length > limit:
        reason = "directory_file_size_limit"
    elif status in (204, 205):
        reason = "directory_file_empty"
    if reason:
        return Answer(status, media, length, b"", 0, reason)
    stream = (await session.send("Fetch.takeResponseBodyAsStream", {"requestId": event["requestId"]}))["stream"]
    buffer = bytearray()
    try:
        while len(buffer) < limit:
            size = min(CHUNK, limit - len(buffer))
            chunk = await session.send("IO.read", {"handle": stream, "size": size})
            data = chunk.get("data", "")
            if not isinstance(data, str) or len(data) > 4 * ((size + 2) // 3):
                raise ValueError("directory_file_stream_invalid")
            data = base64.b64decode(data, validate=True) if chunk.get("base64Encoded") else data.encode("ascii")
            if len(data) > size:
                raise ValueError("directory_file_stream_invalid")
            buffer.extend(data)
            if chunk["eof"] is True:
                if length is not None and len(buffer) != length:
                    return Answer(status, media, length, b"", len(buffer), "directory_file_truncated")
                return Answer(status, media, length, bytes(buffer), len(buffer))
            if not data:
                raise ValueError("directory_file_stream_progress_unknown")
        return Answer(status, media, length, b"", len(buffer), "directory_file_size_limit")
    finally:
        async with asyncio.timeout(3):
            await session.send("IO.close", {"handle": stream})


class Capture:
    def __init__(self, gate, target, frame, frame_id, rule, byte_limit):
        self.gate, self.target, self.frame, self.frame_id = gate, target, frame, frame_id
        self.frame_url = frame.url
        self.rule, self.byte_limit = rule, byte_limit
        self.request = self.sequence = self.network_id = self.answer = self.reason = self.status = None
        self.observed_network_id = None
        self.done = asyncio.Event()
        self.click_checked = asyncio.Event()
        self.clicked = False
        self.armed = False

    def matches(self, request):
        return (not self.gate._worker(request) and request.frame is self.frame and request.frame.page is self.gate.page
                and not self.frame.is_detached() and self.frame.url == self.frame_url
                and request.redirected_from is None and self.target.matches_url(request.url, request.method)
                and self.target.matches_body(request.post_data))

    def observe(self, event):
        if not self.armed or event.get("frameId") != self.frame_id:
            return
        request = event.get("request", {})
        url, method = request.get("url"), request.get("method")
        if not isinstance(url, str) or not self.target.matches_url(url, method):
            return
        request_id = event.get("requestId")
        if not request_id or self.observed_network_id is not None or event.get("redirectResponse") is not None:
            self.reason = OUTSIDE
        else:
            self.observed_network_id = request_id

    async def forward(self, route, menu, sequence):
        gate, request = self.gate, route.request
        path = urlsplit(request.url).path
        if path != self.target.path and path in (NATIVE_BACKGROUND_PATHS | gate.background_paths | gate.telemetry_paths
                                                 | gate.TELEMETRY_PATHS):
            return await gate._abort(route, menu, sequence, reason="directory_file_background_suppressed")
        if not self.armed or self.request is not None or self.reason is not None or not self.matches(request):
            if self.armed:
                self.reason = OUTSIDE
                if self.sequence is None:
                    self.done.set()
            return await gate._abort(route, menu, sequence, reason=OUTSIDE)
        self.request = request
        await self.click_checked.wait()
        if not self.clicked or not self.armed:
            return await gate._abort(route, menu, sequence, reason="directory_file_native_control_unverified")
        acquired = await gate._acquire()
        try:
            # State, time and budgets can change between the DOM check and the send.
            if not acquired or self.reason or getattr(request, "failure", None) or not gate._admit_business():
                self.reason = self.reason or gate.reason or gate.refusal or "directory_file_not_sent"
                return await gate._abort(route, menu, sequence, reason=self.reason)
            batch = self.rule["batch"]["approval_sha256"]
            maximum = files.limits(self.rule)["max_requests"]
            if not files.request_slot(gate.engine.ledger.db, batch, maximum):
                self.reason = files.BATCH_LIMIT
                return await gate._abort(route, menu, sequence, reason=self.reason)
            gate.record("business_request", **menu, sequence=sequence, **request_structure(request),
                        directory_file_batch=batch, directory_file_max_requests=maximum)
            self.sequence = sequence
            gate._count("business", menu)
            gate.inflight += 1
            gate.max_inflight = max(gate.max_inflight, gate.inflight)
            try:
                async with asyncio.timeout(files.limits(self.rule)["timeout_seconds"]):
                    await route.continue_()
                    await self.done.wait()
            except (Exception, asyncio.CancelledError):
                self.reason = UNKNOWN
                self.done.set()
            finally:
                gate.inflight -= 1
            gate.last_end = gate.clock()
            if self.answer is None:
                gate.stop(UNKNOWN, source="request_handler")
                gate.record("business_response", **menu, sequence=sequence, outcome="unknown", reason=gate.reason or UNKNOWN,
                            http_status=self.status, source="request_handler", finish_confirmed=False, response_complete=False)
                return
            answer = self.answer
            state, reason, protection = files.verdict(answer.status, answer.media, answer.payload, answer.reason)
            if self.reason or gate.blocked and protection is None:
                state = "isolated" if answer.payload else "rejected"
                reason = self.reason or gate.reason
                if reason == GUARD_REQUEST_GONE:
                    reason = protection or (gate.reason if gate.blocked else reason)
            if protection:
                gate.stop(protection, source="request_handler")
            proof = {"run": gate.log.run, "sequence": sequence, "method": request.method, "path": path,
                     "request_sha256": self.target.request_sha, "native_response": self.network_id,
                     "http_status": answer.status, "media_type": answer.media, "content_length": answer.length,
                     "sha256": hashlib.sha256(answer.payload).hexdigest() if answer.payload else None,
                     "bytes_received": answer.bytes_received, "state": state, "reason": reason}
            gate.record("business_response", **menu, sequence=sequence, outcome="finished" if state == "linked" else "stopped",
                        http_status=answer.status, reason=protection or reason, source="request_handler",
                        finish_confirmed=answer.reason is None, response_complete=answer.reason is None,
                        directory_file_wire=proof)
        finally:
            if acquired:
                gate._serial.release()
            self.done.set()

    async def capture(self, session, event, classify_gone):
        """Only Fetch may supply bytes. The route must already have reserved its charge."""
        request = event["request"]
        if self.sequence is None or self.request is None or self.network_id is not None:
            return False
        try:
            same_url = request["url"] == self.request.url and request["method"] == self.request.method
        except KeyError:
            return False
        network_id = event.get("networkId")
        if (not same_url and (not network_id or network_id != self.observed_network_id)
                or event.get("responseErrorReason") == "BlockedByClient"):
            return False
        gate = self.gate
        request_id = dict(requestId=event["requestId"], errorReason="BlockedByClient")
        answer = None
        status = event.get("responseStatusCode")
        terminal = classify_gone is not None and status is None and event.get("responseErrorReason") == "Aborted"
        bound = False
        try:
            # A CDP event from a different frame, a second hop, or an unbound
            # request cannot be offered to the response/archive code.
            if (not same_url or event.get("frameId") != self.frame_id or not network_id or network_id != self.observed_network_id
                    or (not terminal and (event.get("responseErrorReason") or type(status) is not int or not 100 <= status <= 599))
                    or not self.matches(self.request)
                    or ("postData" in request and not self.target.matches_body(request["postData"]))):
                self.reason = OUTSIDE
                return True
            bound, self.status = True, status
            self.network_id = digest([gate.log.run, network_id, event["requestId"], self.frame_id])
            if terminal:
                return True
            if status in (401, 403, 412, 429):
                gate.stop(f"observation_http_{status}", source="request_handler")
            async with asyncio.timeout(files.limits(self.rule)["timeout_seconds"]):
                answer = await read_answer(session, event, self.byte_limit)
        except (Exception, asyncio.CancelledError):
            self.reason = UNKNOWN
        finally:
            # Fetch's stream is consumed by the archive. Cancelling this paused
            # response keeps Chrome from following a redirect or issuing another
            # download. Do not invent a fulfillment response to supply bytes.
            try:
                async with asyncio.timeout(min(3, files.limits(self.rule)["timeout_seconds"])):
                    await session.send("Fetch.failRequest", request_id)
            except (Exception, asyncio.CancelledError) as error:
                if (bound and self.reason is None and classify_gone is not None
                        and await classify_gone("Fetch.failRequest", error)):
                    self.reason = GUARD_REQUEST_GONE
                    if answer is None:
                        answer = Answer(status, "", None, b"", 0, GUARD_REQUEST_GONE)
                else:
                    gate.stop("directory_file_capture_cleanup_unknown", source="browser_guard")
                    answer = None
            self.answer = answer
            self.done.set()
        return True
