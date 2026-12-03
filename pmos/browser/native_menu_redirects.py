"""Meter Chromium redirects which skip BrowserContext.route's first-hop callback."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

from .native_menu_observation import document_url, same_origin

REDIRECTS = frozenset({301, 302, 303, 307, 308})


@dataclass
class Hop:
    parent: str
    frame_id: str
    url: str
    method: str
    category: str
    response: asyncio.Future
    reservation: dict | None = None


class RedirectChain:
    def __init__(self, request, reservation, context):
        self.request, self.reservation, self.context = request, reservation, context
        self.hops = []
        self.refused_status = None

    def receive(self, response):
        """Match only a separately reserved hop in this exact Playwright chain."""
        request = response.request
        if not request.redirected_from:
            return False
        original, depth = request, 0
        while original.redirected_from:
            original = original.redirected_from
            depth += 1
        if original is not self.request or not 1 <= depth <= len(self.hops):
            return False
        hop = self.hops[depth - 1]
        if (hop.reservation is None or document_url(request.url) != hop.url or request.method != hop.method
                or request.frame != self.request.frame or hop.response.done()):
            return False
        hop.response.set_result(response)
        return True


def _login_destination(url, routes):
    parsed = urlsplit(url)
    return any(value == route or value.startswith(route.rstrip("/") + "/")
               for value in (parsed.path.lower(), "#" + parsed.fragment.split("?", 1)[0].lower())
               for route in map(str.lower, routes))


def _followup_method(status, method):
    if (status == 303 and method != "HEAD") or (status in (301, 302) and method == "POST"):
        return "GET"
    return method


@asynccontextmanager
async def meter_redirects(page, gate):
    """Playwright gates initial requests. Fetch gates each automatic follow-up.

    The first response stays paused until the redirect destination is attributable
    and has room in the budget. Chromium then pauses that destination again at
    request stage, where the reservation is made before the actual forward.
    """
    session = await page.context.new_cdp_session(page)

    def initiator(event):
        trace = getattr(gate.native, "trace", None)
        if trace is not None:
            trace.observe(event)

    async def command(method, request_id):
        params = {"requestId": request_id}
        if method == "Fetch.failRequest":
            params["errorReason"] = "BlockedByClient"
        await session.send(method, params)

    async def refuse(request_id, url, method, stage, category):
        gate.note_refused(url, method, stage, category)
        await command("Fetch.failRequest", request_id)

    async def request(event):
        request_id = event["requestId"]
        parent = event.get("redirectedRequestId")
        if parent is None:
            # The context route still has to admit an initial request.
            await command("Fetch.continueRequest", request_id)
            return
        chain = gate.redirect_chain
        hop = chain.hops[-1] if chain and chain.hops else None
        source = event["request"]
        if (not hop or hop.reservation is not None or hop.parent != parent or hop.frame_id != event.get("frameId")
                or hop.url != document_url(source["url"]) or hop.method != source["method"]
                or chain.context != (gate.stage, gate.menu)):
            gate.stop("native_menu_redirect_unattributed")
            await refuse(request_id, source["url"], source["method"], gate.stage, "redirect_unattributed")
            return
        await gate.space()
        refused_category = hop.category
        if gate._can_send():
            structure = gate.redirect_structure(chain.request, hop, source)
            if structure is None:
                refused_category = "redirect_unattributed"
                gate.stop("native_menu_redirect_unattributed")
            else:
                hop.reservation = gate.reserve(hop.category, {**structure, "redirected": True}, chain.context)
        if hop.reservation is None:
            await refuse(request_id, source["url"], source["method"], chain.context[0], refused_category)
            if not hop.response.done():
                hop.response.set_result(None)
            return
        await command("Fetch.continueRequest", request_id)

    async def response(event):
        request_id, source = event["requestId"], event["request"]
        status = event.get("responseStatusCode")
        if status in (401, 403, 412, 429):
            gate.stop(f"observation_http_{status}")
        location = next((h["value"] for h in event.get("responseHeaders", []) if h["name"].lower() == "location"), None)
        if status not in REDIRECTS or not location:
            await command("Fetch.continueRequest", request_id)
            return
        chain = gate.redirect_chain
        if not chain:
            gate.stop("native_menu_redirect_unattributed")
            await refuse(request_id, urljoin(source["url"], location), _followup_method(status, source["method"]),
                         gate.stage, "redirect_unattributed")
            return
        previous = chain.hops[-1] if chain.hops else None
        parent_url = previous.url if previous else document_url(chain.request.url)
        parent_method = previous.method if previous else chain.request.method
        category = previous.category if previous else chain.reservation["category"]
        method = _followup_method(status, parent_method)
        destination = urljoin(parent_url, location)
        refused_category = category
        known_hop = (document_url(source["url"]) == parent_url and source["method"] == parent_method
                     and (previous is None or previous.reservation is not None
                          and event.get("redirectedRequestId") == previous.parent
                          and event.get("frameId") == previous.frame_id) and event.get("frameId"))
        native_query_redirect = False
        if _login_destination(destination, gate.login_routes):
            refused_category = "login_route"
            gate.stop("observation_login_route")
        elif not known_hop or not same_origin(destination, gate.origin):
            refused_category = "redirect_unattributed"
            gate.stop("native_menu_redirect_unattributed")
        elif gate.default_conditions and category in ("navigation", "automatic", "companion", "target"):
            # A second wire operation must have its own native admission.
            # Refusing this known hop doesn't make the first response unknown.
            refused_category = f"{category}_redirect_refused"
            native_query_redirect = True
        elif not gate.redirect_category(chain.request, destination, method, category):
            refused_category = "redirect_unattributed"
            gate.stop("native_menu_redirect_unattributed")
        if native_query_redirect or not gate._can_send() or not gate.budget_available(category, chain.context):
            chain.refused_status = status
            await refuse(request_id, destination, method, chain.context[0], refused_category)
            # A rejected redirect response may not become a Playwright Response.
            if previous and not previous.response.done():
                previous.response.set_result(None)
            return
        hop = Hop(request_id, event["frameId"], document_url(destination), method, category,
                  asyncio.get_running_loop().create_future())
        chain.hops.append(hop)
        gate.ended()
        await command("Fetch.continueRequest", request_id)

    async def paused(event):
        try:
            async with asyncio.timeout(gate.timeout):
                if "responseStatusCode" in event or "responseErrorReason" in event:
                    await response(event)
                else:
                    await request(event)
        except (Exception, asyncio.CancelledError):
            gate.stop("observation_unknown_request")
            try:
                await command("Fetch.failRequest", event["requestId"])
            except Exception:
                pass

    def dispatch(event):
        gate._spawn(paused(event))

    session.on("Fetch.requestPaused", dispatch)
    try:
        await session.send("Network.setBypassServiceWorker", {"bypass": True})
        if gate.default_conditions:
            session.on("Network.requestWillBeSent", initiator)
            await session.send("Network.enable", {"maxPostDataSize": 64 * 1024})
            await session.send("Debugger.enable")
            await session.send("Debugger.setSkipAllPauses", {"skip": True})
            await session.send("Debugger.setAsyncCallStackDepth", {"maxDepth": 12})
            gate.cdp = session
        await session.send("Fetch.enable", {"patterns": [
            {"urlPattern": "*", "requestStage": stage} for stage in ("Request", "Response")]})
        yield
    finally:
        try:
            await session.send("Fetch.disable")
            await session.send("Network.setBypassServiceWorker", {"bypass": False})
        finally:
            if gate.default_conditions:
                gate.cdp = None
                session.remove_listener("Network.requestWillBeSent", initiator)
            session.remove_listener("Fetch.requestPaused", dispatch)
            await session.detach()
