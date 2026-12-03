"""Attach to an already running, already logged-in Chrome over loopback CDP."""
from __future__ import annotations

import re
from pathlib import Path


class AttachError(RuntimeError):
    pass


def cdp_endpoint(browser: dict) -> str:
    """``browser.cdp_url`` wins; otherwise read DevToolsActivePort of ``profile_dir``."""
    url = browser.get("cdp_url")
    if url:
        if not re.fullmatch(r"(http|ws)://127\.0\.0\.1:\d{2,5}(/.*)?", url):
            raise AttachError("cdp_url_must_be_loopback")
        return url
    profile = browser.get("profile_dir")
    if not profile:
        raise AttachError("browser.cdp_url or browser.profile_dir required")
    active = Path(profile).expanduser() / "DevToolsActivePort"
    if active.is_symlink() or not active.exists():
        raise AttachError("devtools_active_port_missing")
    lines = active.read_text(encoding="ascii").splitlines()
    if len(lines) != 2 or not lines[0].isdigit() or not re.fullmatch(r"/devtools/browser/[A-Za-z0-9-]+", lines[1]):
        raise AttachError("devtools_active_port_invalid")
    return f"ws://127.0.0.1:{int(lines[0])}{lines[1]}"


def select_page(browser, origin: str, contains: str | None = None):
    """Exactly one top-level page of the province site must be open."""
    pages = [page for context in browser.contexts for page in context.pages
             if page.url.startswith(origin + "/") and (contains is None or contains in page.url)]
    if len(pages) != 1:
        raise AttachError("site_page_not_unique" if pages else "site_page_missing")
    return pages[0]


async def work_page(browser, origin: str, config: dict, timeout: float = 30):
    """PMOS's own work page (window name ``config["name"]``), opened once from the portal page if missing.

    Liaoning keeps the portal plus several worker pages open; a work page
    opened from the portal with ``window.open`` inherits its sessionStorage
    natively, as the legacy worker's own pages did (nothing is copied).
    """
    pages = [page for context in browser.contexts for page in context.pages if page.url.startswith(origin + "/")]
    named = [page for page in pages if await page.evaluate("() => window.name") == config["name"]]
    if len(named) == 1:
        return named[0]
    if named:
        raise AttachError("work_page_not_unique")
    portals = [page for page in pages if config["open_from"] in page.url]
    if len(portals) != 1:
        raise AttachError("portal_page_not_unique" if portals else "portal_page_missing")
    import json
    portal = portals[0]
    session = await portal.context.new_cdp_session(portal)
    try:
        async with portal.context.expect_page(timeout=timeout * 1000) as opened:
            # As a person's click: with a user gesture, so the popup is never blocked.
            await session.send("Runtime.evaluate", {
                "expression": f"window.open({json.dumps(origin + config['url'])}, {json.dumps(config['name'])}); true",
                "userGesture": True})
        page = await opened.value
    finally:
        await session.detach()
    await page.wait_for_load_state("load", timeout=timeout * 1000)
    if await page.evaluate("() => window.name") != config["name"]:
        raise AttachError("work_page_name_lost")
    return page


async def attach(playwright, origin: str, browser_config: dict):
    browser = await playwright.chromium.connect_over_cdp(cdp_endpoint(browser_config))
    if browser_config.get("work_page"):
        return browser, await work_page(browser, origin, browser_config["work_page"])
    return browser, select_page(browser, origin, browser_config.get("page_url_contains"))
