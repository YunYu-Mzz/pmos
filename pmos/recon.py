"""New-province reconnaissance on one existing page; all output stays in its instance."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import math
from pathlib import Path
import re
import time
from urllib.parse import parse_qs, urlsplit

from .browser.inspection import (ARM_JS, DISARM_JS, DISCLOSURE_TREE_JS, DOWNLOAD_ARM_JS, DOWNLOAD_DISARM_JS,
                                 DOWNLOAD_RESULT_JS, OPEN_DISCLOSURE_JS, OPEN_JS,
                                 QUERY_CONTROLS_JS, QUERY_DATA_JS, SIGNALS_JS, SURVEY_JS, TREE_JS)
from .browser.observation import EvidenceLog, save_bytes, timestamp
from .browser.transport import ObserveGate


def _frames(page, origin):
    return [frame for frame in page.frames
            if (lambda url: f"{url.scheme}://{url.netloc}" == origin)(urlsplit(frame.url))]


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


async def _tree(page, origin, *, province_id=None):
    entries, seen, truncated = [], set(), False
    for index, frame in enumerate(_frames(page, origin)):
        value = await frame.evaluate(TREE_JS)
        if province_id == "heilongjiang":
            disclosure = (await frame.evaluate(DISCLOSURE_TREE_JS))["menus"]
            disclosure_ids = {menu["id"] for menu in disclosure}
            value["menus"] = disclosure + [menu for menu in value["menus"] if menu.get("id") not in disclosure_ids]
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
                                 "loaded_fields": menu.get("loaded_fields", []),
                                "route_requires_click": bool(menu.get("route_requires_click"))})
                if menu.get("source") == "loaded_disclosure_component":
                    entries[-1].update(component=menu.get("component"), info_code=menu.get("info_code"))
    parents = {tuple(menu["path"][:-1]) for menu in entries if len(menu["path"]) > 1}
    permission_parents = {re.sub(r"\s+", " ", parent).strip()
                          for menu in entries if "menuId" in menu.get("loaded_fields", [])
                          and "nextNode" in menu.get("loaded_fields", [])
                          for parent in menu["path"][:-1]}
    for menu in entries:
        menu["is_directory"] = tuple(menu["path"]) in parents
        if province_id == "heilongjiang" and permission_parents and menu["source"] == "loaded_navigation_dom":
            menu["is_directory"] = re.sub(r"\s+", " ", menu["path"][-1]).strip() in permission_parents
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
    for frame in _frames(page, province.origin):
        if province.id == "heilongjiang" and getattr(frame, "parent_frame", None) is not None:
            try:
                element = await frame.frame_element()
                if not await element.is_visible():
                    continue
            except Exception:
                if frame.is_detached():
                    continue
                raise
        flags = await frame.evaluate(SIGNALS_JS, {"province_id": province.id})
        for key, reason in (("login_form", "observation_login_form"), ("captcha", "observation_captcha"),
                            ("frequent", "observation_rate_limited"), ("unauthorized", "observation_business_denied"),
                            ("popup_refused", "observation_new_page_attempted"), ("route_failed", "observation_route_unknown")):
            if flags.get(key):
                if key == "unauthorized" and flags.get("report_permission_denied") and not gate.blocked:
                    gate.record("visible_report_permission_denied", **gate.menu,
                                business_status=40302, source="visible_json_document", report_content_absent=True)
                gate.stop(reason)
                return


async def _visible_service_error(page, province):
    if province.id != "heilongjiang":
        return None
    for frame in _frames(page, province.origin):
        if getattr(frame, "parent_frame", None) is not None:
            try:
                if not await (await frame.frame_element()).is_visible():
                    continue
            except Exception:
                if frame.is_detached():
                    continue
                raise
        flags = await frame.evaluate(SIGNALS_JS, {"province_id": province.id})
        if flags.get("service_unavailable"):
            return {"kind": "microservice_internal_exception", "business_status": 5030}
    return None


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
                tree = await _tree(page, province.origin, province_id=province.id)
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


async def _survey(page, origin, *, gate=None, wait_for_lazy=False, content_quiet_seconds=0):
    # Lazy frames can mount after the navigation request has already finished.
    # Keep the existing gate armed while waiting; never click or resend a menu.
    started = time.monotonic()
    empty_since = None
    prepared_frames = set()
    ready_identity = None
    ready_since = None
    ready_business_seen = None

    def result(frame, value):
        if wait_for_lazy:
            value = {**value, "render_wait_seconds": round(time.monotonic() - started, 3)}
        return frame, value

    while True:
        frames = _frames(page, origin)
        surveys = []
        for frame in frames:
            if wait_for_lazy and getattr(frame, "parent_frame", None) is not None:
                try:
                    element = await frame.frame_element()
                    if not await element.is_visible():
                        continue
                except Exception:
                    if frame.is_detached():
                        continue
                    raise
            prepare = wait_for_lazy and frame not in prepared_frames
            surveys.append((frame, await frame.evaluate(SURVEY_JS, {"reset_scroll": prepare})))
            prepared_frames.add(frame)
        if not surveys:
            raise ValueError("observation_page_missing")
        ready = next(((frame, value) for frame, value in surveys if value.get("data_selector")
                      and (not wait_for_lazy or not value.get("render_state", {}).get("loading_mask")
                           and value.get("render_state", {}).get("ready_state") != "loading")), None)
        if ready is not None:
            now = time.monotonic()
            business_seen = gate.business_seen if gate is not None else None
            if ready[0] is not ready_identity or business_seen != ready_business_seen:
                ready_identity, ready_since, ready_business_seen = ready[0], now, business_seen
            if now - ready_since >= content_quiet_seconds or gate is not None and gate.closed:
                return result(*ready)
        else:
            ready_identity, ready_since, ready_business_seen = None, None, None
        loading = any(value.get("render_state", {}).get("ready_state") in ("loading", "interactive")
                      for _, value in surveys)
        now = time.monotonic()
        if loading:
            empty_since = None
        elif empty_since is None:
            empty_since = now
        if (not wait_for_lazy or now - started >= 30
                or ready is None and empty_since is not None and now - empty_since >= 3
                or gate is not None and gate.closed):
            return result(*surveys[-1])
        await asyncio.sleep(1)
        if gate is not None:
            await _settle(gate)


def _menu_key(menu):
    identity = menu["id"]
    return identity if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", identity) else "menu_" + hashlib.sha256(identity.encode()).hexdigest()[:16]


async def _screenshots(page, frame, province, menu, survey, gate, *, query_plan=None, validate_full=None):
    records = []
    log = EvidenceLog(province.instance() / "evidence/screenshots.jsonl")
    for kind in (("full",) if validate_full is not None else ("full", "area")):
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
        if validate_full is not None and not await validate_full():
            break
        relative = f"evidence/screenshots/{_menu_key(menu)}/landing_{kind}.png"
        if query_plan:
            page_suffix = "" if "result_page" not in query_plan else f"_page_{query_plan['result_page']}"
            relative = (f"evidence/screenshots/{query_plan['alias']}/{query_plan['attempt_id']}/"
                        f"result{page_suffix}_{kind}.png")
        previous = province.instance() / relative
        archived = None
        if province.id == "heilongjiang" and previous.exists():
            prior_bytes = previous.read_bytes()
            prior_sha = hashlib.sha256(prior_bytes).hexdigest()
            if prior_sha != hashlib.sha256(payload).hexdigest():
                archived = f"evidence/screenshots/versions/{prior_sha}.png"
                version = province.instance() / archived
                if version.exists():
                    if hashlib.sha256(version.read_bytes()).hexdigest() != prior_sha:
                        raise ValueError("observation_screenshot_version_invalid")
                else:
                    save_bytes(version, prior_bytes)
                gate.record("screenshot_prior_version_archived", menu_id=menu["id"], file=archived, sha256=prior_sha)
        save_bytes(province.instance() / relative, payload)
        record = {"menu_id": menu["id"], "menu_path": menu["path"], "kind": kind, "captured_at": captured_at,
                  "viewport": page.viewport_size or metadata.get("viewport"), "file": relative,
                  "sha256": hashlib.sha256(payload).hexdigest(), "displayed_dates": metadata.get("displayed_dates", []),
                  "filters": metadata.get("filters", [])}
        if query_plan:
            record.update(attempt_id=query_plan["attempt_id"], alias=query_plan["alias"],
                          evidence_kind="query_result" if query_plan.get("query_executed") else "controls_only")
            if "result_page" in query_plan:
                record["result_page"] = query_plan["result_page"]
            if query_plan.get("record_publication"):
                record["record_publication"] = query_plan["record_publication"]
        if archived is not None:
            record["archived_previous_file"] = archived
        log.append(record)
        records.append(record)
    return records


def _query_plans(province, menus):
    """Read the private plans in command order. An absent plan leaves landing observation alone."""
    path = province.instance() / "evidence/menu_query_plan.json"
    if province.id != "heilongjiang" or not path.exists():
        return [], False
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("observation_query_plan_invalid")
    batch = value.get("schema") == "pmos-menu-query-batch/1"
    plans = value.get("plans") if batch else [value]
    if not isinstance(plans, list) or len(plans) != len(menus) or (batch and not 2 <= len(plans) <= 20):
        raise ValueError("observation_query_plan_invalid")
    checked = [_validate_query_plan(province, plan, menu_id) for plan, menu_id in zip(plans, menus, strict=True)]
    if batch:
        if (len({plan["attempt_id"].casefold() for plan in checked}) != len(checked)
                or len({plan["alias"] for plan in checked}) != len(checked)
                or any(plan["mode"] != "query" or plan.get("same_page_popup")
                       or "open_record_index" in plan or "disclosure_next_page" in plan
                       or plan.get("single_result_image") is False for plan in checked)):
            raise ValueError("observation_query_batch_plan_invalid")
        checked = [{**plan, "single_result_image": True} for plan in checked]
    return checked, batch


def _validate_query_plan(province, plan, menu_id):
    if (not isinstance(plan, dict) or plan.get("schema") != "pmos-menu-query-plan/1"
            or plan.get("menu_id") != menu_id or plan.get("mode") not in ("inspect", "query")
            or not re.fullmatch(r"HL\d{3,5}", str(plan.get("alias", "")))
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", str(plan.get("attempt_id", "")))
            or type(plan.get("same_page_popup", False)) is not bool
            or type(plan.get("choose_loaded_defaults", False)) is not bool):
        raise ValueError("observation_query_plan_invalid")
    if any((province.instance() / "evidence" / directory / (plan["attempt_id"] + ".json")).exists()
           for directory in ("query-attempts", "query-intents")):
        raise ValueError("observation_query_attempt_already_completed")
    steps = plan.get("steps", [])
    if not isinstance(steps, list) or len(steps) > 15:
        raise ValueError("observation_query_steps_invalid")
    for step in steps:
        if (not isinstance(step, dict) or step.get("kind") not in ("fill", "select", "open_options")
                or not isinstance(step.get("selector"), str)
                or step["kind"] != "open_options" and not isinstance(step.get("value"), str)):
            raise ValueError("observation_query_step_invalid")
    for key, pattern in (("sample_date", r"\d{4}-\d{2}-\d{2}"), ("sample_month", r"\d{4}-\d{2}"), ("sample_year", r"\d{4}")):
        if key in plan and not re.fullmatch(pattern, str(plan[key])):
            raise ValueError("observation_query_sample_date_invalid")
    for key in ("open_record_index", "download_attachment_index"):
        if key in plan and (type(plan[key]) is not int or not 0 <= plan[key] < 20):
            raise ValueError("observation_query_record_index_invalid")
    if "download_attachment_index" in plan and "open_record_index" not in plan:
        raise ValueError("observation_query_record_required")
    if "download_path" in plan and not re.fullmatch(r"/[A-Za-z0-9/_\-.]{1,240}", str(plan["download_path"])):
        raise ValueError("observation_query_download_path_invalid")
    if "single_result_image" in plan and (type(plan["single_result_image"]) is not bool
            or plan["single_result_image"] and (plan["mode"] != "query"
                or "open_record_index" in plan or "disclosure_next_page" in plan)):
        raise ValueError("observation_query_single_image_plan_invalid")
    if "disclosure_tail" in plan and (plan["disclosure_tail"] is not True
            or plan.get("disclosure_next_page") is not True or plan["alias"] != "HL238"
            or "disclosure_last_page" in plan):
        raise ValueError("observation_query_disclosure_plan_invalid")
    if "disclosure_next_page" in plan:
        if (plan["disclosure_next_page"] is not True or plan["mode"] != "query" or plan.get("steps")
                or any(key in plan for key in ("sample_date", "sample_month", "sample_year", "open_record_index"))
                or plan.get("choose_loaded_defaults") or plan.get("same_page_popup")):
            raise ValueError("observation_query_disclosure_plan_invalid")
        alias = plan["alias"]
        last_page = plan.get("disclosure_last_page", 2)
        if alias == "HL236":
            if "disclosure_last_page" in plan and (type(last_page) is not int or last_page != 3):
                raise ValueError("observation_query_disclosure_plan_invalid")
        elif alias == "HL153":
            if "disclosure_last_page" in plan:
                raise ValueError("observation_query_disclosure_plan_invalid")
        else:
            try:
                profiles = json.loads((province.directory / "offline-replay/disclosure.json").read_bytes())["menus"]
                profile = profiles[alias]
                if plan.get("disclosure_tail") and profile.get("native_paging_tail") != [9, 11]:
                    raise ValueError
                limit = profile.get("native_paging_limit")
                if limit is not None:
                    if type(limit) is not int or not 2 <= limit <= 9 or type(last_page) is not int or not 2 <= last_page <= limit:
                        raise ValueError
                elif profile.get("allow_native_two_page_followup") is not True or "disclosure_last_page" in plan:
                    raise ValueError
            except (KeyError, OSError, TypeError, ValueError):
                raise ValueError("observation_query_disclosure_plan_invalid") from None
    elif "disclosure_last_page" in plan:
        raise ValueError("observation_query_disclosure_plan_invalid")
    return plan


async def _query_record(frame, province, menu, gate, plan, *, listing_data=None):
    """Open a currently listed record and retain the file its native link downloads."""
    from .browser import ui
    rows = await ui.list_rows(frame)
    if plan["open_record_index"] >= len(rows):
        return {"error": "record_not_in_current_result", "record_opened": False, "attachments": []}
    row = rows[plan["open_record_index"]]
    gate.record("query_record_open_intent", menu_id=menu["id"], attempt_id=plan["attempt_id"], record=row)
    box = await ui.open_record(frame, row, province.policy.request_timeout_seconds, max_scan=1)
    await _settle(gate)
    await _alarm(frame.page, province, gate)
    result = {"record": row, "record_opened": True, "attachments": []}
    if gate.closed or "download_attachment_index" not in plan:
        return result
    # Only actual filenames in this record's dialog can be selected. No URL or
    # file identifier is assembled from the listing's metadata.
    texts = await box.locator('button:visible,a:visible,span:visible').all_text_contents()
    names = list(dict.fromkeys(text.strip() for text in texts if re.fullmatch(
        r"[^\n]{1,240}\.(?:pdf|xlsx?|docx?|csv|txt|zip|png|jpe?g)", text.strip(), re.I)))
    index = plan["download_attachment_index"]
    if index >= len(names):
        result["error"] = "record_attachment_not_listed"
        return result
    name = names[index]
    target = box.get_by_text(name, exact=True)
    targets = [target.nth(i) for i in range(await target.count()) if await target.nth(i).is_visible()]
    if len(targets) != 1:
        result["error"] = "record_attachment_not_unique"
        return result
    gate.record("query_attachment_intent", menu_id=menu["id"], attempt_id=plan["attempt_id"], name=name)
    expected_ids = set()
    for table in (listing_data or {}).get("tables", []):
        for source in table.get("native_data") or []:
            if not isinstance(source, dict) or source.get("title") != row["title"]:
                continue
            attachments = source.get("attachment") or []
            if isinstance(attachments, str):
                try:
                    attachments = json.loads(attachments)
                except ValueError:
                    attachments = []
            if isinstance(attachments, list):
                expected_ids.update(str(item["id"]) for item in attachments if isinstance(item, dict)
                                    and item.get("name") == name and item.get("id"))
    downloads, download_started = [], asyncio.Event()
    browser_downloads, browser_progress = [], {}
    browser_changed = asyncio.Event()
    browser_session = None
    browser_context_options = {}
    staging = province.instance() / "evidence/query-downloads" / plan["attempt_id"]

    def browser_download(event):
        browser_downloads.append(event)
        browser_changed.set()

    def browser_download_progress(event):
        browser_progress[event["guid"]] = event
        browser_changed.set()

    def downloaded(download):
        downloads.append(download)
        download_started.set()

    frame.page.on("download", downloaded)
    download_armed = False
    try:
        # An existing CDP context need not opt in to Playwright's download
        # artifacts. Observe Chrome's native completion event and keep the
        # actual file in this province's private attempt directory as well.
        try:
            staging.mkdir(parents=True, exist_ok=True, mode=0o700)
            target_session = await frame.page.context.new_cdp_session(frame.page)
            try:
                target = await target_session.send("Target.getTargetInfo")
                context_id = target.get("targetInfo", {}).get("browserContextId")
                if context_id:
                    browser_context_options["browserContextId"] = context_id
            finally:
                await target_session.detach()
            browser_session = await frame.page.context.browser.new_browser_cdp_session()
            browser_session.on("Browser.downloadWillBegin", browser_download)
            browser_session.on("Browser.downloadProgress", browser_download_progress)
            await browser_session.send("Browser.setDownloadBehavior", {
                "behavior": "allowAndName", "downloadPath": str(staging.resolve()), "eventsEnabled": True,
                **browser_context_options})
        except Exception:
            if browser_session:
                await browser_session.detach()
            browser_session = None
        await frame.evaluate(DOWNLOAD_ARM_JS, {"path": plan.get("download_path")})
        download_armed = True
        await targets[0].click(timeout=15000)
        await _settle(gate)
        deadline = time.monotonic() + province.policy.request_timeout_seconds
        saved = None
        while time.monotonic() < deadline:
            if gate.blocked and gate.reason != "observation_unknown_request":
                break
            saved = await frame.evaluate(DOWNLOAD_RESULT_JS)
            if saved and not saved.get("pending"):
                break
            if saved and saved.get("pending"):
                await asyncio.sleep(0.2)
                continue
            if browser_downloads:
                if any(browser_progress.get(item["guid"], {}).get("state") in ("completed", "canceled")
                       for item in browser_downloads):
                    break
                browser_changed.clear()
                try:
                    await asyncio.wait_for(browser_changed.wait(), min(1, max(0.01, deadline - time.monotonic())))
                except asyncio.TimeoutError:
                    pass
                continue
            if downloads:
                if browser_session and not browser_downloads:
                    try:
                        await asyncio.wait_for(browser_changed.wait(), 1)
                    except asyncio.TimeoutError:
                        pass
                    if browser_downloads:
                        continue
                break
            if gate.blocked:
                try:
                    await asyncio.wait_for((browser_changed if browser_session else download_started).wait(), 3)
                except asyncio.TimeoutError:
                    pass
                if browser_downloads:
                    continue
                break
            await asyncio.sleep(0.2)
        allowed = not gate.blocked or gate.reason == "observation_unknown_request"
        result["native_download_count"] = len(downloads)
        result["native_browser_download_count"] = len(browser_downloads)
        source_kind = "native_blob"
        content_type = (saved or {}).get("content_type")
        if saved and saved.get("native_response"):
            result["native_response"] = saved["native_response"]
        if saved and saved.get("response_fields"):
            result["native_response_fields"] = saved["response_fields"]
            result["native_business_status"] = saved.get("business_status")
        if allowed and browser_downloads:
            if len(browser_downloads) != 1:
                result["error"] = "record_download_ambiguous"
                return result
            native = browser_downloads[0]
            parsed = urlsplit(native["url"])
            same_origin = f"{parsed.scheme}://{parsed.netloc}" == province.origin
            same_blob = native["url"].startswith("blob:" + province.origin + "/")
            file_ids = set(parse_qs(parsed.query).get("fileId", []))
            identity_matches = bool(expected_ids & file_ids) if expected_ids and same_origin else native.get("suggestedFilename") == name
            if not (same_origin or same_blob) or not identity_matches or not re.fullmatch(r"[A-Fa-f0-9-]{16,80}", native["guid"]):
                result["error"] = "record_download_identity_unverified"
                return result
            progress = browser_progress.get(native["guid"], {})
            result["native_download_failed"] = progress.get("state") != "completed"
            native_path = staging / native["guid"]
            if progress.get("state") != "completed" or not native_path.is_file():
                result["error"] = "record_native_download_unavailable"
                return result
            if native_path.stat().st_size > 64 * 1024 * 1024:
                result["error"] = "record_native_download_unavailable"
                return result
            native_path.chmod(0o600)
            payload = native_path.read_bytes()
            source_kind = "native_download"
            result["download_transport"] = "browser_cdp_completion"
        elif allowed and downloads:
            if len(downloads) != 1:
                result["error"] = "record_download_ambiguous"
                return result
            download = downloads[0]
            parsed = urlsplit(download.url)
            same_origin = f"{parsed.scheme}://{parsed.netloc}" == province.origin
            same_blob = download.url.startswith("blob:" + province.origin + "/")
            file_ids = set(parse_qs(parsed.query).get("fileId", []))
            identity_matches = bool(expected_ids & file_ids) if expected_ids and same_origin else download.suggested_filename == name
            if not (same_origin or same_blob) or not identity_matches:
                result["error"] = "record_download_identity_unverified"
                return result
            failure = await asyncio.wait_for(download.failure(), province.policy.request_timeout_seconds)
            result["native_download_failed"] = failure is not None
            if failure:
                result["error"] = "record_native_download_failed"
                return result
            native_path = await asyncio.wait_for(download.path(), province.policy.request_timeout_seconds)
            if native_path is None or Path(native_path).stat().st_size > 64 * 1024 * 1024:
                result["error"] = "record_native_download_unavailable"
                return result
            payload = Path(native_path).read_bytes()
            source_kind = "native_download"
        elif not allowed or not saved or saved.get("error") or saved.get("pending"):
            result["error"] = (saved or {}).get("error") or "record_attachment_not_captured"
            return result
        else:
            payload = base64.b64decode(saved["base64"], validate=True)
            if len(payload) != saved["bytes"]:
                raise ValueError("observation_query_attachment_invalid")
            if saved.get("native_response"):
                source_kind = saved["native_response"]["source"]
        if not payload:
            result["error"] = "record_attachment_empty"
            return result
        try:
            value = json.loads(payload)
        except (ValueError, UnicodeError):
            value = None
        if isinstance(value, dict):
            from . import platform
            code = platform.business_status(value)
            if code not in (None, *platform.SUCCESS_STATUS):
                result.update(error="record_attachment_business_error", native_business_status=code,
                              native_response_fields=list(value)[:50])
                return result
        suffix = Path(name).suffix.lower()
        if suffix not in {".csv", ".txt"}:
            from .excel import ContainerError, check_document
            try:
                suffix = check_document(payload)["format"]
            except ContainerError as error:
                result.update(error="record_attachment_content_unverified", container_check=str(error))
                return result
        digest = hashlib.sha256(payload).hexdigest()
        relative = f"evidence/query-files/{plan['attempt_id']}/{digest}{suffix}"
        save_bytes(province.instance() / relative, payload)
        result["attachments"].append({"name": name, "file": relative, "sha256": digest,
                                       "bytes": len(payload), "format": suffix, "content_type": content_type,
                                       "source": source_kind,
                                       "requires_gate_reconciliation": gate.blocked})
        gate.record("query_attachment_retained", menu_id=menu["id"], attempt_id=plan["attempt_id"], **result["attachments"][-1])
        return result
    finally:
        frame.page.remove_listener("download", downloaded)
        try:
            if download_armed:
                await frame.evaluate(DOWNLOAD_DISARM_JS)
        finally:
            if browser_session:
                try:
                    await browser_session.send("Browser.setDownloadBehavior", {
                        "behavior": "default", "eventsEnabled": False, **browser_context_options})
                finally:
                    await browser_session.detach()


async def _query_sample(frame, province, menu, gate, plan, *, before_query_click=None):
    """Set inspected filters and click only a visible, native read-only query button."""
    before = await frame.evaluate(QUERY_CONTROLS_JS)
    gate.record("menu_query_plan", menu_id=menu["id"], attempt_id=plan["attempt_id"],
                alias=plan["alias"], mode=plan["mode"], plan_sha256=hashlib.sha256(
                    json.dumps(plan, ensure_ascii=False, sort_keys=True).encode()).hexdigest())
    steps = list(plan.get("steps", []))
    explicitly_set = {step["selector"] for step in steps}
    for control in before["controls"]:
        key = {"date": "sample_date", "daterange": "sample_date",
               "datetimerange": "sample_date", "datetime": "sample_date",
               "month": "sample_month", "monthrange": "sample_month", "year": "sample_year"}.get(control["type"])
        if control["type"] == "text" and re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(control.get("value", ""))) and re.search("日期|date", control.get("label", ""), re.I):
            key = "sample_date"
        if key and key in plan and control["selector"] not in explicitly_set and not control["readonly"] and not control["disabled"]:
            value = plan[key]
            if control["type"] in ("datetime", "datetimerange"):
                value += " 23:59:59" if re.search("结束|end", control.get("label", ""), re.I) else " 00:00:00"
            steps.append({"kind": "fill", "selector": control["selector"], "value": value})
        if (plan.get("choose_loaded_defaults") and control["selector"] not in explicitly_set
                and (control["tag"] == "SELECT" or "select" in control["type"].lower())
                and control.get("value") in (None, "", []) and not control["disabled"]):
            steps.append({"kind": "select_first_loaded", "selector": control["selector"]})
    for number, step in enumerate(steps, 1):
        if gate.closed:
            break
        controls = await frame.evaluate(QUERY_CONTROLS_JS)
        matches = [control for control in controls["controls"] if control["selector"] == step["selector"]]
        if len(matches) != 1 or matches[0]["disabled"]:
            raise ValueError("observation_query_control_not_loaded")
        control = matches[0]
        locator = frame.locator(control["selector"])
        gate.record("menu_query_control_intent", menu_id=menu["id"], attempt_id=plan["attempt_id"],
                    step=number, kind=step["kind"], label=control["label"], value=step.get("value"))
        if step["kind"] == "fill":
            if control["tag"] != "INPUT" or control["readonly"] or control["type"] in ("checkbox", "radio", "file", "submit", "button"):
                raise ValueError("observation_query_control_not_editable")
            await locator.fill(step["value"], timeout=10000)
            await locator.press("Tab", timeout=10000)
        elif control["tag"] == "SELECT":
            if step["kind"] == "select_first_loaded":
                choices = [option for option in control["options"] if option.get("value") not in (None, "") and not option["disabled"]]
                if not choices:
                    raise ValueError("observation_query_no_loaded_option")
                await locator.select_option(str(choices[0]["value"]))
            elif step["kind"] == "select":
                if not any(str(option["value"]) == step["value"] and not option["disabled"] for option in control["options"]):
                    raise ValueError("observation_query_option_not_loaded")
                await locator.select_option(step["value"])
        else:
            if "select" not in control["type"].lower():
                raise ValueError("observation_query_control_not_select")
            await locator.click(timeout=10000)
            await _settle(gate)
            if gate.closed:
                break
            options = await frame.evaluate(QUERY_CONTROLS_JS)
            if step["kind"] == "select_first_loaded":
                choices = [option for dropdown in options["dropdowns"] for option in dropdown["options"]
                           if option.get("label") and not option["disabled"]]
                if not choices:
                    await locator.press("Escape", timeout=10000)
                    raise ValueError("observation_query_no_loaded_option")
                if len(options["dropdowns"]) != 1:
                    raise ValueError("observation_query_option_not_unique")
                gate.record("menu_query_loaded_default_intent", menu_id=menu["id"], attempt_id=plan["attempt_id"],
                            label=control["label"], option_label=choices[0]["label"])
                await frame.locator(choices[0]["selector"]).click(timeout=10000)
            elif step["kind"] == "select":
                choices = [option for dropdown in options["dropdowns"] for option in dropdown["options"]
                           if option["label"] == step["value"] and not option["disabled"]]
                if len(choices) != 1:
                    raise ValueError("observation_query_option_not_unique")
                await frame.locator(choices[0]["selector"]).click(timeout=10000)
        await _settle(gate)
    query_count = 0
    if plan["mode"] == "query" and not gate.closed and before_query_click is not None:
        await before_query_click(frame)
    if plan["mode"] == "query" and not gate.closed:
        controls = await frame.evaluate(QUERY_CONTROLS_JS)
        choices = [button for button in controls["buttons"] if not button["disabled"]
                   and (not plan.get("query_selector") or button["selector"] == plan["query_selector"])]
        if len(choices) != 1:
            raise ValueError("observation_query_button_not_unique")
        gate.record("menu_query_intent", menu_id=menu["id"], attempt_id=plan["attempt_id"],
                    alias=plan["alias"], controls=controls["controls"], button_text=choices[0]["text"])
        count = gate.counts["business"]
        await frame.locator(choices[0]["selector"]).click(timeout=15000)
        await _settle(gate)
        await _survey(frame.page, province.origin, gate=gate, wait_for_lazy=True, content_quiet_seconds=3)
        await _settle(gate)
        query_count = gate.counts["business"] - count
    return {"controls_before": before, "controls_after": await frame.evaluate(QUERY_CONTROLS_JS),
            "query_business_requests": query_count}


async def _query_disclosure_pages(page, frame, province, menu, gate, plan, captured, capture_tasks):
    from .heilongjiang_recon_paging import observe_next_page

    contract_path = province.directory / "offline-replay/disclosure.json"
    contract = json.loads(contract_path.read_bytes())

    async def run_phase(stage, action=None):
        await _settle(gate)
        await _alarm(page, province, gate)
        if gate.closed:
            raise ValueError("observation_query_disclosure_gate_closed")
        if capture_tasks:
            await asyncio.gather(*list(capture_tasks))
        log_path = gate.log.path
        start_offset = log_path.stat().st_size
        start_capture = len(captured)
        seen_before = gate.business_seen
        gate.record("menu_disclosure_page_intent", menu_id=menu["id"], alias=plan["alias"],
                    attempt_id=plan["attempt_id"], stage=stage)
        query = None
        if action is None:
            query = await _query_sample(frame, province, menu, gate, plan)
        else:
            await action()
            await _settle(gate)
            await _survey(page, province.origin, gate=gate, wait_for_lazy=True, content_quiet_seconds=3)
        await _settle(gate)
        await _alarm(page, province, gate)
        if gate.blocked:
            raise ValueError("observation_query_disclosure_blocked")
        if capture_tasks:
            await asyncio.gather(*list(capture_tasks))
        with log_path.open("rb") as stream:
            stream.seek(start_offset)
            events = [json.loads(line) for line in stream.readlines()]
        sends = [event for event in events if event["event"] == "business_request"]
        responses = [event for event in events if event["event"] == "business_response"]
        sources = captured[start_capture:]
        if len(sends) != 1 or len(responses) != 1 or len(sources) != 1 or gate.business_seen != seen_before + 1:
            raise ValueError("observation_query_disclosure_response_not_unique")
        sent, response, source = sends[0], responses[0], sources[0]
        if (sent.get("sequence") != response.get("sequence") or type(sent.get("sequence")) is not int
                or sent.get("menu_id") != menu["id"] or response.get("menu_id") != menu["id"]
                or (sent.get("method"), sent.get("path")) != source[1:3]
                or response.get("outcome") != "finished" or response.get("business_status") != "0"
                or response.get("http_status") != source[3]):
            raise ValueError("observation_query_disclosure_response_mismatch")
        request = {key: sent[key] for key in ("sequence", "at", "method", "path", "query", "body")}
        request["response_at"] = response["at"]
        if source[5] is not None:
            request["plain_request_scope"] = source[5]
        return request, source, query

    async def take_shots(screen, current_page):
        before = gate.business_seen
        shots = await _screenshots(page, frame, province, menu, screen, gate,
                                   query_plan={**plan, "result_page": current_page, "query_executed": True})
        await _settle(gate)
        await _alarm(page, province, gate)
        if gate.blocked or len(shots) != 2 or not all(shot.get("sha256") for shot in shots) or gate.business_seen != before:
            raise ValueError("observation_query_disclosure_screenshot_unverified")
        return shots

    evidence, query = await observe_next_page(frame, menu, plan, contract, gate, run_phase, take_shots)
    if query is None:
        query = {"query_business_requests": 0}
    query["disclosure_paging"] = evidence
    if evidence["status"] != "ui_and_response_matched":
        query["error"] = evidence.get("reason", "observation_query_disclosure_unverified")
        gate.record("menu_query_unverified", menu_id=menu["id"], attempt_id=plan["attempt_id"], reason=query["error"])
    return query


def _query_assessment(query, data, *, blocked):
    """Record observed query content without equating a blank renderer to empty data."""
    tables = data.get("tables", []) if data else []
    rendered_rows = sum(len(table["rows"]) for table in tables)
    native_rows = sum(len(table["native_data"]) for table in tables
                      if isinstance(table.get("native_data"), list))
    assessment = {"status": "unverified", "reason": None, "rendered_rows": rendered_rows,
                  "native_rows": native_rows, "dataset_completeness_verified": False,
                  "table_viewports": [table.get("viewport") for table in tables]}
    if blocked:
        assessment["reason"] = "observation_blocked"
    elif not query or not query.get("query_business_requests"):
        assessment["reason"] = "query_request_not_observed"
    elif query.get("error"):
        assessment["reason"] = query["error"]
    elif not data or data.get("loading"):
        assessment["reason"] = "result_loading_or_unavailable"
    elif rendered_rows or native_rows or data.get("charts"):
        assessment.update(status="queried_nonempty", reason="visible_or_loaded_content")
    elif tables and all(table.get("native_data") == [] or any(
            re.fullmatch(r"\s*(?:暂无数据|暂无记录|无数据|无记录|No data|No records)\s*", str(text), re.I)
            for text in table.get("empty_text", [])) for table in tables):
        assessment.update(status="queried_empty", reason="explicit_empty_result")
    else:
        assessment["reason"] = "empty_result_not_confirmed" if tables else "result_container_missing"
    return assessment


async def menu_observe(page, province, menus, budget, *, gate_factory=ObserveGate):
    cached = json.loads((province.instance() / "evidence/menu_tree.json").read_text(encoding="utf-8"))
    if cached.get("schema") != "pmos-menu-tree/1" or cached.get("province") != province.id:
        raise ValueError("observation_menu_tree_required")
    if cached.get("valid") is False or cached.get("requests", {}).get("business_seen", 0):
        raise ValueError("observation_menu_tree_requires_review")
    cached_menus = _select(cached, menus)
    plans, batch = _query_plans(province, menus)
    if batch and any(plan["menu_id"] != menu["id"] for plan, menu in zip(plans, cached_menus, strict=True)):
        raise ValueError("observation_query_batch_requires_menu_ids")
    plan = plans[0] if plans and not batch else None

    def record_query_intent(current_plan):
        save_bytes(province.instance() / "evidence/query-intents" / (current_plan["attempt_id"] + ".json"),
                   (json.dumps({"at": timestamp(), "plan": current_plan}, ensure_ascii=False, indent=2) + "\n").encode())

    if plan:
        record_query_intent(plan)
    gate = _gate(page, province, budget, passive=True, gate_factory=gate_factory)
    completed, armed = [], []
    capture_tasks, captured, image_responses = set(), [], []
    single_image = bool(plan and plan.get("single_result_image"))
    click_boundary = None
    active_menu_id = None

    async def mark_query_boundary(frame):
        nonlocal click_boundary
        await _settle(gate)
        await _alarm(page, province, gate)
        if capture_tasks:
            await asyncio.gather(*list(capture_tasks))
        click_boundary = (gate.log.path.stat().st_size, len(image_responses), gate.business_seen,
                          await frame.evaluate(QUERY_DATA_JS))

    async def capture_response(response, request_menu, current_plan):
        try:
            await response.finished()
            payload = await response.body()
            from . import platform
            try:
                value = json.loads(payload)
            except (ValueError, UnicodeError):
                value = None
            code = platform.business_status(value)
            if code not in (None, *platform.SUCCESS_STATUS):
                return  # Permission/error responses are never retained as indicator data.
            request_scope = None
            if current_plan.get("disclosure_next_page") and current_plan["alias"] == "HL236":
                from .heilongjiang_recon_paging import plain_request_scope
                request_scope = plain_request_scope(current_plan["alias"], response.request.post_data)
            snapshot = (dict(request_menu), response.request.method, urlsplit(response.request.url).path,
                        response.status, payload, request_scope)
            captured.append(snapshot)
            return snapshot
        except Exception:
            gate.record("query_snapshot_unavailable", attempt_id=current_plan["attempt_id"])

    def response_event(response):
        category, request_menu = gate._seen.get(response.request, (None, None))
        if not plan or category != "business" or request_menu["menu_id"] != active_menu_id:
            return
        is_error = response.status >= 400
        if is_error and not single_image:
            return

        async def read_response(plan_at_response):
            if not is_error:
                return await capture_response(response, request_menu, plan_at_response)

        task = asyncio.create_task(read_response(plan))
        if single_image:
            # Headers arrive in the order of the serial gate sends. Keep that
            # order even if reading one response body finishes after another.
            image_responses.append(task)
        capture_tasks.add(task)
        task.add_done_callback(capture_tasks.discard)

    async with gate:
        if plans:
            page.context.on("response", response_event)
        watch = asyncio.create_task(_watch(page, province, gate))
        try:
            await _alarm(page, province, gate)
            selected = []
            if not gate.closed:
                tree = await _tree(page, province.origin, province_id=province.id)
                await _settle(gate)
                await _alarm(page, province, gate)
                if not gate.closed:
                    selected = _select(tree, menus)
            if not gate.closed:
                for frame in _frames(page, province.origin):
                    await frame.evaluate(ARM_JS, {"same_page_popup": bool(plan and plan.get("same_page_popup"))})
                    armed.append(frame)
                    if gate.closed:
                        break
                if not gate.closed:
                    gate.passive = False
            for index, menu in enumerate(selected):
                await _alarm(page, province, gate)
                if gate.closed:
                    break
                if batch:
                    plan = plans[index]
                    if plan["menu_id"] != menu["id"]:
                        raise ValueError("observation_query_plan_menu_changed")
                    captured.clear()
                    image_responses.clear()
                    click_boundary = None
                    single_image = True
                    record_query_intent(plan)
                gate.select_menu(menu)
                active_menu_id = menu["id"]
                if province.id == "heilongjiang":
                    gate.budget = min(budget, gate.counts["business"] + 10)
                    gate.record("menu_business_budget", menu_id=menu["id"], menu_path=menu["path"],
                                menu_limit=10, command_limit=budget, admission_limit=gate.budget)
                gate.record("menu_open_intent", menu_id=menu["id"], menu_path=menu["path"], intent="即将打开", route=menu.get("route"))
                target_frame = _frames(page, province.origin)[menu["frame_index"]]
                open_script = OPEN_DISCLOSURE_JS if province.id == "heilongjiang" and menu.get("source") == "loaded_disclosure_component" else OPEN_JS
                opened = await target_frame.evaluate(open_script, {**menu, "same_page_popup": bool(plan and plan.get("same_page_popup"))})
                if not opened.get("opened"):
                    gate.stop("observation_menu_not_opened")
                    entry = {"menu_id": menu["id"], "menu_path": menu["path"], "status": "需要人工检查", "opened": False,
                             "reason": gate.reason, "opening_reason": opened.get("reason"),
                             "dom_matches": opened.get("matches")}
                    gate.record("menu_interrupted", **entry)
                    completed.append(entry)
                    break
                if opened.get("native_selector"):
                    await target_frame.locator(opened["native_selector"]).click(timeout=15000)
                if plan and plan.get("same_page_popup"):
                    await _settle(gate)
                same_page_url = opened.get("same_page_url")
                if plan and plan.get("same_page_popup") and not same_page_url:
                    same_page_url = await target_frame.evaluate("() => window[Symbol.for('pmos.observe.guard')]?.same_page_target || null")
                if same_page_url:
                    if not plan or not plan.get("same_page_popup") or not same_page_url.startswith(province.origin + "/"):
                        raise ValueError("observation_same_page_target_invalid")
                    gate.record("menu_same_page_navigation_intent", menu_id=menu["id"],
                                attempt_id=plan["attempt_id"], path=urlsplit(same_page_url).path)
                    # Frame contexts are expected to disappear during this one
                    # native same-tab navigation. HTTP admission remains armed.
                    watch.cancel()
                    await asyncio.gather(watch, return_exceptions=True)
                    try:
                        await page.goto(same_page_url, wait_until="domcontentloaded", timeout=30000)
                    finally:
                        watch = asyncio.create_task(_watch(page, province, gate))
                await _settle(gate)
                await _alarm(page, province, gate)
                if gate.blocked:
                    entry = {"menu_id": menu["id"], "menu_path": menu["path"], "status": "需要人工检查", "opened": True,
                             "reason": gate.reason, "requests": dict(gate.by_menu.get(menu["id"], {}))}
                    gate.record("menu_interrupted", **entry)
                    completed.append(entry)
                    break
                frame, survey = await _survey(page, province.origin, gate=gate, wait_for_lazy=province.id == "heilongjiang",
                                             content_quiet_seconds=3 if province.id == "heilongjiang" else 0)
                service_error = await _visible_service_error(page, province) if not gate.blocked else None
                query = None
                if service_error:
                    query = {"query_business_requests": 0, "error": "service_unavailable", "service_error": service_error}
                    gate.record("menu_service_unavailable", menu_id=menu["id"], service_error=service_error,
                                action="skip_without_retry")
                elif plan and not gate.closed:
                    try:
                        if plan.get("disclosure_next_page"):
                            query = await _query_disclosure_pages(page, frame, province, menu, gate, plan,
                                                                  captured, capture_tasks)
                        else:
                            query = await _query_sample(frame, province, menu, gate, plan,
                                                        before_query_click=mark_query_boundary if single_image else None)
                    except ValueError as error:
                        if not str(error).startswith("observation_query_"):
                            raise
                        query = {"query_business_requests": 0, "error": str(error),
                                 "controls_after": await frame.evaluate(QUERY_CONTROLS_JS)}
                        gate.record("menu_query_unverified", menu_id=menu["id"], attempt_id=plan["attempt_id"], reason=str(error))
                if (plan and "open_record_index" in plan and query and query["query_business_requests"]
                        and not query.get("error") and not gate.closed):
                    query["listing_data"] = await frame.evaluate(QUERY_DATA_JS)
                    try:
                        query["record_evidence"] = await _query_record(frame, province, menu, gate, plan,
                                                                      listing_data=query["listing_data"])
                    except Exception as error:
                        from .faults import Fault
                        if not isinstance(error, Fault):
                            raise
                        query["record_evidence"] = {"error": error.code, "record_opened": False, "attachments": []}
                        gate.record("query_record_unverified", menu_id=menu["id"], attempt_id=plan["attempt_id"], reason=error.code)
                await _settle(gate)
                await _alarm(page, province, gate)
                if province.id == "heilongjiang" and not gate.blocked:
                    waited = survey.get("render_wait_seconds")
                    survey = await frame.evaluate(SURVEY_JS, {"reset_scroll": True})
                    if waited is not None:
                        survey["render_wait_seconds"] = waited
                    await _settle(gate)
                    await _alarm(page, province, gate)
                if query and query.get("record_evidence", {}).get("record_opened") and await frame.locator('.el-dialog:visible').count() == 1:
                    survey["data_selector"] = ".el-dialog:visible"
                shot_plan = {**plan, "query_executed": bool(query and query["query_business_requests"])} if plan else None
                if shot_plan and query and query.get("record_evidence", {}).get("record"):
                    shot_plan["record_publication"] = query["record_evidence"]["record"]
                image_binding, image_data, image_seen = None, None, None
                if plan and plan.get("disclosure_next_page"):
                    screenshots = [shot for item in (query or {}).get("disclosure_paging", {}).get("pages", [])
                                   for shot in item["screenshots"]]
                elif single_image:
                    from .heilongjiang_recon_image import bind_query_image

                    screenshots = []
                    if click_boundary and query and not query.get("error") and not gate.blocked and not service_error:
                        if capture_tasks:
                            await asyncio.gather(*list(capture_tasks))
                        offset, source_index, seen_before, before_data = click_boundary
                        with gate.log.path.open("rb") as stream:
                            stream.seek(offset)
                            events = [json.loads(line) for line in stream]
                        image_data = await frame.evaluate(QUERY_DATA_JS)
                        assessment = _query_assessment(query, image_data, blocked=gate.blocked)
                        sources = await asyncio.gather(*image_responses[source_index:])
                        image_binding = bind_query_image(menu, plan, assessment, image_data, survey,
                                                         events, sources, query["controls_after"],
                                                         before_data=before_data)
                        if image_binding:
                            image_seen = seen_before + image_binding["business_requests_in_click_window"]
                        if image_binding and gate.business_seen == image_seen and not gate.blocked:
                            async def unchanged_during_capture():
                                await _settle(gate)
                                await _alarm(page, province, gate)
                                if gate.blocked or gate.business_seen != image_seen:
                                    return False
                                return (image_data == await frame.evaluate(QUERY_DATA_JS)
                                        and query["controls_after"] == await frame.evaluate(QUERY_CONTROLS_JS)
                                        and survey.get("pagination_details") == (await frame.evaluate(SURVEY_JS)).get("pagination_details")
                                        and not gate.blocked and gate.business_seen == image_seen)

                            screenshots = await _screenshots(page, frame, province, menu, survey, gate,
                                                             query_plan=shot_plan, validate_full=unchanged_during_capture)
                else:
                    screenshots = [] if service_error else await _screenshots(page, frame, province, menu, survey, gate, query_plan=shot_plan)
                await _settle(gate)
                await _alarm(page, province, gate)
                entry = {"menu_id": menu["id"], "menu_path": menu["path"],
                         "status": "需要人工检查" if gate.blocked else "预算用完" if gate.closed else "已观察",
                         **{key: value for key, value in survey.items() if key != "data_selector"},
                         "requests": dict(gate.by_menu.get(menu["id"], {})), "screenshots": screenshots}
                if service_error:
                    entry.update(status="服务不可用", service_error=service_error)
                if plan:
                    data = await frame.evaluate(QUERY_DATA_JS) if not gate.blocked and not service_error else None
                    assessment = _query_assessment(query, data, blocked=gate.blocked)
                    if single_image and not gate.blocked and not service_error:
                        if (len(screenshots) == 1 and image_binding and image_data == data
                                and gate.business_seen == image_seen):
                            assessment["single_result_image"] = image_binding
                        elif assessment["status"] != "unverified":
                            assessment.update(status="unverified", reason="single_result_image_not_bound")
                    rows, native_rows = assessment["rendered_rows"], assessment["native_rows"]
                    status = assessment["status"]
                    if service_error:
                        status = "service_unavailable"
                        assessment.update(status=status, reason="native_service_unavailable")
                    query_result = {"at": timestamp(), "attempt_id": plan["attempt_id"], "alias": plan["alias"],
                                    "menu_id": menu["id"], "menu_path": menu["path"], "status": status,
                                    "result_assessment": assessment,
                                    "query": query, "survey": survey, "data": data, "screenshots": screenshots,
                                    "requests": gate.summary(), "response_snapshots": []}
                    await gate.wait_idle()
                    if capture_tasks:
                        await asyncio.gather(*list(capture_tasks))
                    if not gate.blocked and not service_error:
                        for request_menu, method, path, http_status, payload, _ in captured:
                            digest = hashlib.sha256(payload).hexdigest()
                            relative = f"evidence/query-data/{plan['attempt_id']}/{digest}.bin"
                            save_bytes(province.instance() / relative, payload)
                            query_result["response_snapshots"].append({"menu_id": request_menu["menu_id"], "method": method,
                                "path": path, "http_status": http_status, "file": relative, "sha256": digest, "bytes": len(payload)})
                    relative = "evidence/query-attempts/" + plan["attempt_id"] + ".json"
                    save_bytes(province.instance() / relative, (json.dumps(query_result, ensure_ascii=False, indent=2) + "\n").encode())
                    entry["query_evidence"] = {"attempt_id": plan["attempt_id"], "alias": plan["alias"],
                                               "status": status, "file": relative, "rows": native_rows or rows}
                gate.record("menu_observed", **entry)
                completed.append(entry)
                if query and query.get("record_evidence", {}).get("record_opened") and not gate.blocked:
                    from .browser import ui
                    gate.record("query_record_close_intent", menu_id=menu["id"], attempt_id=plan["attempt_id"])
                    await ui.close_dialog(frame, ".el-dialog:visible", province.policy.request_timeout_seconds)
                    await _settle(gate)
                if batch:
                    plan = None
        except Exception:
            _page_unknown(gate)
        finally:
            if plans:
                page.context.remove_listener("response", response_event)
                if capture_tasks:
                    await asyncio.gather(*list(capture_tasks), return_exceptions=True)
            watch.cancel()
            await asyncio.gather(watch, return_exceptions=True)
            await gate.wait_idle()
            for frame in armed:
                try:
                    if province.id == "heilongjiang" and getattr(frame, "is_detached", lambda: False)():
                        continue
                    await frame.evaluate(DISARM_JS)
                except Exception:
                    gate.stop("observation_guard_restore_unknown")
    return {"ok": gate.reason in (None, "observation_budget_exhausted") and not gate.blocked and not gate.error,
            "menus": completed, "requests": gate.summary()}
