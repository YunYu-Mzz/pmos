"""Read the loaded disclosure nodes and operate one verified native report view."""
from __future__ import annotations

import asyncio
import re
from urllib.parse import urlsplit

from .inspection import ARM_JS, DISARM_JS

ENTRY = "/pxf-settlement-outnetpub/#/pxf-settlement-outnetpub/columnHomeLeftMenuNew"
PORTAL = "/#/dashboard"
SERVICE_TEXT = r"^(?:该)?服务(?:暂)?不可用[。！!]?$|^该服务暂不可用，请稍后再试[！!]"

SIGNALS = rf"""(options) => {{ // PMOS_NATIVE_MENU_SIGNALS
  const visible = e => e.isConnected && e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden';
  const text = (document.body?.innerText || '').slice(0, 200000).trim();
  let envelope;
  const raw = document.querySelector('pre')?.textContent || text;
  if (raw.length < 8192) try {{ envelope = JSON.parse(raw); }} catch {{}}
  const unavailableText = new RegExp({SERVICE_TEXT!r});
  const unavailable = unavailableText.test(text) || (String(envelope?.status) === '5030' &&
    envelope.error === 'Microservice internal exception' && /^该服务暂不可用，请稍后再试[！!]/.test(envelope.message || ''));
  const serviceNotice = options?.default_conditions && [...document.querySelectorAll(
    '.el-message-box__message,.el-message__content,.el-notification__content')].some(e => visible(e) &&
      unavailableText.test((e.innerText || '').trim()));
  return {{
    ready: document.readyState === 'complete' && ![...document.querySelectorAll('.el-loading-mask')].some(visible),
    unavailable: unavailable || serviceNotice,
    captcha: [...document.querySelectorAll('[id*=captcha],[class*=captcha],.geetest_holder,.nc-container,.yidun_control,[class*=slider-verify],iframe[src*=captcha]')].some(visible),
    auth: [...document.querySelectorAll('input[type=password]')].some(visible) || /请重新登[录陆]|未登[录陆]|会话已[过注]|登录(?:已)?(?:过期|失效|超时)/.test(text),
    denied: ['403','40302'].includes(String(envelope?.status)) || /无权访问|没有(?:该|此)接口访问权限/.test(text),
    rate: /访问频繁|访问过于频繁|请求过于频繁|请求太频繁|限流|too many requests/i.test(text) ||
      (!unavailable && !serviceNotice && !options?.service_response && /稍后再试/.test(text)),
    popup: !!window[Symbol.for('pmos.observe.guard')]?.refused,
    route_failed: !!window[Symbol.for('pmos.observe.guard')]?.route_failed
  }};
}}"""

# A report may reuse a Vue component. The source code alone is insufficient
# unless it is unique in the loaded tree or the component echoes the node ID.
# Return an element only from that component, never a document-wide iframe.
REPORT_FRAME = r"""({id, component, info_code, source_unique, opening}, doc = document) => { // PMOS_NATIVE_MENU_FRAME
  const connected = e => e instanceof doc.defaultView.Element && e.isConnected;
  const visible = e => connected(e) && e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden';
  const mounted = opening ? connected : visible;
  const views = new Set();
  const visit = vm => {
    if (!vm || views.has(vm)) return;
    views.add(vm);
    for (const child of vm.$children || []) visit(child);
  };
  for (const e of doc.querySelectorAll('*')) visit(e.__vue__?.$root || e.__vue__);
  const activeTrees = [...views].filter(vm => visible(vm.$el) && typeof vm.getCurrentNode === 'function');
  const currentIds = activeTrees.map(vm => String(vm.getCurrentNode()?.guid ?? '')).filter(Boolean);
  const reports = [...views].filter(vm => mounted(vm.$el) &&
    (vm.$options?.name === component || vm.$options?.name === 'spotgoods') &&
    (info_code == null ? String(vm.viewId ?? '') === id : String(vm.infoCode ?? '') === info_code) &&
    (vm.viewId != null && vm.viewId !== '' ? String(vm.viewId) === id :
      (currentIds.length ? currentIds.length === 1 && currentIds[0] === id : source_unique)));
  const frames = new Set(reports.flatMap(vm => vm.$el.matches('iframe') ? [vm.$el] : [...vm.$el.querySelectorAll('iframe')]).filter(mounted));
  // Read src from the exact visible element. No assignment or navigation.
  if (frames.size !== 1) return null;
  return [...frames][0];
}"""


class MenuIssue(ValueError):
    """A known local failure with no unaccounted network outcome."""


def same_origin(url, origin):
    try:
        parsed = urlsplit(url)
        return f"{parsed.scheme}://{parsed.netloc}" == origin
    except (ValueError, TypeError):
        return False


def same_route(url, expected, origin):
    parsed, wanted = urlsplit(url), urlsplit(expected)
    return same_origin(url, origin) and (parsed.path, parsed.fragment.split("?", 1)[0]) == (wanted.path, wanted.fragment)


def document_url(url):
    return urlsplit(url)._replace(fragment="").geturl()


def _redacted_controls(snapshot):
    return {"filters": [{"label": c["label"], "kind": c["type"], "tag": c["tag"],
                         "disabled": c["disabled"], "readonly": c["readonly"], "options": len(c["options"])}
                        for c in snapshot["controls"]],
            "query_buttons": [{"label": b["text"], "disabled": b["disabled"]} for b in snapshot["buttons"]]}


def _filter_plan(controls, day):
    steps = []
    for control in controls:
        if control["disabled"]:
            continue
        kind, value = control["type"].lower(), control["value"]
        if control["tag"] == "SELECT" or kind in ("elselect", "select"):
            choices = [o for o in control["options"] if not o["disabled"] and isinstance(o["value"], (int, str))
                       and type(o["value"]) is not bool and o["value"] != ""]
            option = next((o for o in choices if o["value"] == value), choices[0] if choices else None)
            if option is None:
                raise MenuIssue("native_menu_options_unproved")
            steps.append((control, option["value"], option["label"]))
            continue
        if kind == "text" and re.search(r"日期|date", control["label"], re.I) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(value)):
            kind = "date"
        fixed = {"date": day, "daterange": day, "month": day[:7], "monthrange": day[:7], "year": day[:4]}.get(kind)
        if kind in ("datetime", "datetime-local", "datetimerange"):
            end = re.search(r"结束|截止|end", control["label"], re.I)
            fixed = day + ("T" if kind == "datetime-local" else " ") + ("23:59:59" if end else "00:00:00")
        if fixed is None:
            raise MenuIssue("native_menu_control_unproved")
        if control["readonly"] and value != fixed:
            raise MenuIssue("native_menu_date_readonly")
        steps.append((control, fixed, None))
    return steps


class NativeReport:
    def __init__(self, page, province, gate):
        # The province branch supplies the existing disclosure and form readers.
        from .inspection import DISCLOSURE_TREE_JS, OPEN_DISCLOSURE_JS, QUERY_CONTROLS_JS

        self.page, self.origin, self.gate = page, province.origin, gate
        self.tree_js, self.open_js, self.controls_js = DISCLOSURE_TREE_JS, OPEN_DISCLOSURE_JS, QUERY_CONTROLS_JS
        self.login_routes = province.browser.get("login_routes", ["#/outNet", "#/login", "/login", "/signin"])
        self.timeout = gate.timeout * 1000
        self.armed = set()

    async def signals(self, frame):
        if not same_origin(frame.url, self.origin):
            return {}
        parsed = urlsplit(frame.url)
        for current in (parsed.path.lower(), "#" + parsed.fragment.split("?", 1)[0].lower()):
            if any(current == str(route).lower() or current.startswith(str(route).lower().rstrip("/") + "/")
                   for route in self.login_routes):
                self.gate.stop("observation_login_route")
                return {}
        if self.gate.default_conditions:
            flags = await frame.evaluate(SIGNALS, {"default_conditions": True,
                                                   "service_response": self.gate.current_unavailable()})
        else:
            flags = await frame.evaluate(SIGNALS)
        for key, reason in (("captcha", "observation_captcha"), ("auth", "observation_login_form"),
                            ("denied", "observation_business_denied"), ("rate", "observation_rate_limited"),
                            ("popup", "observation_new_page_attempted"), ("route_failed", "observation_route_unknown")):
            if flags.get(key):
                self.gate.stop(reason)
                break
        return flags

    async def loaded(self):
        if not same_origin(self.page.url, self.origin):
            self.gate.stop("observation_left_origin")
            return []
        if not (await self.signals(self.page)).get("ready") or self.gate.closed:
            return []
        if not same_route(self.page.url, ENTRY, self.origin):
            return []
        tree = await self.page.evaluate(self.tree_js)
        if tree.get("truncated"):
            raise MenuIssue("native_menu_tree_truncated")
        return tree["menus"]

    async def open_entry(self):
        if not same_route(self.page.url, PORTAL, self.origin):
            raise MenuIssue("native_menu_entry_unproved")
        await self.page.goto(self.origin + ENTRY, wait_until="domcontentloaded", timeout=self.timeout)

    async def arm(self, frame):
        if frame not in self.armed:
            await frame.evaluate(ARM_JS)
            self.armed.add(frame)

    async def disarm(self):
        for frame in self.armed:
            if frame == self.page or not frame.is_detached():
                await frame.evaluate(DISARM_JS)

    async def open(self, node):
        await self.arm(self.page)
        answer = await self.page.evaluate(self.open_js, node)
        if not answer.get("opened"):
            raise MenuIssue("native_menu_open_failed")

    async def owns_frame(self, frame, node, url, *, opening=False, admission=None):
        def step(name):
            if admission is not None:
                admission["step"] = name

        step("frame_parent")
        if frame.parent_frame != self.page.main_frame or not same_origin(url, self.origin):
            return False
        if not same_route(self.page.url, ENTRY, self.origin):
            return False
        step("owner_lookup")
        handle = await self.page.evaluate_handle(REPORT_FRAME, {**node, "opening": opening})
        try:
            owner = handle.as_element()
            if owner is None:
                return False
            # Start from the parent's iframe element. The child's first
            # document is paused and its execution context need not exist yet.
            step("owner_content_frame")
            if await owner.content_frame() != frame:
                return False
            step("owner_src")
            src = await owner.evaluate("owner => owner.isConnected ? owner.src : null")
            return same_origin(src or "", self.origin) and document_url(src) == document_url(url)
        finally:
            await handle.dispose()

    async def report_frame(self, node):
        reports = [frame for frame in self.page.frames if self.gate.loaded_document(frame)
                   and await self.owns_frame(frame, node, frame.url)]
        if len(reports) > 1:
            raise MenuIssue("native_menu_report_frame_not_unique")
        return reports[0] if reports else None

    async def ready(self, node):
        deadline = asyncio.get_running_loop().time() + self.gate.timeout
        while not self.gate.closed and asyncio.get_running_loop().time() < deadline:
            await self.signals(self.page)
            frame = await self.report_frame(node)
            if frame is not None:
                flags = await self.signals(frame)
                if (flags.get("ready") or flags.get("unavailable")) and not self.gate.closed:
                    return frame, flags.get("unavailable", False)
            await asyncio.sleep(0.15)
        return None, False

    async def _require_active(self, frame, node):
        await self.signals(self.page)
        await self.signals(frame)
        if self.gate.closed or not self.gate.loaded_document(frame) or not await self.owns_frame(frame, node, frame.url):
            raise MenuIssue("native_menu_report_changed")

    async def prepare(self, frame, node, day, item):
        await self._require_active(frame, node)
        snapshot = await frame.evaluate(self.controls_js)
        item["controls"] = _redacted_controls(snapshot)
        buttons = [button for button in snapshot["buttons"] if not button["disabled"]]
        if len(buttons) != 1:
            raise MenuIssue("native_menu_query_button_not_unique")
        steps = _filter_plan(snapshot["controls"], day)
        await self.arm(frame)
        for control, value, label in steps:
            await self._require_active(frame, node)
            current = await frame.evaluate(self.controls_js)
            matches = [c for c in current["controls"] if c["selector"] == control["selector"]]
            if len(matches) != 1 or any(matches[0][k] != control[k] for k in ("label", "type", "tag", "disabled", "readonly")):
                raise MenuIssue("native_menu_control_changed")
            if matches[0]["value"] == value:
                continue
            locator = frame.locator(control["selector"])
            if label is None:
                await locator.fill(value, timeout=self.timeout)
                await locator.press("Tab", timeout=self.timeout)
            elif control["tag"] == "SELECT":
                await locator.select_option(str(value), timeout=self.timeout)
            else:
                await locator.click(timeout=self.timeout)
                await self.gate.wait_idle(quiet=0.3)
                await self._require_active(frame, node)
                dropdowns = (await frame.evaluate(self.controls_js))["dropdowns"]
                matches = [o for d in dropdowns for o in d["options"] if not o["disabled"] and o["label"] == label]
                if len(dropdowns) != 1 or len(matches) != 1:
                    raise MenuIssue("native_menu_options_unproved")
                await frame.locator(matches[0]["selector"]).click(timeout=self.timeout)
            await self.gate.wait_idle(quiet=0.3)
        await self._require_active(frame, node)
        final = await frame.evaluate(self.controls_js)
        expected = {c["selector"]: value for c, value, _ in steps}
        actual = {c["selector"]: c["value"] for c in final["controls"] if not c["disabled"]}
        if expected != actual or [b for b in final["buttons"] if not b["disabled"]] != buttons:
            raise MenuIssue("native_menu_filters_not_applied")
        return final, buttons[0]["selector"]

    async def click(self, frame, node, prepared):
        await self._require_active(frame, node)
        snapshot, selector = prepared
        # Recheck controls and click in the same JS turn, so a replaced button
        # cannot receive a late locator click after the final check.
        return await frame.evaluate("""({snapshot, selector}) => {
          const read = (""" + self.controls_js + """);
          if (JSON.stringify(read()) !== JSON.stringify(snapshot)) return false;
          const button = document.querySelector(selector);
          if (!button || button.disabled || button.getAttribute('aria-disabled') === 'true') return false;
          button.click();
          return true;
        }""", {"snapshot": snapshot, "selector": selector})
