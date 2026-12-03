"""Match a continued directory request to the native query that started it."""
import asyncio
from collections import Counter

from .. import production_ownership as ownership
from .directory_file import browser_frame

MAX_BODY = 64 * 1024
MAX_CANDIDATES = 32
TRACE_WAIT_SECONDS = .25


def _marked(stack, marker):
    # Chromium puts .then(), await and timer callers in the parent stack.
    for _ in range(16):
        if not isinstance(stack, dict):
            break
        if any(frame.get("functionName") == marker for frame in stack.get("callFrames", ())):
            return True
        stack = stack.get("parent")
    return False


class PinnedPageTrace:
    def __init__(self, page, frame, url, method, token, *, marker=None):
        self.page, self.frame = page, frame
        self.url, self.method, self.token = url, method, token
        self.marker = marker or "pmosPinnedPage_" + token
        self.exact = marker is not None
        self.loader_id = None
        self.session = self.frame_id = self.candidate = None
        self.seen = Counter()
        self.invalid = self.claimed = self.dispatched = False
        self.updated = asyncio.Event()

    @property
    def ready(self):
        return self.claimed and not self.invalid

    async def start(self):
        self.session = await self.page.context.new_cdp_session(self.page)
        self.frame_id = await browser_frame(self.session, self.frame)
        if not self.frame_id:
            raise ValueError("pinned_page_frame_unverified")
        if self.exact:
            node = (await self.session.send("Page.getFrameTree"))["frameTree"]["frame"]
            self.loader_id = node.get("loaderId")
            if node["id"] != self.frame_id or not self.loader_id:
                raise ValueError("pinned_page_document_unverified")
        self.session.on("Network.requestWillBeSent", self.observe)
        await self.session.send("Network.enable", {"maxPostDataSize": MAX_BODY})
        await self.session.send("Debugger.enable")
        await self.session.send("Debugger.setSkipAllPauses", {"skip": True})
        await self.session.send("Debugger.setAsyncCallStackDepth", {"maxDepth": 12})

    def matches_url(self, url):
        return isinstance(url, str) and (url == self.url or not self.exact and url.startswith(self.url + "?"))

    def observe(self, event):
        request = event.get("request", {})
        if (self.invalid or self.dispatched or event.get("frameId") != self.frame_id
                or self.exact and event.get("loaderId") != self.loader_id
                or event.get("type") not in ("XHR", "Fetch") or request.get("method") != self.method
                or not self.matches_url(request.get("url"))):
            return
        body = request.get("postData")
        if self.exact and body is None and not request.get("hasPostData"):
            body = ""
        initiator = event.get("initiator", {})
        if (not isinstance(body, str) or not (body or self.exact) or len(body) > MAX_BODY
                or event.get("redirectResponse") is not None):
            self.invalid = True
        else:
            raw = body.encode("utf-8", errors="surrogatepass")
            signature = (request["url"], ownership.sha(raw))
            self.seen[signature] += 1
            if len(raw) > MAX_BODY or self.seen.total() > MAX_CANDIDATES:
                self.invalid = True
            if initiator.get("type") == "script" and _marked(initiator.get("stack"), self.marker):
                self.invalid |= self.candidate is not None or self.seen[signature] != 1
                self.candidate = signature
            if self.candidate is not None and self.seen[self.candidate] != 1:
                self.invalid = True
        self.updated.set()

    async def claim(self, request):
        if (self.invalid or self.claimed or request.frame != self.frame or request.method != self.method
                or not self.matches_url(request.url) or request.resource_type not in ("xhr", "fetch")
                or getattr(request, "redirected_from", None) is not None):
            return None
        raw = ownership.wire_body(request)
        if raw is None and self.exact:
            raw = b""
        if raw is None or not (raw or self.exact) or len(raw) > MAX_BODY:
            return None
        signature = (request.url, ownership.sha(raw))
        # The routing callback can arrive slightly before Network's copy of the
        # same request. It stays paused here without touching the request budget.
        try:
            async with asyncio.timeout(TRACE_WAIT_SECONDS):
                while not (self.invalid or self.claimed or self.seen[signature]):
                    self.updated.clear()
                    await self.updated.wait()
        except TimeoutError:
            return None
        if self.invalid or self.claimed or self.candidate != signature or self.seen[signature] != 1:
            return None
        self.claimed = True
        self.updated.set()
        return signature[1]

    async def same_document(self):
        if not self.exact or self.session is None or self.frame.is_detached():
            return False
        node = (await self.session.send("Page.getFrameTree"))["frameTree"]["frame"]
        return (node.get("id"), node.get("loaderId")) == (self.frame_id, self.loader_id)

    async def close(self):
        self.invalid = True
        self.updated.set()
        if self.session is None:
            return
        try:
            if not self.exact and not self.frame.is_detached():
                async with asyncio.timeout(2):
                    await self.frame.evaluate("""token => {
                      const trace = document[Symbol.for('pmos.responsePinnedDirectory.pageTrace')];
                      if (trace?.token === token) trace.restore();
                    }""", self.token)
        finally:
            async with asyncio.timeout(2):
                await self.session.detach()
