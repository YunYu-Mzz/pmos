"""New-province reconnaissance on one existing page; all output stays in its instance."""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
from pathlib import Path
import re
import time
from urllib.parse import urlsplit

from .browser.inspection import ARM_JS, DISARM_JS, OPEN_JS, READY_JS, SIGNALS_JS, SURVEY_JS, TREE_JS
from .browser.observation import EvidenceLog, save_bytes, timestamp
from .browser.transport import ObserveGate


def _frames(page, origin):
    return [frame for frame in page.frames
            if (lambda url: f"{url.scheme}://{url.netloc}" == origin)(urlsplit(frame.url))]


async def _visible_frames(page, origin):
    """A native tab change may remove the old iframe during a DOM read."""
    result = []
    for frame in _frames(page, origin):
        try:
            if frame == getattr(page, "main_frame", page) or await (await frame.frame_element()).is_visible():
                result.append(frame)
        except Exception:
            if not getattr(frame, "is_detached", lambda: False)():
                raise
    return result


def _interval(province):
    value = json.loads((province.directory / "province.json").read_text(encoding="utf-8"))
    interval = value.get("policy", {}).get("response_interval_seconds", 5)
    if type(interval) not in (int, float) or not math.isfinite(interval) or interval <= 0:
        raise ValueError("observation_policy_invalid")
    return interval


def _observe_paths(province, category):
    # This configuration belongs only to the three adapting provinces.
    from .cli import ADAPTING_PROVINCES, SAMPLING_PROVINCES
    if province.id not in ADAPTING_PROVINCES | SAMPLING_PROVINCES:
        return []
    value = json.loads((province.directory / "province.json").read_text(encoding="utf-8"))
    observe = value.get("observe", {})
    field = category + "_paths"
    if not isinstance(observe, dict) or not isinstance(observe.get(field, []), list):
        raise ValueError(f"observation_{field}_invalid")
    return observe.get(field, [])


def _background_paths(province):
    return _observe_paths(province, "background")


def _telemetry_paths(province):
    return _observe_paths(province, "telemetry")


def _page_unknown(gate):
    # A failed DOM read after a known, aborted passive request is still not sent.
    if gate.reason != "observation_tree_business_attempt":
        gate.stop("observation_page_unknown")


async def _tree(page, origin):
    entries, seen, truncated = [], set(), False
    for index, frame in enumerate(_frames(page, origin)):
        value = await frame.evaluate(TREE_JS)
        truncated = truncated or bool(value.get("truncated"))
        for menu in value["menus"]:
            path = [str(label) for label in menu.get("path", [])]
            route = menu.get("route")
            identity = str(menu.get("id") or route or "menu_" + hashlib.sha256(json.dumps(path).encode()).hexdigest()[:16])
            key = (identity, route, tuple(path))
            if key not in seen:
                seen.add(key)
                entries.append({"id": identity, "route": route, "path": path, "depth": len(path) - 1,
                                "frame_index": index, "source": menu.get("source", "loaded_page"),
                                "route_requires_click": bool(menu.get("route_requires_click")),
                                **({"tree_index": menu["tree_index"]} if "tree_index" in menu else {})})
    return {"menus": entries, "truncated": truncated, "coverage": "currently_loaded_dom_and_routes_only"}


async def _alarm(page, province, gate):
    parsed = urlsplit(page.url)
    if f"{parsed.scheme}://{parsed.netloc}" != province.origin:
        gate.stop("observation_left_origin")
        return
    routes = province.browser.get("login_routes", ["#/outNet", "#/login", "/login", "/signin"])
    current = [parsed.path.lower(), "#" + parsed.fragment.split("?")[0].lower()]
    if any(value == str(route).lower() or value.startswith(str(route).lower().rstrip("/") + "/")
           for value in current for route in routes):
        gate.stop("observation_login_route")
        return
    for frame in await _visible_frames(page, province.origin):
        try:
            flags = await frame.evaluate(SIGNALS_JS)
        except Exception:
            if getattr(frame, "is_detached", lambda: False)():
                continue
            raise
        for key, reason in (("login_form", "observation_login_form"), ("captcha", "observation_captcha"),
                            ("frequent", "observation_rate_limited"), ("unauthorized", "observation_business_denied"),
                            ("popup_refused", "observation_new_page_attempted"), ("route_failed", "observation_route_unknown")):
            if flags.get(key):
                gate.stop(reason)
                return


async def _watch(page, province, gate):
    try:
        while not gate.closed:
            await _alarm(page, province, gate)
            await asyncio.sleep(0.1)
    except asyncio.CancelledError:
        raise
    except Exception:
        _page_unknown(gate)


async def _settle(gate, quiet=0.5):
    # DOM reads never click a lazy dropdown. Allow queued route callbacks to settle.
    deadline = time.monotonic() + gate.timeout + 1
    previous = None
    while True:
        await gate.wait_idle()
        current = gate.business_seen
        if current == previous or gate.closed:
            return
        if time.monotonic() >= deadline:
            gate.stop("observation_page_unknown")
            return
        previous = current
        await asyncio.sleep(quiet)


def _gate(page, province, budget, *, passive=False, gate_factory=ObserveGate):
    return gate_factory(page, province.origin, province.instance(), max_business_requests=budget,
                        interval=_interval(province), request_timeout=province.policy.request_timeout_seconds,
                        passive=passive, background_paths=_background_paths(province), telemetry_paths=_telemetry_paths(province))


async def menu_tree(page, province, *, gate_factory=ObserveGate):
    gate = _gate(page, province, 0, passive=True, gate_factory=gate_factory)
    result = None
    async with gate:
        watch = asyncio.create_task(_watch(page, province, gate))
        try:
            await _alarm(page, province, gate)
            if not gate.closed:
                tree = await _tree(page, province.origin)
                await _settle(gate)
                await _alarm(page, province, gate)
                if not gate.closed and gate.business_seen == 0:
                    result = {"schema": "pmos-menu-tree/1", "province": province.id, "at": timestamp(),
                              **tree, "requests": gate.summary()}
                    save_bytes(province.instance() / "evidence/menu_tree.json",
                               (json.dumps(result, ensure_ascii=False, indent=2) + "\n").encode())
                    gate.record("menu_tree_read", menus=len(tree["menus"]), business_sent=0, business_seen=0)
        except Exception:
            _page_unknown(gate)
        finally:
            watch.cancel()
            await asyncio.gather(watch, return_exceptions=True)
    if result is not None and (gate.blocked or gate.business_seen):
        result.update(valid=False, requests=gate.summary())
        save_bytes(province.instance() / "evidence/menu_tree.json", (json.dumps(result, ensure_ascii=False) + "\n").encode())
    return {"ok": result is not None and not gate.blocked and gate.business_seen == 0, "file": "evidence/menu_tree.json" if result else None,
            "menus": len(result["menus"]) if result else 0, "requests": gate.summary()}


def _select(tree, requested):
    selected = []
    for wanted in requested:
        matches = [menu for menu in tree["menus"] if wanted == menu["id"] or wanted == menu.get("route")]
        if len(matches) != 1:
            raise ValueError("observation_menu_not_unique_or_not_loaded")
        menu = matches[0]
        route = menu.get("route")
        if route and (not route.startswith(("/", "#/")) or route.startswith("//") or "://" in route or "?" in route):
            raise ValueError("observation_menu_route_not_local")
        if menu in selected:
            raise ValueError("observation_duplicate_menu")
        selected.append(menu)
    return selected


async def _survey(page, origin):
    surveys = []
    for frame in await _visible_frames(page, origin):
        try:
            surveys.append((frame, await frame.evaluate(SURVEY_JS)))
        except Exception:
            if not getattr(frame, "is_detached", lambda: False)():
                raise
    if not surveys:
        raise ValueError("observation_page_missing")
    return next(((frame, value) for frame, value in surveys if value.get("data_selector")), surveys[-1])


async def _jilin_ready(page, province, gate):
    """Wait for a rendered result, not just a stable navigation shell."""
    started = time.monotonic()
    deadline = started + min(gate.timeout, 20)
    previous, stable = None, 0
    while not gate.closed:
        await asyncio.sleep(0.5)
        await _settle(gate)
        await _alarm(page, province, gate)
        if gate.closed:
            return False
        values = []
        for frame in await _visible_frames(page, province.origin):
            try:
                values.append(await frame.evaluate(READY_JS))
            except Exception:
                if not getattr(frame, "is_detached", lambda: False)():
                    raise
        signature = json.dumps(values, sort_keys=True)
        stable = stable + 1 if signature == previous else 0
        previous = signature
        if (values and all(value.get("ready") and not value.get("busy") for value in values)
                and any(value.get("result_present") for value in values)
                and stable >= 3 and time.monotonic() - started >= 2):
            return True
        if time.monotonic() >= deadline:
            gate.record("page_snapshot_unsettled", **gate.menu, reason="页面仍在加载，快照仅作部分证据")
            return False
    return False


def _menu_key(menu):
    identity = menu["id"]
    return identity if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", identity) else "menu_" + hashlib.sha256(identity.encode()).hexdigest()[:16]


def _jilin_response_snapshots(page, province, gate):
    """Archive already received business bytes; never change admission or retry."""
    pending = set()

    async def save(response, menu):
        from .browser.transport import MAX_RESPONSE_BYTES
        from . import platform
        try:
            error = await asyncio.wait_for(response.finished(), gate.timeout)
            if error:
                return
            raw = await asyncio.wait_for(response.body(), gate.timeout)
            if len(raw) > MAX_RESPONSE_BYTES:
                return
            digest = hashlib.sha256(raw).hexdigest()
            relative = f"evidence/snapshots/raw/{digest}.bin"
            save_bytes(province.instance() / relative, raw)
            try:
                status = platform.business_status(json.loads(raw))
            except (ValueError, UnicodeError):
                status = None
            gate.record("business_snapshot", **menu, path=urlsplit(response.url).path,
                        http_status=response.status, business_status=status,
                        file=relative, sha256=digest, bytes=len(raw))
        except Exception:
            # The gate independently preserves sent/unknown; a snapshot failure
            # must not invent success or replay a response.
            gate.record("business_snapshot_unavailable", **menu, path=urlsplit(response.url).path)

    def received(response):
        if gate._category(response.request) != "business":
            return
        task = asyncio.create_task(save(response, dict(gate.menu)))
        pending.add(task)
        task.add_done_callback(pending.discard)

    page.context.on("response", received)
    return received, pending


async def _screenshots(page, frame, province, menu, survey, gate):
    records = []
    log = EvidenceLog(province.instance() / "evidence/screenshots.jsonl")
    for kind in ("full", "area"):
        if gate.blocked:
            break
        selector = survey.get("data_selector")
        if kind == "area" and (not selector or not await frame.locator(selector).first.is_visible()):
            gate.record("screenshot_missing", menu_id=menu["id"], menu_path=menu["path"], kind="area", reason="未找到数据区")
            records.append({"kind": "area", "status": "未找到数据区"})
            continue
        metadata = await frame.evaluate(SURVEY_JS)
        captured_at = timestamp()
        payload = await page.screenshot(full_page=True, type="png") if kind == "full" else await frame.locator(selector).first.screenshot(type="png")
        if not payload.startswith(b"\x89PNG\r\n\x1a\n"):
            raise ValueError("observation_screenshot_not_png")
        relative = f"evidence/screenshots/{_menu_key(menu)}/landing_{kind}.png"
        save_bytes(province.instance() / relative, payload)
        record = {"menu_id": menu["id"], "menu_path": menu["path"], "kind": kind, "captured_at": captured_at,
                  "viewport": page.viewport_size or metadata.get("viewport"), "file": relative,
                  "sha256": hashlib.sha256(payload).hexdigest(), "displayed_dates": metadata.get("displayed_dates", []),
                  "filters": metadata.get("filters", [])}
        log.append(record)
        records.append(record)
    return records


async def menu_observe(page, province, menus, budget, *, gate_factory=ObserveGate):
    cached = json.loads((province.instance() / "evidence/menu_tree.json").read_text(encoding="utf-8"))
    if cached.get("schema") != "pmos-menu-tree/1" or cached.get("province") != province.id:
        raise ValueError("observation_menu_tree_required")
    if cached.get("valid") is False or cached.get("requests", {}).get("business_seen", 0):
        raise ValueError("observation_menu_tree_requires_review")
    _select(cached, menus)
    gate = _gate(page, province, budget, passive=True, gate_factory=gate_factory)
    completed, armed = [], []
    async with gate:
        snapshot_listener, snapshot_tasks = (_jilin_response_snapshots(page, province, gate)
                                             if province.id == "jilin" else (None, set()))
        watch = asyncio.create_task(_watch(page, province, gate))
        try:
            await _alarm(page, province, gate)
            selected = []
            if not gate.closed:
                tree = await _tree(page, province.origin)
                await _settle(gate)
                await _alarm(page, province, gate)
                if not gate.closed:
                    selected = _select(tree, menus)
            if not gate.closed:
                for frame in _frames(page, province.origin):
                    await frame.evaluate(ARM_JS)
                    armed.append(frame)
                    if gate.closed:
                        break
                if not gate.closed:
                    gate.passive = False
            for menu in selected:
                await _alarm(page, province, gate)
                if gate.closed:
                    break
                gate.select_menu(menu)
                gate.record("menu_open_intent", menu_id=menu["id"], menu_path=menu["path"], intent="即将打开", route=menu.get("route"))
                opened = await _frames(page, province.origin)[menu["frame_index"]].evaluate(OPEN_JS, menu)
                if not opened.get("opened"):
                    gate.stop("observation_menu_not_opened")
                    entry = {"menu_id": menu["id"], "menu_path": menu["path"], "status": "需要人工检查", "opened": False,
                             "reason": gate.reason, "open_failure": opened.get("reason")}
                    gate.record("menu_interrupted", **entry)
                    completed.append(entry)
                    break
                await _settle(gate)
                await _alarm(page, province, gate)
                if gate.blocked:
                    entry = {"menu_id": menu["id"], "menu_path": menu["path"], "status": "需要人工检查", "opened": True,
                             "reason": gate.reason, "requests": dict(gate.by_menu.get(menu["id"], {}))}
                    gate.record("menu_interrupted", **entry)
                    completed.append(entry)
                    break
                settled = await _jilin_ready(page, province, gate) if province.id == "jilin" else None
                if gate.blocked:
                    completed.append({"menu_id": menu["id"], "menu_path": menu["path"],
                                      "status": "需要人工检查", "opened": True, "reason": gate.reason,
                                      "requests": dict(gate.by_menu.get(menu["id"], {}))})
                    gate.record("menu_interrupted", **completed[-1])
                    break
                frame, survey = await _survey(page, province.origin)
                if province.id == "jilin":
                    snapshot = {"at": timestamp(), "menu_id": menu["id"], "menu_path": menu["path"],
                                "settled": settled, **survey}
                    raw = (json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n").encode()
                    digest = hashlib.sha256(raw).hexdigest()
                    relative = f"evidence/snapshots/{_menu_key(menu)}/{digest}.json"
                    save_bytes(province.instance() / relative, raw)
                    gate.record("data_snapshot", **gate.menu, file=relative, sha256=digest, settled=settled)
                screenshots = (await _screenshots(page, frame, province, menu, survey, gate)
                               if province.id != "jilin" or settled else [])
                await _settle(gate)
                await _alarm(page, province, gate)
                entry = {"menu_id": menu["id"], "menu_path": menu["path"],
                         "status": "需要人工检查" if gate.blocked else "预算用完" if gate.closed else
                                   "结果未就绪" if province.id == "jilin" and not settled else "已观察",
                         **{key: value for key, value in survey.items() if key != "data_selector"},
                         "requests": dict(gate.by_menu.get(menu["id"], {})), "screenshots": screenshots}
                gate.record("menu_observed", **entry)
                completed.append(entry)
        except Exception:
            _page_unknown(gate)
        finally:
            watch.cancel()
            await asyncio.gather(watch, return_exceptions=True)
            await gate.wait_idle()
            if snapshot_listener is not None:
                page.context.remove_listener("response", snapshot_listener)
                if snapshot_tasks:
                    await asyncio.gather(*snapshot_tasks, return_exceptions=True)
            for frame in armed:
                try:
                    await frame.evaluate(DISARM_JS)
                except Exception:
                    gate.stop("observation_guard_restore_unknown")
    return {"ok": gate.reason in (None, "observation_budget_exhausted") and not gate.blocked and not gate.error,
            "menus": completed, "requests": gate.summary()}
