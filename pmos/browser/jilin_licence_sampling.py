"""Prepare the approved single Jilin licence sample through the native menu."""
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

from ..faults import Fault
from ..periods import today
from .jilin_navigation import COMPREHENSIVE, MEMBER_CONFIG, JilinNavigation, navigation_plan, same_route
from .sampling import ComponentSampler, SampleGate
from .transport import ObserveGate


DATASET = "JL593"
TARGET = "/px-settlement-infpubquery/electricityLicence/getLicenceInfo"
PREPARATION_LIMIT = 16
MENU = ["综合查询", "成员信息", "电网企业信息", "电力业务许可证"]
LEAF_COMPANIONS = frozenset({
    "/px-settlement-infpubquery/electricityLicence/queryIpDisclosureApply",
    "/px-settlement-infpubmeex/ipDisclosureApply/readingUpdate",
    "/px-settlement-infpubmeex/ipMemberBrowseHistory/addOneStructured",
})


def validate_licence_preparation(plan, budget, approval):
    from ..production_jilin_filter_coverage import APPROVAL

    if len(plan.selections) != 1 or budget != 1 or approval != APPROVAL:
        raise ValueError("jilin_licence_single_sample_required")
    item, = plan.selections
    request = item.request
    if (item.spec.id != DATASET or item.spec.source.get("menu_path") != MENU or item.spec.period["kind"] != "snapshot"
            or item.period != today().isoformat() or item.page is not None or item.dimensions_key
            or tuple(request.get(key) for key in ("frame", "method", "path", "call"))
            != (COMPREHENSIVE, "POST", TARGET, "__pmosJilinQuery")):
        raise ValueError("jilin_licence_sample_scope_mismatch")
    return navigation_plan(item.spec)


class LicenceSampleGate(SampleGate):
    stage = None
    refusal = None

    def begin_operation(self, request=None):
        super().begin_operation(request)
        self.preparation_admitted = 0

    @asynccontextmanager
    async def navigation(self, stage, request):
        self.stage = stage
        self.record("jilin_licence_preparation_stage", stage=stage)
        try:
            yield
        finally:
            try:
                await self.wait_idle()
            finally:
                self.stage = None

    async def open_entry(self, page, url, *, reload=False):
        await page.goto(url, wait_until="domcontentloaded", timeout=self.timeout * 1000)

    async def _business(self, route, menu, sequence):
        from ..production import (JILIN_COMPREHENSIVE_NAVIGATION_POSTS, JILIN_COMPREHENSIVE_OPTIONAL_POSTS,
                                  JILIN_OPTIONAL_SECTION_POSTS)

        if self.closed or self.passive:
            return await super()._business(route, menu, sequence)
        request = route.request
        parsed = urlsplit(request.url)
        frame = request.frame
        if (request.method == "POST" and request.resource_type in ("xhr", "fetch") and not parsed.query
                and f"{parsed.scheme}://{parsed.netloc}" == self.origin and frame == self.page.main_frame
                and not frame.is_detached()
                and same_route(frame.url, COMPREHENSIVE, self.origin)):
            path = parsed.path
            if (path in LEAF_COMPANIONS or path in JILIN_COMPREHENSIVE_OPTIONAL_POSTS
                    or path in JILIN_OPTIONAL_SECTION_POSTS or (path == TARGET and self.stage is not None)):
                return await self._abort(route, menu, sequence, reason="jilin_licence_companion_not_sent")
            if path == TARGET and self.stage is None and self.operation is not None:
                return await super()._business(route, menu, sequence)
            allowed = ((self.stage in ("entry", "section") and path in JILIN_COMPREHENSIVE_NAVIGATION_POSTS)
                       or (self.stage == "leaf" and path == MEMBER_CONFIG))
            if allowed and self.preparation_admitted < PREPARATION_LIMIT:
                self.preparation_admitted += 1
                return await ObserveGate._business(self, route, menu, sequence)
        self.stop("jilin_licence_request_outside_scope", block=False)
        return await self._abort(route, menu, sequence)


class LicenceSampler(ComponentSampler):
    async def invoke(self, request):
        gate = self.sample_gate
        navigation = JilinNavigation(self.page, gate.engine.province, gate)
        plan = gate.licence_plan
        if not same_route(self.page.url, COMPREHENSIVE, gate.origin):
            await navigation._enter(request, plan)
        await navigation._section(request, plan)
        if not await navigation._selected(plan):
            async with gate.navigation("leaf", request):
                await navigation._leaf(plan)
                await navigation._wait(lambda: navigation._selected(plan), "jilin_licence_menu_not_selected")
        if await navigation._frame(request) != self.page.main_frame or not await navigation._selected(plan):
            raise Fault("jilin_licence_menu_not_selected", "local", unsent=True)
        await super().invoke(request)
