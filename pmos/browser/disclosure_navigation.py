"""Open reviewed disclosure leaves and diagnose mismatched native views."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path
import re
import time
from urllib.parse import urlsplit

from ..faults import Fault, driver_gone

OPEN_DISCLOSURE_JS = Path(__file__).with_name("disclosure_tree.js").read_text(encoding="utf-8")
HOME_PATHS = frozenset({
    "/px-settlement-infpubquery/ipDisclosureApply/getLatest",
    "/px-settlement-infpubquery/ipDisclosureApply/getHot",
})
HOME_VIEW = "disclosure_home_view_selected"
WRONG_VIEW = "disclosure_target_view_not_mounted"
NEW_DIRECTORY_COLUMN = "new_directory_column_requires_review"
OPEN_FAILURES = frozenset({
    "disclosure_component_missing", "disclosure_tree_node_missing", "disclosure_tree_path_mismatch",
    "disclosure_tree_level_mismatch", "disclosure_ancestor_not_expanded",
})
LEAF_FAILURES = OPEN_FAILURES | {HOME_VIEW, WRONG_VIEW}
FLAGS = ("disclosure_tree_lazy", "disclosure_tree_node_found", "disclosure_tree_node_found_before_expansion",
         "disclosure_home_request_seen", "component_view_id_matches_menu", "tree_selection_matches_menu",
         "loading_mask_visible", "report_frame_unique")
COUNTS = {"disclosure_tree_node_level": 20, "disclosure_tree_node_level_before_expansion": 20,
          "disclosure_ancestors_expanded": 19, "visible_target_component_count": 10000}
NAME = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,63}")

VIEW_JS = r"""({component, menuId}) => { // PMOS_DISCLOSURE_VIEW_DIAGNOSTIC
  const views = new Set();
  function visit(vm) {
    if (!vm || views.has(vm) || views.size >= 4000) return;
    views.add(vm);
    for (const child of vm.$children || []) visit(child);
  }
  for (const el of document.querySelectorAll('*')) visit(el.__vue__?.$root || el.__vue__);
  const visible = el => el instanceof Element && el.isConnected && el.getClientRects().length &&
    getComputedStyle(el).visibility !== 'hidden';
  const mounted = [...views].filter(vm => visible(vm.$el));
  const target = mounted.filter(vm => vm.$options?.name === component);
  const trees = mounted.filter(vm => vm.$options?.name === 'chAside').map(vm => vm.$refs?.tree)
    .filter(tree => typeof tree?.getCurrentNode === 'function');
  const selected = trees.length === 1 ? trees[0].getCurrentNode()?.guid : null;
  const counts = Object.create(null);
  for (const vm of mounted) {
    const name = vm.$options?.name;
    if (typeof name !== 'string' || !/^[A-Za-z][A-Za-z0-9_-]{0,63}$/.test(name) ||
        (name !== component && /^El[A-Z]/.test(name))) continue;
    counts[name] = (counts[name] || 0) + 1;
  }
  return {
    visible_target_component_count: target.length,
    component_view_id_matches_menu: target.length === 1 && target[0].viewId != null && target[0].viewId !== ''
      ? String(target[0].viewId) === menuId : null,
    tree_selection_matches_menu: selected == null ? null : String(selected) === menuId,
    visible_view_component_counts: Object.fromEntries(Object.entries(counts).sort().slice(0, 32)),
    loading_mask_visible: [...document.querySelectorAll('.el-loading-mask')].some(visible),
    settled: document.readyState === 'complete'
  };
}"""


def disclosure_facts(value):
    if not isinstance(value, dict):
        return {}
    facts = {key: value[key] for key in FLAGS if type(value.get(key)) is bool}
    for key, maximum in COUNTS.items():
        count = value.get(key)
        if type(count) is int and 0 <= count <= maximum:
            facts[key] = count
    counts = value.get("visible_view_component_counts")
    if isinstance(counts, dict) and len(counts) <= 32:
        facts["visible_view_component_counts"] = {name: count for name, count in counts.items()
            if isinstance(name, str) and NAME.fullmatch(name) and type(count) is int and 0 < count <= 10000}
    return facts


@dataclass
class DisclosureLeaf:
    request: dict
    tree_facts: dict = field(default_factory=dict)
    view_facts: dict = field(default_factory=dict)
    clicking: bool = False
    mismatch_since: float | None = None
    home_request_seen: bool = False

    def observes(self, url, method, resource_type, origin):
        if not self.clicking or method not in ("GET", "POST") or resource_type.lower() not in ("xhr", "fetch"):
            return False
        parsed = urlsplit(url)
        return (f"{parsed.scheme}://{parsed.netloc}" == origin and parsed.path in HOME_PATHS
                and parsed.path != self.request["path"])

    def diagnostic(self):
        return {**self.tree_facts, **self.view_facts, "disclosure_home_request_seen": self.home_request_seen}

    def mismatch(self, snapshot, *, quiet, now):
        facts = self.view_facts = disclosure_facts(snapshot)
        wrong = (facts.get("visible_target_component_count") == 0
                 or facts.get("component_view_id_matches_menu") is False)
        if (snapshot.get("settled") is not True or facts.get("report_frame_unique") is not True
                or facts.get("loading_mask_visible") is not False or not wrong):
            self.mismatch_since = None
            return None
        if not (self.home_request_seen or quiet and facts.get("tree_selection_matches_menu") is True):
            self.mismatch_since = None
            return None
        if self.mismatch_since is None:
            self.mismatch_since = now
        grace = 0.5 if self.home_request_seen else 3.0
        if now - self.mismatch_since >= grace:
            return HOME_VIEW if self.home_request_seen else WRONG_VIEW
        return None


def _chain(menu, menus):
    path = menu["path"]
    if not 2 <= len(path) <= 20 or path[0] != "disclosure":
        return None
    chain = []
    for depth in range(2, len(path) + 1):
        matches = [item for item in menus if item.get("path") == path[:depth] and item.get("id")
                   and (depth < len(path) or item["id"] == menu["id"])]
        if len(matches) != 1:
            return None
        chain.append({"id": matches[0]["id"], "label": path[depth - 1]})
    return chain if len({node["id"] for node in chain}) == len(chain) else None


def _tree_args(origin, plan, menu, menus):
    if chain := _chain(menu, menus):
        entry = urlsplit(plan["entry"])
        return {"chain": chain, "origin": origin, "documentPath": entry.path, "route": entry.fragment}


async def open_disclosure_leaf(page, gate, request, plan, menu, menus, *, check, timeout, evidence_marker=None):
    """Operate the live ElTree inside the caller's armed leaf navigation."""
    if gate.stage != "leaf" or gate.navigation_request is not request:
        raise Fault("disclosure_tree_path_mismatch", "local", unsent=True)
    leaf = gate.disclosure_leaf = DisclosureLeaf(request)
    gate.last_disclosure_leaf = leaf

    def refuse(reason):
        if not isinstance(reason, str) or reason not in OPEN_FAILURES:
            reason = "disclosure_tree_node_missing"
        gate.record("disclosure_leaf_open_failed", reason=reason, **leaf.diagnostic())
        raise Fault(reason, "local", unsent=True, detail={"pinned_preparation": leaf.diagnostic()})

    if not (args := _tree_args(gate.origin, plan, menu, menus)):
        refuse("disclosure_tree_path_mismatch")
    try:
        async with asyncio.timeout(timeout + 0.25):
            prepared = await page.evaluate(OPEN_DISCLOSURE_JS, {**args, "action": "expand", "waitMs": int(timeout * 1000)})
    except TimeoutError:
        refuse("disclosure_ancestor_not_expanded")
    leaf.tree_facts = disclosure_facts(prepared)
    if not isinstance(prepared, dict) or prepared.get("prepared") is not True:
        refuse(prepared.get("reason") if isinstance(prepared, dict) else None)
    await check()
    leaf.clicking = True
    click = {**args, "action": "click", "waitMs": 0}
    if trace := evidence_marker or getattr(gate, "directory_evidence_leaf_marker", None):
        click["evidenceMarker"] = trace
    opened = await page.evaluate(OPEN_DISCLOSURE_JS, click)
    for key in ("disclosure_tree_node_found", "disclosure_tree_node_level", "disclosure_ancestors_expanded"):
        leaf.tree_facts.pop(key, None)
    leaf.tree_facts.update({key: value for key, value in disclosure_facts(opened).items() if "before_expansion" not in key})
    if not isinstance(opened, dict) or opened.get("opened") is not True:
        refuse(opened.get("reason") if isinstance(opened, dict) else None)
    gate.record("disclosure_leaf_opened", **leaf.diagnostic())


def reviewed_disclosure_navigator(navigator):
    """Add common leaf handling to the registered navigator's existing lifecycle."""
    class ReviewedDisclosureNavigator(navigator):
        async def ensure_frame(self, request):
            self.gate.last_disclosure_leaf = None
            try:
                return await super().ensure_frame(request)
            except Fault as fault:
                leaf = self.gate.last_disclosure_leaf
                if (leaf is not None and fault.unsent and
                        fault.code in ("heilongjiang_report_selection_not_ready", "heilongjiang_report_content_not_ready")):
                    fault.detail["pinned_preparation"] = {**leaf.diagnostic(), **fault.detail.get("pinned_preparation", {})}
                raise

        async def _entry(self, plan):
            current = await super()._entry(plan)
            if current and plan["disclosure"] and (prepare := getattr(self.gate, "prepare_disclosure_entry", None)):
                if not await prepare(_tree_args(self.gate.origin, plan, *current)):
                    return None
            return current

        async def _open_menu(self, plan, menu, menus):
            if not plan["disclosure"]:
                return await super()._open_menu(plan, menu, menus)
            marker = (await self.gate.trace_native_configuration(self.gate.navigation_request)
                      if getattr(self.gate, "native_directory_action", False) else None)
            await open_disclosure_leaf(self.page, self.gate, self.gate.navigation_request, plan, menu, menus,
                                       check=self._check, timeout=self.timeout, evidence_marker=marker)

        async def _ready(self, request, plan, menu, *, audit=False):
            if plan["disclosure"] and getattr(self.gate, "native_directory_action", False):
                async def native_frame():
                    # For members the marked leaf configuration and the live
                    # member model identify the mount even with stale ElTree selection.
                    if not self.gate.member_directory and not await self._selected(menu, plan):
                        return None
                    frame = await self._frame(request, plan)
                    if frame is None or self.gate.inflight:
                        return None
                    if self.gate.empty_directory_configuration_changed:
                        raise Fault(NEW_DIRECTORY_COLUMN, "local", unsent=True)
                    ready = await self.gate.native_directory_ready(frame)
                    if ready is None:
                        return None
                    if audit:
                        self.gate.query_report_ready(frame, request, ready["mount"], ready["mount"],
                                                     {"page": ready["page"], "size": ready["size"]})
                    return frame

                return await self._wait(native_frame, "heilongjiang_report_content_not_ready")
            if plan["disclosure"] and getattr(self.gate, "directory_evidence_leaf_marker", None):
                # Inspection has its own model and control checks. In
                # particular a native pager can be hidden when its total is 0.
                member_anchor = getattr(self.gate, "member_evidence_anchor", None)

                async def selected_frame():
                    if member_anchor:
                        await self._selected(menu, plan)  # Record native selection diagnostics only.
                        frame = await self._frame(request, plan)
                        if frame is not None and await self.gate.member_evidence_ready(frame):
                            return frame
                        return None
                    if await self._selected(menu, plan):
                        return await self._frame(request, plan)

                reason = ("candidate_directory_evidence_member_model_unverified"
                          if member_anchor else "heilongjiang_report_selection_not_ready")
                return await self._wait(selected_frame, reason)
            return await super()._ready(request, plan, menu, audit=audit)

        async def _selected(self, menu, plan):
            if plan["disclosure"] and getattr(self.gate, "member_directory", False):
                request = self.gate._query_request
                frame = await self._frame(request, plan)
                return frame is not None and await self.gate.native_directory_ready(frame) is not None
            if (plan["disclosure"] and (getattr(self.gate, "empty_directory_home", False)
                    or getattr(self.gate, "directory_evidence_leaf_marker", None))
                    and self.gate.last_disclosure_leaf is None):
                # A previously selected menu has no configuration for this
                # observation. Open the exact native leaf once.
                return False
            selected = await super()._selected(menu, plan)
            leaf = self.gate.disclosure_leaf
            if (not plan["disclosure"] or leaf is None or not leaf.clicking or self.gate.closed
                    or leaf.request is not self.gate.navigation_request):
                return selected
            component = plan["binding"].get("component")
            if not component:
                return selected
            try:
                async with asyncio.timeout(min(2, self.timeout)):
                    frame = await self._frame(leaf.request, plan)
                    snapshot = await frame.evaluate(VIEW_JS, {"component": component, "menuId": menu["id"]}) if frame else None
            except Exception as error:
                if driver_gone(error) or isinstance(error, Fault):
                    raise
                leaf.mismatch_since = None
                return selected
            snapshot = {**(snapshot or {}), "report_frame_unique": frame is not None}
            if selected or getattr(self.gate, "member_evidence_anchor", None):
                leaf.mismatch_since = None
                leaf.view_facts = disclosure_facts(snapshot)
                return selected
            quiet = not (self.gate.inflight or self.gate._waiting_business or getattr(self.gate, "pending", None))
            if not self.gate.closed and (reason := leaf.mismatch(snapshot, quiet=quiet, now=time.monotonic())):
                await self._check()
                detail = leaf.diagnostic()
                self.gate.record("disclosure_leaf_selection_failed", reason=reason, **detail)
                raise Fault(reason, "local", unsent=True, detail={"pinned_preparation": detail})
            return selected

    return ReviewedDisclosureNavigator
