"""Production-only pre-click binding for pinned directory responses."""
from pathlib import Path

from ..faults import Fault
from ..province_registry import QUERY_HOOK_UNAVAILABLE
from .disclosure_navigation import disclosure_facts
from .sampling import ComponentSampler
from .transport import _FIND

PINNED_PREPARE = "pmos_response_pinned_directory"
PINNED_CALL = "async args => {" + _FIND + """
  const vm = pmosOne(args.component, args.match);
  pmosSet(vm, args.set);
  if (typeof vm[args.call] !== 'function') throw new Error('production_query_hook_unavailable');
  try {
    await vm[args.call](...(args.args || []));
  } catch (error) {
    if (error?.message === 'production_query_hook_unavailable' && error.pmosPinnedPreparation)
      return error.pmosPinnedPreparation;
    throw error;
  }
  return true;
}"""
LEGACY_COMPONENT_FACTS = "async args => {" + _FIND + """
  const matches = pmosFind(args.component, args.match).filter(vm => {
    const el = vm.$el;
    return el?.isConnected && el.getClientRects?.().length && getComputedStyle(el).visibility !== 'hidden';
  });
  const facts = {visible_target_component_count: matches.length, mount_ready: matches.length === 1};
  const view = matches.length === 1 ? matches[0].viewId : null;
  if (typeof view === 'string' && view && args.menuSHA) {
    const bytes = new TextEncoder().encode(view);
    const digest = [...new Uint8Array(await crypto.subtle.digest('SHA-256', bytes))]
      .map(byte => byte.toString(16).padStart(2, '0')).join('');
    facts.component_view_id_matches_menu = digest === args.menuSHA;
  }
  return facts;
}"""


def preparation_facts(snapshot):
    if not isinstance(snapshot, dict):
        return {}
    # Only forward the measured flags and bounded counts from the page or navigator.
    flags = ("mount_ready", "model_checked", "menu_matches_view", "loading_mask_visible",
             "configuration_bridge_returned", "ownership_begin_called", "ownership_begin_accepted",
             "pager_action_ready", "page_model_matches", "component_view_id_matches_menu",
             "tree_selection_matches_menu", "report_frame_unique")
    facts = {key: snapshot[key] for key in flags if type(snapshot.get(key)) is bool}
    if snapshot.get("ownership_begin_rejection") in ("bridge_denied", "bridge_error"):
        facts["ownership_begin_rejection"] = snapshot["ownership_begin_rejection"]
    for key in ("component_elapsed_ms", "visible_target_component_count"):
        value = snapshot.get(key)
        if type(value) is int and 0 <= value < 2**31:
            facts[key] = value
    return {**facts, **disclosure_facts(snapshot)}


class ProductionComponent(ComponentSampler):
    async def invoke(self, request):
        gate = self.sample_gate
        if not gate.native_directory_action:
            return await super().invoke(request)
        frame = await self.prepare_component(request)
        if not gate.closed:
            gate.pinned_preparation_stage("component_call")
            await gate.invoke_native_directory(frame, request)

    async def prepare_component(self, request):
        if trace := self.sample_gate.legacy_default_remount:
            trace.preparation_stage = "frame_selection"
        if self.sample_gate.response_pinned and not self.sample_gate.native_directory_action and PINNED_PREPARE not in self.scripts:
            self.scripts[PINNED_PREPARE] = Path(__file__).with_name("response_pinned_directory.js").read_text(encoding="utf-8")
        return await super().prepare_component(request)

    async def _prepare(self, frame, steps):
        if trace := self.sample_gate.legacy_default_remount:
            trace.preparation_stage = "prepare_component"
        return await super()._prepare(frame, steps)

    async def _wait_for(self, frame, condition, code):
        if code in ("preflight_condition_unmet", "component_missing"):
            stage = "preflight" if code == "preflight_condition_unmet" else "component_ready"
            if trace := self.sample_gate.legacy_default_remount:
                trace.preparation_stage = stage
            if self.sample_gate.response_pinned:
                self.sample_gate.pinned_preparation_stage(stage)
        await super()._wait_for(frame, condition, code)

    async def invoke_component(self, frame, args):
        if trace := self.sample_gate.legacy_default_remount:
            trace.preparation_stage = "component_call"
        if not self.sample_gate.response_pinned:
            return await super().invoke_component(frame, args)
        # Surface a pre-click refusal before the target timer; the native
        # request promise itself remains owned by the gate and its deadline.
        self.sample_gate.pinned_preparation_stage("component_call")
        await self.sample_gate.trace_pinned_page(frame)
        try:
            snapshot = await frame.evaluate(PINNED_CALL, args)
        except Exception as error:
            if QUERY_HOOK_UNAVAILABLE in str(error):
                raise Fault(QUERY_HOOK_UNAVAILABLE, "local") from None
            raise
        if isinstance(snapshot, dict):
            raise Fault(QUERY_HOOK_UNAVAILABLE, "local", detail={"pinned_preparation": preparation_facts(snapshot)})
