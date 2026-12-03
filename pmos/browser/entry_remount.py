"""Network evidence for one owned, same-origin entry navigation."""
import asyncio
from dataclasses import dataclass, field
import hashlib
from urllib.parse import urldefrag, urlsplit
from uuid import uuid4


STATIC_ASSETS_SLOW = "entry_static_assets_slow"
ENTRY_DRAIN_TIMEOUT = "production_entry_drain_timeout"
ENTRY_DRAIN_ABORT = "production_entry_drain_not_sent"
ENTRY_COMMIT_WAIT_SECONDS = 1.5
CANCELLED_BY_NAVIGATION = "cancelled_by_navigation"
CANCELLATION_SIGNALS = ("network_canceled", "net_err_aborted")
PROGRESS_WINDOW = 15
_BOOTSTRAP_ASSET_TYPES = {"Script", "Stylesheet"}
_MAX_ASSETS = 256
_MAX_OLD_REQUESTS = 256
_MAX_CHILD_LOADERS = 256


@dataclass
class _Asset:
    receiving: bool = False
    received_bytes: int = 0
    last_byte_at: float = 0


@dataclass
class _OldRequest:
    frame: str
    signature: tuple[str, str, str, bytes | None]
    cancelled: asyncio.Event = field(default_factory=asyncio.Event)
    claimed: bool = False
    invalidated: bool = False
    status: int | None = None
    signal: str | None = None


class EntryRemount:
    def __init__(self, url, frame_id, origin, excluded_paths, clock, *, frame_tree=None, managed_reload=True):
        self.url, _ = urldefrag(url)
        self.path = urlsplit(self.url).path
        self.frame_id = frame_id
        self.origin = origin
        self.excluded_paths = excluded_paths
        self.clock = clock
        self.document_id = self.document_status = None
        self.document_seen = False
        self.assets = {}
        self.managed_reload = managed_reload
        self.navigation_id = uuid4().hex
        self.committed = False
        self._main_frame_navigated = asyncio.Event()
        self._committed_loader = None
        self.old_frames = {}
        self.detached_old_children = set()
        self._new_child_loaders = set()
        self._child_frames_changed = asyncio.Event()
        self.old_requests = {}
        self.cancellations = {}
        self.static_interceptions_gone = 0
        self._read_frames(frame_tree)

    def _read_frames(self, tree):
        if not tree:
            return
        frame = tree.get("frame", {})
        frame_id, loader, url = (frame.get(key) for key in ("id", "loaderId", "url"))
        if frame_id and loader and isinstance(url, str):
            self.old_frames[frame_id] = loader, urldefrag(url)[0]
        for child in tree.get("childFrames", ()):
            self._read_frames(child)

    def asset_document(self, frame_id, loader_id):
        if loader_id:
            if self.old_frames.get(frame_id, (None, None))[0] == loader_id:
                return "old"
            if ((frame_id == self.frame_id and loader_id == self.document_id)
                    or (frame_id, loader_id) in self._new_child_loaders):
                return "new"
        return "unknown"

    def asset_frame(self, frame_id, document):
        if frame_id and frame_id == self.frame_id:
            return "main"
        return document + "_child" if document != "unknown" else "unknown"

    def has_asset_frame(self, frame_id):
        return (frame_id == self.frame_id or frame_id in self.old_frames
                or any(child == frame_id for child, _ in self._new_child_loaders))

    def frame_detached(self, event):
        frame_id = event.get("frameId")
        if event.get("reason") == "remove" and frame_id != self.frame_id and frame_id in self.old_frames:
            self.detached_old_children.add(frame_id)

    def frame_navigated(self, event):
        frame = event.get("frame", {})
        frame_id, loader_id, parent_id = (frame.get(key) for key in ("id", "loaderId", "parentId"))
        if frame_id != self.frame_id:
            # Keep loader proof for detached children too. Parentage comes
            # from the page's frame events, never from a request's URL.
            if (self.document_commit == "matched" and frame_id and loader_id and parent_id
                    and (parent_id == self.frame_id or any(parent == parent_id for parent, _ in self._new_child_loaders))
                    and len(self._new_child_loaders) < _MAX_CHILD_LOADERS):
                self._new_child_loaders.add((frame_id, loader_id))
                self._child_frames_changed.set()
            return False
        # Only the first main-frame commit can confirm this navigation. A
        # subsequent commit on a different loader invalidates that proof.
        if (self.document_id is not None and frame.get("loaderId") == self.document_id
                and urldefrag(frame.get("url", ""))[0] == self.url):
            if not self._main_frame_navigated.is_set():
                self._committed_loader = self.document_id
        else:
            self._committed_loader = None
            if self.committed:
                self.document_id = None
        self._main_frame_navigated.set()
        self._child_frames_changed.set()
        return self._confirm_commit()

    def _confirm_commit(self):
        if (not self.committed and self.document_commit == "matched"
                and type(self.document_status) is int and 200 <= self.document_status < 300):
            self.committed = True
            return True
        return False

    @property
    def document_commit(self):
        if not self._main_frame_navigated.is_set():
            return "pending"
        if self.document_id is not None and self._committed_loader == self.document_id:
            return "matched"
        return "mismatch"

    async def wait_document_commit(self):
        try:
            async with asyncio.timeout(ENTRY_COMMIT_WAIT_SECONDS):
                await self._main_frame_navigated.wait()
        except TimeoutError:
            return "timeout"
        return self.document_commit

    async def wait_asset_frame(self, frame_id, loader_id, deadline):
        try:
            async with asyncio.timeout_at(deadline):
                await self._main_frame_navigated.wait()
                while self.document_commit == "matched" and self.asset_document(frame_id, loader_id) == "unknown":
                    self._child_frames_changed.clear()
                    await self._child_frames_changed.wait()
        except TimeoutError:
            return False
        return True

    def _track_old_request(self, event):
        network_id, frame = event.get("requestId"), event.get("frameId")
        if not network_id or not frame:
            return
        if previous := self.old_requests.pop(network_id, None):
            previous.invalidated = True  # A redirect can reuse the Network ID.
        if previous := self.cancellations.pop(network_id, None):
            previous.invalidated = True
        old = self.old_frames.get(frame)
        if not old or event.get("loaderId") != old[0] or "redirectResponse" in event:
            return
        request = event.get("request", {})
        url, method, kind = request.get("url"), request.get("method"), event.get("type")
        body = request.get("postData")
        if (not all(isinstance(value, str) for value in (url, method, kind)) or not url.startswith(self.origin + "/")
                or request.get("hasPostData") and not isinstance(body, str)):
            return
        signature = self._signature(url, method, kind.lower(), body)
        item = _OldRequest(frame, signature)
        for other in self.old_requests.values():
            if other.frame == frame and other.signature == signature:
                other.invalidated = item.invalidated = True
        if len(self.old_requests) >= _MAX_OLD_REQUESTS:
            self.old_requests.pop(next(iter(self.old_requests))).invalidated = True
        self.old_requests[network_id] = item

    @staticmethod
    def _signature(url, method, kind, body):
        return urldefrag(url)[0], method, kind, hashlib.sha256(body.encode()).digest() if isinstance(body, str) else None

    def bind_old_request(self, request, page):
        # Playwright routes do not expose a Network ID. Claim a unique live
        # start from the same old CDP frame before continuing the route.
        if self.committed or not self.old_requests or getattr(request, "redirected_from", None) is not None:
            return None
        frame = request.frame
        if frame == page.main_frame:
            frame_id = self.frame_id
        else:
            url = urldefrag(frame.url)[0]
            matches = [key for key, (_, address) in self.old_frames.items() if key != self.frame_id and address == url]
            if len(matches) != 1 or sum(urldefrag(item.url)[0] == url for item in page.frames) != 1:
                return None
            frame_id = matches[0]
        signature = self._signature(request.url, request.method, request.resource_type, request.post_data)
        matches = [item for item in self.old_requests.values() if item.frame == frame_id and item.signature == signature]
        if len(matches) == 1 and not matches[0].claimed and not matches[0].invalidated:
            matches[0].claimed = True
            return matches[0]
        return None

    def request_ended(self, event, *, failed=False):
        network_id = event.get("requestId")
        old = self.old_requests.pop(network_id, None)
        signal = ("network_canceled" if event.get("canceled") is True else
                  "net_err_aborted" if event.get("errorText") == "net::ERR_ABORTED" else None)
        if (old is not None and failed and signal and self.committed and self.document_id is not None and not old.invalidated
                and not event.get("blockedReason") and not event.get("corsErrorStatus")
                and (old.status is None or 200 <= old.status < 300)):
            if len(self.cancellations) >= _MAX_OLD_REQUESTS:
                self.cancellations.pop(next(iter(self.cancellations)))
            self.cancellations[network_id] = old
            old.signal = signal
            old.cancelled.set()

    def cancellation_signal(self, network_id):
        if (old := self.cancellations.get(network_id)) is not None and not old.invalidated:
            return old.signal

    def request_started(self, event):
        self._track_old_request(event)
        request_id, loader_id = event.get("requestId"), event.get("loaderId")
        if not self.frame_id or event.get("frameId") != self.frame_id or not request_id:
            return
        kind = event.get("type")
        request = event.get("request", {})
        url = urlsplit(request.get("url", ""))
        if kind == "Document" and request_id == loader_id:
            if request_id == self.old_frames.get(self.frame_id, (None, None))[0]:
                return
            # Redirects reuse the loader ID. A second document or hop makes
            # attribution unsafe, even if it comes back to the entry URL.
            self.assets.clear()
            self.document_status = None
            self.document_id = (request_id if not self.document_seen and "redirectResponse" not in event
                                and url.path not in self.excluded_paths and request.get("method") == "GET"
                                and urldefrag(request["url"])[0] == self.url
                                else None)
            self.document_seen = True
            return
        self.assets.pop(request_id, None)
        if (self.document_id is not None and loader_id == self.document_id and kind in _BOOTSTRAP_ASSET_TYPES
                and request.get("method") == "GET" and f"{url.scheme}://{url.netloc}" == self.origin
                and url.path not in self.excluded_paths and "redirectResponse" not in event
                and len(self.assets) < _MAX_ASSETS):
            self.assets[request_id] = _Asset()

    def document_pause(self, event):
        request = event.get("request", {})
        status = event.get("responseStatusCode")
        return (self.document_id is not None and event.get("networkId") == self.document_id
                and event.get("frameId") == self.frame_id and event.get("resourceType") == "Document"
                and request.get("method") == "GET" and urldefrag(request.get("url", ""))[0] == self.url
                and type(status) is int and 200 <= status < 300 and self.document_status in (None, status)
                and event.get("responseErrorReason") is None)

    def response(self, event):
        request_id = event.get("requestId")
        response = event.get("response", {})
        status = response.get("status")
        if (old := self.old_requests.get(request_id)) is not None:
            old.status = status if type(status) is int else 0
        if self.document_id is not None and request_id == self.document_id:
            self.document_status = status
        if asset := self.assets.get(request_id):
            asset.receiving = (type(status) is int and 200 <= status < 300 and not response.get("fromDiskCache")
                               and not response.get("fromServiceWorker") and not response.get("fromPrefetchCache"))
        return self._confirm_commit()

    def data_received(self, event):
        asset = self.assets.get(event.get("requestId"))
        size = event.get("dataLength")
        if asset is not None and asset.receiving and type(size) is int and size > 0:
            asset.last_byte_at = self.clock()
            asset.received_bytes += size

    def asset_ended(self, event):
        self.assets.pop(event.get("requestId"), None)

    def progress(self):
        if type(self.document_status) is not int or not 200 <= self.document_status < 300:
            return None
        now = self.clock()
        active = [asset for asset in self.assets.values()
                  if asset.received_bytes > 0 and now - asset.last_byte_at < PROGRESS_WINDOW]
        if active:
            return {"active_assets": len(active), "received_bytes": sum(asset.received_bytes for asset in active)}

    async def reload(self, page, timeout, maximum, record):
        loop = asyncio.get_running_loop()
        start = loop.time()
        deadline = start + timeout
        hard_deadline = start + max(timeout, maximum)
        # A single native reload. Only these deadlines may extend the wait.
        operation = asyncio.create_task(page.reload(wait_until="domcontentloaded", timeout=(hard_deadline - start + 1) * 1000))
        try:
            extended = False
            while True:
                done, _ = await asyncio.wait((operation,), timeout=max(0, deadline - loop.time()))
                if done:
                    await operation
                    return None
                evidence = self.progress()
                now = loop.time()
                if evidence is None:
                    raise TimeoutError()
                if now >= hard_deadline:
                    return evidence
                if not extended:
                    record("production_entry_static_assets_wait_extended", max_wait_seconds=maximum, **evidence)
                    extended = True
                deadline = min(hard_deadline, now + min(5, PROGRESS_WINDOW))
        finally:
            if not operation.done():
                operation.cancel()
            await asyncio.gather(operation, return_exceptions=True)
