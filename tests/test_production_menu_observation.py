"""Offline: synthetic native menus and requests. The observation gate owns every forward."""
import asyncio
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from observation_helpers import CDPSession, Context, Page, Request, Response, Route

from pmos.browser.native_menu_defaults import DISCLOSURE_TARGETS, NativeActionTrace
from pmos.browser.native_menu_observation import ENTRY, MenuIssue, PORTAL, _filter_plan
from pmos.browser.observation import province_owner
from pmos.browser.native_menu_redirects import meter_redirects
from pmos.ledger import Ledger
from pmos.production_accounting import initialize_accounting
from pmos.production_menu_observation import FORM_PATH, Limits, MAPPING_PATH, Menu, MenuGate, _observe, plan_menus, run_menu_observation
from pmos.province import Province
from pmos.state import StateStore

ORIGIN = "https://example.invalid"
DAY = "2026-11-20"
AUTH = "/px-gateway/GatewayConfig/security"
BACKGROUND = "/px-gateway/systemTime/getSystemTime"
KEEPALIVE = "/px-common-authority/framework/login/forAWhile"
QUERY = "/synthetic/query"
PARENT = "/px-settlement-infpubquery/ipHomeMenu/queryParent"
CHANGE_TYPE = "/px-settlement-infpubquery/ipHomeMenu/changeInformationTypeIdNew"
UNAVAILABLE = {"status": 5030, "error": "Microservice internal exception", "message": "该服务暂不可用，请稍后再试！"}
DIRECTORY_QUERY = "/px-settlement-infpubquery/ipDisclosureApply/getData"
PORTAL_QUERY = "/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport998"
DEFAULT_PAGER = {"page": 3, "size": 20}


def node(i):
    return {"id": f"synthetic-{i}", "path": ["disclosure", "分组", f"合成报表{i}"],
            "info_code": f"private-source-{i}", "component": "spotgoods", "source": "loaded_disclosure_component"}


def menu(i):
    item = node(i)
    return Menu(f"HL{i:03}", tuple(item["path"]), sha256(item["id"].encode()).hexdigest())


class WirePage(Page):
    def __init__(self):
        super().__init__()
        self.url = ORIGIN + ENTRY
        self.page = self.main_frame = self
        self.context.pages, self.workers = [self], []
        self.context.route_web_socket = AsyncMock()
        listeners = Context()
        self.on, self.remove_listener = listeners.on, listeners.remove_listener
        self.cdp = CDPSession(self)
        self.sends, self.opens, self.queries = [], [], []
        self.nodes = [node(i) for i in range(1, 14)]
        self.unavailable = set()
        self.active = None
        self.status = 200
        self.try_login_request = False

    def report(self, path="/report"):
        frame = type("Frame", (), {})()
        frame.page, frame.parent_frame, frame.url = self, self, ORIGIN + path
        return frame

    async def attempt(self, path, gate, *, method="POST", kind="xhr", frame=None, body=None, data=None, status=200,
                      redirected=None, failure=None, location=None, raw=None, proved=True):
        response = Response(status, data, error=failure)
        request = Request(ORIGIN + path, method=method, resource_type=kind, body=body, response=response)
        request.frame = self if frame is None else frame
        request.redirected_from = redirected
        request.proved = proved
        if raw is not None:
            request.post_data = raw

        async def continue_():
            # A forwarded request must already have a complete durable reservation.
            rows = [json.loads(line) for line in gate.log.path.read_text().splitlines()]
            reserved = [row for row in rows if row["event"] == "native_menu_route_reserved"]
            assert len(reserved) == len(self.sends) + 1 and reserved[-1]["path"] == path.split("?")[0]
            self.sends.append((path, reserved[-1]))

            def completed(req):
                if self.context.handler is None:
                    gate._response_event(req.answer)
                    (gate._request_failed if failure else gate._request_finished)(req)
                else:
                    self.context.emit("response", req.answer)
                    self.context.emit("requestfailed" if failure else "requestfinished", req)

            if location:
                async def dispatch(event):
                    self.cdp.emit("Fetch.requestPaused", event)
                    while True:
                        for method, params in self.cdp.calls:
                            if params and params.get("requestId") == event["requestId"]:
                                return method
                        await asyncio.sleep(0)

                frame_id = "synthetic-frame"
                decision = await dispatch({"requestId": "redirect-source", "frameId": frame_id,
                                           "request": {"url": request.url, "method": method}, "responseStatusCode": status,
                                           "responseHeaders": [{"name": "Location", "value": location}]})
                if decision == "Fetch.failRequest":
                    request.answer = None  # Aborting the 3xx prevents Chrome from starting its follow-up.
                    return
                child = Request(ORIGIN + location, method=method, resource_type=kind)
                child.frame, child.redirected_from = request.frame, request
                sent = await dispatch({"requestId": "redirect-hop", "frameId": frame_id, "redirectedRequestId": "redirect-source",
                                       "request": {"url": child.url, "method": method}})
                if sent == "Fetch.continueRequest":
                    last = json.loads(gate.log.path.read_text().splitlines()[-1])
                    assert last["event"] == "native_menu_route_reserved" and last["path"] == location and last["redirected"]
                    self.sends.append((location, last))
                    completed(child)
            completed(request)

        route = Route(request)
        route.continue_ = AsyncMock(side_effect=continue_)
        await (self.context.handler or gate.handle)(route)
        return route


class Native:
    def __init__(self, page, province, gate):
        self.page, self.gate = page, gate

    async def loaded(self):
        if self.page.try_login_request:
            self.page.try_login_request = False
            route = await self.page.attempt(AUTH, self.gate)
            assert route.aborted.is_set()
        return self.page.nodes if self.page.url == ORIGIN + ENTRY else []

    async def signals(self, frame):
        return {"ready": True}

    async def open_entry(self):
        await self.page.attempt(ENTRY.split("#")[0], self.gate, method="GET", kind="document")
        self.page.url = ORIGIN + ENTRY

    async def open(self, selected):
        self.page.opens.append(selected["id"])
        self.page.active = selected
        await self.page.attempt(MAPPING_PATH, self.gate, body={"tableName": selected["info_code"]})
        self.frame = self.page.report(f"/report-{selected['id']}")
        await self.page.attempt(self.frame.url.removeprefix(ORIGIN), self.gate, method="GET", kind="document", frame=self.frame,
                                data=UNAVAILABLE if selected["id"] in self.page.unavailable else None)

    async def owns_frame(self, frame, node, url, *, opening=False, admission=None):
        if admission is not None:
            admission["step"] = "owner_src"
        return self.page.active == node and frame is self.frame and url == frame.url

    async def ready(self, node):
        return self.frame, node["id"] in self.page.unavailable

    async def prepare(self, frame, node, day, item):
        item["controls"] = {"filters": [{"label": "日期", "kind": "date"}], "query_buttons": []}
        return day

    async def click(self, frame, node, prepared):
        self.page.queries.append(prepared)
        await self.page.attempt(QUERY, self.gate, frame=frame, body={"date": prepared, "scope": None}, status=self.page.status)
        return True

    async def disarm(self):
        pass


class DefaultWire(Native):
    async def loaded(self):
        return [node for node in self.page.nodes if (node["source"] == "loaded_disclosure_component") ==
                (self.page.url == ORIGIN + ENTRY)]

    async def open_entry(self):
        await self.page.attempt(self.gate.entry.split("#")[0], self.gate, method="GET", kind="document")
        self.page.url = ORIGIN + self.gate.entry

    async def directory_view(self, node, **_):
        return DEFAULT_PAGER if self.page.active == node else None

    async def open(self, selected):
        self.page.opens.append(selected["id"])
        self.page.active = selected
        if selected["kind"] == "directory":
            self.frame = self.page
        else:
            url = FORM_PATH + "?viewlet=fixture" if selected["kind"] == "report" else "/pxf-synthetic-report/"
            if selected["kind"] == "report":
                await self.page.attempt(MAPPING_PATH, self.gate, body={"tableName": selected["info_code"]}, data={
                    "status": 0, "data": {"tableName": selected["info_code"], "url": url}})
            self.frame = self.page.report(url)
            await self.page.attempt(url, self.gate, frame=self.frame, method="GET", kind="document",
                                    data=UNAVAILABLE if selected["id"] in self.page.unavailable else None)
        if not self.gate.current_unavailable():
            await self.target(selected, proved=False)  # A default page load before the explicit action.

    async def prepare(self, frame, node, day, item):
        self.prepared = {"pager": DEFAULT_PAGER, "filters": [{"kind": "date", "value": "2026-11-21"},
                          {"kind": "select", "value": "option-beta"}]}
        item.update(controls=self.prepared, active_menu=self.gate.menu.receipt())
        return self.prepared

    async def verifies_query(self, request, node):
        return request.proved and self.page.active == node

    async def target(self, node, *, proved=True, data=None, status=200, failure=None):
        route = {"report": FORM_PATH, "directory": DIRECTORY_QUERY, "portal": PORTAL_QUERY}[node["kind"]]
        payload = {"report": {"raw": "op=fr_form&cmd=load_report_content"},
                   "directory": {"body": {"data": {"menuId": node["id"]}, "pageInfo": {"pageNum": 3, "pageSize": 20}}},
                   "portal": {"body": {"day": "2026-11-21"}}}[node["kind"]]
        return await self.page.attempt(route, self.gate, frame=self.frame, proved=proved, data=data, status=status,
                                       failure=failure, **payload)

    async def click(self, frame, node, prepared):
        self.page.queries.append(prepared)
        if node["kind"] == "report":
            await self.page.attempt(FORM_PATH, self.gate, frame=frame, raw="op=fr_dialog&cmd=parameters_d")
        late = await self.target(node, proved=False)
        assert late.aborted.is_set()
        await self.target(node, status=self.page.status, data=getattr(self.page, "query_responses", {}).get(node["id"]),
                          failure=getattr(self.page, "query_failure", None))
        duplicate = await self.target(node)
        assert duplicate.aborted.is_set()
        return True


class NativeMenuTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.directory = self.root / "profiles/heilongjiang"
        self.directory.mkdir(parents=True)
        (self.directory / "province.json").write_text(json.dumps({"id": "heilongjiang", "name": "合成省份", "origin": ORIGIN,
            "release": {"mode": "production"}, "policy": {"response_interval_seconds": .2, "request_timeout_seconds": 10}}))
        self.province = Province.load("heilongjiang", self.directory.parent)
        self.instance = self.root / "state-instances/heilongjiang"
        env = patch.dict(os.environ, PMOS_DATA=str(self.instance.parent))
        env.start()
        self.addCleanup(env.stop)
        self.tree = self.instance / "evidence/menu_tree.json"
        self.tree.parent.mkdir(parents=True)
        inventory = {"schema": "pmos-structural-inventory/1", "province": self.province.id,
                     "entries": [{"id": menu(i).alias, "menu_path": ["综合披露", *node(i)["path"][1:]]}
                                 for i in range(1, 14)]}
        (self.directory / "inventory.json").write_text(json.dumps(inventory))
        self.tree_payload = {"schema": "pmos-menu-tree/1", "province": self.province.id, "truncated": False,
                             "requests": {"business_seen": 0}, "menus": [node(i) for i in range(1, 14)]}
        self.tree.write_text(json.dumps(self.tree_payload))
        self.state = StateStore(self.instance / "state")
        self.state.set_control(stop_all=True)

    def gate(self, limits=Limits(4, 10, 50, 120), pages=13):
        page = WirePage()
        planned = tuple(menu(i) for i in range(1, pages + 1))
        gate = MenuGate(page, self.province, self.root / "run", planned, limits, self.state, asyncio.Event(), interval=0,
                        paths={"/known-dataset"})
        gate.native = Native(page, self.province, gate)
        return page, gate

    def select(self, page, gate, i):
        selected = gate.plan[i - 1].resolve(page.nodes)
        gate.select(gate.plan[i - 1], selected)
        page.active = selected
        frame = gate.native.frame = page.report()
        gate._documents[frame] = frame.url
        gate.stage, gate.frame = "query", frame
        return frame

    async def test_fifth_menu_business_refused_before_forward(self):
        page, gate = self.gate()
        frame = self.select(page, gate, 1)
        routes = [await page.attempt(QUERY, gate, frame=frame) for _ in range(5)]
        self.assertEqual([r.continue_.await_count for r in routes], [1, 1, 1, 1, 0])
        self.assertTrue(routes[4].aborted.is_set())
        self.assertEqual(gate.reason, "native_menu_business_limit")
        self.assertEqual((gate.counts()["menu_business"]["HL001"], gate.counts()["batch_business"]), (4, 4))

    async def test_51st_business_in_another_menu_refused_before_forward(self):
        page, gate = self.gate()
        for i in range(1, 14):
            frame = self.select(page, gate, i)
            for _ in range(4 if i <= 12 else 3):
                last = await page.attempt(QUERY, gate, frame=frame)
        self.assertEqual(len(page.sends), 50)
        self.assertTrue(last.aborted.is_set())
        self.assertEqual(gate.reason, "native_menu_batch_business_limit")

    async def test_11th_shared_open_call_refused_and_counts_all_four_tiers(self):
        page, gate = self.gate()
        for i in range(1, 12):
            self.select(page, gate, i)
            gate.stage = "open"
            last = await page.attempt(MAPPING_PATH, gate, body={"tableName": gate.node["info_code"]})
        self.assertTrue(last.aborted.is_set())
        self.assertEqual(gate.reason, "native_menu_shared_entry_limit")
        self.assertEqual(gate.used, {"http_routes": 10, "batch_business": 10, "shared_entry_business": 10})
        self.assertEqual(gate.per_menu, {f"HL{i:03}": 1 for i in range(1, 11)})

    async def test_entry_configuration_uses_the_same_shared_limit_as_leaf_opening(self):
        page, gate = self.gate(Limits(4, 2, 50, 120))
        gate.stage = "entry"
        for path in (PARENT, CHANGE_TYPE):
            self.assertEqual((await page.attempt(path, gate)).continue_.await_count, 1)
        self.assertEqual(gate.per_menu, {})
        self.select(page, gate, 1)
        gate.stage = "open"
        mapping = await page.attempt(MAPPING_PATH, gate, body={"tableName": gate.node["info_code"]})
        self.assertTrue(mapping.aborted.is_set())
        self.assertEqual(gate.reason, "native_menu_shared_entry_limit")
        self.assertEqual(gate.used, {"http_routes": 2, "batch_business": 2, "shared_entry_business": 2})
        self.assertEqual(gate.refusal_receipt()["refused_routes"], [
            {"method": "POST", "path": MAPPING_PATH.lower(), "stage": "open", "category": "shared_entry", "count": 1},
        ])

    async def test_entry_configuration_needs_exact_post_from_the_main_frame_during_entry(self):
        page, gate = self.gate()
        gate.stage = "entry"
        cases = [(PARENT, "GET", "xhr", None), (PARENT, "GET", "script", None),
                 (PARENT, "POST", "image", None), (PARENT, "POST", "xhr", page.report()),
                 (PARENT + "2", "POST", "xhr", None), (PARENT + "/", "POST", "xhr", None),
                 (PARENT.lower(), "POST", "xhr", None), (PARENT + ";version=private", "POST", "xhr", None)]
        for path, method, kind, frame in cases:
            with self.subTest(path=path, method=method, kind=kind, main=frame is None):
                self.assertTrue((await page.attempt(path, gate, method=method, kind=kind, frame=frame)).aborted.is_set())
        frame = self.select(page, gate, 1)
        for stage in ("open", "prepare", "query", "between_menus"):
            gate.stage = stage
            self.assertTrue((await page.attempt(PARENT, gate)).aborted.is_set())
            self.assertTrue((await page.attempt(PARENT, gate, frame=frame)).aborted.is_set())
        self.assertEqual(page.sends, [])
        self.assertIsNone(gate.reason)

    async def test_refused_entry_routes_are_grouped_without_parameter_values_or_send_budget(self):
        page, gate = self.gate()
        gate.stage = "entry"
        for path in ("/synthetic/Other;session=secretA%2FsecretA?lookup=secretB#secretC",
                     "/synthetic/other/?lookup=secretD"):
            route = await page.attempt(path, gate, body={"input": "secretE"})
            self.assertTrue(route.aborted.is_set())
        self.assertEqual(gate.refusal_receipt(), {"refused_routes": [
            {"method": "POST", "path": "/synthetic/other", "stage": "entry", "category": "unattributed", "count": 2},
        ], "refused_routes_overflow": 0})
        self.assertEqual(gate.used["http_routes"], 0)
        self.assertNotIn("secret", gate.log.path.read_text())

    async def test_121st_route_refused_and_documents_assets_auth_background_keepalive_count(self):
        page, gate = self.gate()
        gate.stage = "entry"
        await page.attempt(ENTRY.split("#")[0], gate, method="GET", kind="document")
        for path, kind, method in [(AUTH, "xhr", "POST"), (BACKGROUND, "xhr", "GET"),
                                   (KEEPALIVE, "xhr", "POST"), ("/app.css", "stylesheet", "GET")]:
            await page.attempt(path, gate, method=method, kind=kind)
        for _ in range(116):
            last = await page.attempt("/app.js", gate, method="GET", kind="script")
        self.assertTrue(last.aborted.is_set())
        self.assertEqual(len(page.sends), 120)
        self.assertEqual(gate.reason, "native_menu_route_limit")
        self.assertEqual(gate.counts()["route_categories"], {"document": 1, "auth": 1, "background": 1,
                                                            "keepalive": 1, "static": 116})
        self.assertEqual(gate.counts()["batch_business"], 0)

    async def test_cdp_meters_attributable_redirects_separately(self):
        page, gate = self.gate(Limits(4, 10, 50, 2))
        async with gate.install(meter_redirects):
            gate.stage = "entry"
            await page.attempt("/style.css", gate, method="GET", kind="stylesheet", status=302, location="/new-style.css")
        self.assertEqual([path for path, _ in page.sends], ["/style.css", "/new-style.css"])
        self.assertEqual(gate.counts()["http_routes"], 2)
        self.assertIsNone(gate.reason)

    async def test_redirect_source_is_charged_and_cdp_refuses_hop_at_route_limit(self):
        page, gate = self.gate(Limits(4, 10, 50, 1))
        async with gate.install(meter_redirects):
            gate.stage = "entry"
            await page.attempt("/style.css", gate, method="GET", kind="stylesheet", status=302, location="/new-style.css")
        self.assertEqual(gate.counts()["http_routes"], 1)
        self.assertEqual(gate.reason, "native_menu_route_limit")
        self.assertIn(("Fetch.failRequest", {"requestId": "redirect-source", "errorReason": "BlockedByClient"}), page.cdp.calls)
        self.assertEqual([path for path, _ in page.sends], ["/style.css"])
        self.assertEqual(gate.refusal_receipt()["refused_routes"], [
            {"method": "GET", "path": "/new-style.css", "stage": "entry", "category": "static", "count": 1},
        ])

    async def test_redirect_to_production_data_path_is_refused_before_followup(self):
        page, gate = self.gate()
        async with gate.install(meter_redirects):
            gate.stage = "entry"
            await page.attempt("/visual-resource", gate, method="GET", kind="image", status=302, location="/known-dataset")
        self.assertEqual(gate.reason, "native_menu_redirect_unattributed")
        self.assertEqual([path for path, _ in page.sends], ["/visual-resource"])

    async def test_unlisted_node_and_other_frames_are_refused(self):
        page, gate = self.gate(pages=1)
        with self.assertRaisesRegex(MenuIssue, "native_menu_outside_plan"):
            gate.select(menu(2), node(2))
        frame = self.select(page, gate, 1)
        for path, source in [(QUERY, page.report()), (QUERY, page), ("/known-dataset", frame)]:
            self.assertTrue((await page.attempt(path, gate, frame=source)).aborted.is_set())
        gate.stage = "open"
        self.assertTrue((await page.attempt(MAPPING_PATH, gate, body={"tableName": node(2)["info_code"]})).aborted.is_set())
        self.assertFalse(page.sends)
        self.assertEqual(gate.errors, {"native_menu_route_unattributed"})

    async def test_report_document_needs_same_mapping_table_url_and_owned_frame(self):
        page, gate = self.gate(pages=2)
        gate.select(gate.plan[0], gate.plan[0].resolve(page.nodes))
        page.active = gate.node
        source = gate.node["info_code"]
        document = FORM_PATH + "?viewlet=fixture-private-report"
        frame = gate.native.frame = page.report(document)

        async def request_document(path=document, from_frame=frame):
            return await page.attempt(path, gate, method="GET", kind="document", frame=from_frame)

        self.assertTrue((await request_document()).aborted.is_set())
        for table, url in (("fixture-other-table", document), (source, "https://other.invalid" + document)):
            await page.attempt(MAPPING_PATH, gate, body={"tableName": source},
                               data={"status": 0, "data": {"tableName": table, "url": url}})
            self.assertTrue((await request_document()).aborted.is_set())
        await page.attempt(MAPPING_PATH, gate, body={"tableName": source},
                           data={"status": 0, "data": {"tableName": source, "url": document}})
        self.assertTrue((await request_document(document + "&session=fixture-private-session")).aborted.is_set())
        self.assertTrue((await request_document(from_frame=page.report(document))).aborted.is_set())
        self.assertEqual((await request_document()).continue_.await_count, 1)
        self.assertEqual([path for path, _ in page.sends], [MAPPING_PATH] * 3 + [document])
        self.assertTrue((await request_document()).aborted.is_set())
        self.assertTrue((await page.attempt(QUERY, gate, frame=frame)).aborted.is_set())
        self.assertTrue((await page.attempt(FORM_PATH, gate)).aborted.is_set())
        self.assertTrue((await page.attempt(FORM_PATH, gate, frame=page.report(document))).aborted.is_set())
        gate.select(gate.plan[1], gate.plan[1].resolve(page.nodes))
        self.assertTrue((await request_document()).aborted.is_set())
        self.assertEqual(gate.counts()["menu_business"], {"HL001": 4, "HL002": 0})
        self.assertNotIn("fixture-private", gate.log.path.read_text())

    async def test_report_admission_diagnostics_identify_frame_access_and_owner_wait(self):
        for step in ("request_frame", "owner_content_frame"):
            with self.subTest(step=step):
                self.state.remove("block")
                page, gate = self.gate(pages=1)
                gate.select(gate.plan[0], gate.plan[0].resolve(page.nodes))
                gate.timeout = .02
                gate._mapped_report = ORIGIN + FORM_PATH, 1
                if step == "request_frame":
                    class BrokenFrameRequest(Request):
                        @property
                        def frame(self):
                            raise RuntimeError("fixture-private-frame-error")

                        @frame.setter
                        def frame(self, value):
                            pass

                    request = BrokenFrameRequest(ORIGIN + FORM_PATH, method="GET", resource_type="document")
                else:
                    request = Request(ORIGIN + FORM_PATH, method="GET", resource_type="document")
                    request.frame = page.report(FORM_PATH)

                    async def pending_owner(*_, admission, **__):
                        admission["step"] = "owner_content_frame"
                        await asyncio.Event().wait()

                    gate.native.owns_frame = pending_owner
                request.redirected_from = None
                route = Route(request)
                await gate.handle(route)
                diagnostic = gate.frame_admissions[-1]
                self.assertEqual((diagnostic["step"], diagnostic["owner_verified"], diagnostic["result"]),
                                 (step, False, "error" if step == "request_frame" else "timeout"))
                self.assertEqual(diagnostic["request_frame"], "unavailable" if step == "request_frame" else "child")
                self.assertEqual((route.abort_calls, route.continue_calls, gate.used["http_routes"]), (1, 0, 0))
                self.assertNotIn("fixture-private", gate.log.path.read_text())

    async def test_journal_failure_denies_before_continuing_and_keeps_counts_at_zero(self):
        page, gate = self.gate()
        frame = self.select(page, gate, 1)
        with patch.object(gate.log, "append", side_effect=OSError):
            refused = await page.attempt(QUERY, gate, frame=frame)
        self.assertTrue(refused.aborted.is_set())
        self.assertFalse(page.sends)
        self.assertEqual(gate.counts()["http_routes"], 0)
        self.assertEqual(self.state.blocked()["reason"], "native_menu_evidence_write_failed")

    async def batch(self, page, gate, sentinels=2):
        with patch("pmos.production_menu_observation.QUIET", 0):
            return await _observe(gate, gate.native, gate.plan, DAY, sentinels, meter_redirects)

    async def test_extra_chrome_new_tab_refuses_start_with_zero_sends_and_no_province_block(self):
        page, gate = self.gate(pages=1)
        page.context.pages.append(SimpleNamespace(url="chrome://new-tab-page/", workers=[]))
        items, login = await self.batch(page, gate, sentinels=1)
        self.assertEqual(gate.reason, "native_menu_close_chrome_new_tab")
        self.assertFalse(self.state.blocked())
        self.assertEqual(gate.browser_preflight, {"attached_page_present": True,
            "extra_pages": {"chrome_new_tab_page": 1}, "workers": 0, "service_workers": 0})
        self.assertEqual((items[0]["status"], login["http_routes"], gate.used["http_routes"]), ("not_started", 0, 0))
        self.assertEqual(page.cdp.calls, [])
        self.assertIsNone(page.context.handler)

    async def test_other_extra_pages_and_workers_keep_the_existing_block(self):
        cases = [(ORIGIN + "/second?session=secret", [], "same_origin_tab"),
                 ("chrome://settings/", [], "browser_internal"), ("chrome://newtab/", [object()], "chrome_new_tab")]
        for url, workers, kind in cases:
            with self.subTest(kind=kind):
                self.state.remove("block")
                page, gate = self.gate(pages=1)
                page.context.pages.append(SimpleNamespace(url=url, workers=workers))
                await self.batch(page, gate, sentinels=1)
                self.assertEqual(self.state.blocked()["reason"], "native_menu_browser_or_evidence_failed")
                self.assertEqual(gate.browser_preflight["extra_pages"], {kind: 1})
                self.assertEqual(gate.used["http_routes"], 0)

    async def test_two_unavailable_sentinels_never_open_third_menu_and_errors_are_deduplicated(self):
        page, gate = self.gate(pages=3)
        page.try_login_request = True
        page.unavailable = {node(1)["id"], node(2)["id"]}
        items, login = await self.batch(page, gate)
        self.assertEqual(page.opens, [node(1)["id"], node(2)["id"]])
        self.assertEqual([item["status"] for item in items], ["service_unavailable", "service_unavailable", "not_started"])
        self.assertEqual(gate.reason, "native_menu_sentinels_unavailable")
        self.assertEqual(login, {"verified": True, "http_routes": 0, "method": "loaded_page_only"})
        self.assertEqual(gate.errors, {"service_unavailable", "native_menu_sentinels_unavailable"})
        self.assertEqual(page.queries, [])

    async def test_dashboard_entry_and_native_query_are_metered_and_private_original_has_exact_sha(self):
        page, gate = self.gate(pages=1)
        page.url = ORIGIN + PORTAL
        items, login = await self.batch(page, gate, sentinels=1)
        self.assertEqual(login, {"verified": True, "http_routes": 1, "method": "metered_entry"})
        self.assertEqual(page.queries, [DAY])
        item = items[0]
        self.assertEqual((item["status"], item["target_sequence"], item["business_requests"]), ("observed", 4, 2))
        answer = item["responses"][-1]
        self.assertEqual((answer["method"], answer["path"], answer["http_status"], answer["business_status"]),
                         ("POST", QUERY, 200, "0"))
        self.assertEqual(answer["body"]["fields"], {"date": {"type": "string"}, "scope": {"type": "null"}})
        self.assertEqual((answer["rows"], answer["row_fields"]), (1, ["value"]))
        self.assertEqual(sha256((gate.path / answer["original"]).read_bytes()).hexdigest(), answer["sha256"])
        self.assertNotIn(node(1)["info_code"], gate.log.path.read_text())

    async def test_412_429_and_unknown_delivery_stop_before_next_menu(self):
        for status in (412, 429):
            with self.subTest(status=status):
                self.state.remove("block")
                page, gate = self.gate(pages=3)
                gate.path = self.root / f"protect-{status}"
                gate.log.path = gate.path / "requests.jsonl"
                page.status = status
                items, _ = await self.batch(page, gate)
                self.assertEqual(gate.reason, f"observation_http_{status}")
                self.assertEqual(page.opens, [node(1)["id"]])
                self.assertEqual([row["status"] for row in items], ["stopped", "not_started", "not_started"])
                self.assertEqual(items[0]["responses"][-1]["http_status"], status)
        self.state.remove("block")
        page, gate = self.gate()
        frame = self.select(page, gate, 1)
        await page.attempt(QUERY, gate, frame=frame, failure="synthetic incomplete response")
        self.assertTrue((await page.attempt(QUERY, gate, frame=frame)).aborted.is_set())
        self.assertEqual((gate.reason, gate.used["http_routes"]), ("observation_unknown_request", 1))

    async def test_all_reviewed_nodes_are_verified_before_any_open(self):
        page, gate = self.gate(pages=3)
        page.nodes[2]["id"] = "renamed-elsewhere"
        await self.batch(page, gate)
        self.assertFalse(page.opens)
        self.assertEqual(gate.reason, "native_menu_identity_changed")
        self.assertEqual(gate.used["http_routes"], 0)

    def test_alias_plan_uses_exact_previous_id_and_path_and_excludes_any_existing_spec(self):
        plans, evidence = plan_menus(self.province, ["HL002", "HL001"], {}, self.tree)
        self.assertEqual(plans, [menu(2), menu(1)])
        self.assertEqual(evidence["menu_tree_sha256"], sha256(self.tree.read_bytes()).hexdigest())
        with self.assertRaisesRegex(ValueError, "native_menu_alias_not_reviewed"):
            plan_menus(self.province, ["HL299"], {}, self.tree)
        with self.assertRaisesRegex(ValueError, "native_menu_identity_already_registered"):
            plan_menus(self.province, ["HL001"], {"other": SimpleNamespace(source={
                "menu_identity_sha256": menu(1).identity_sha256})}, self.tree)
        self.tree_payload["menus"].append({**node(1), "id": "duplicate"})
        self.tree.write_text(json.dumps(self.tree_payload))
        with self.assertRaisesRegex(ValueError, "native_menu_reviewed_node_not_unique"):
            plan_menus(self.province, ["HL001"], {}, self.tree)

    def defaults(self, *, same_entry=False, limits=Limits(8, 12, 60, 480)):
        nodes = [node(1), {**node(2), "is_directory": True}, node(3) if same_entry else
                 {**node(3), "source": "loaded_component_or_router", "path": ["门户组", "门户报表"]}]
        kinds = ["report", "directory", "report" if same_entry else "portal"]
        source = {"report": "linked_report", "directory": "disclosure_record_query", "portal": "report"}
        entries = [{"id": menu(i).alias, "menu_path": n["path"], "source_kind": source[k]}
                   for i, (n, k) in enumerate(zip(nodes, kinds, strict=True), 1)]
        (self.directory / "inventory.json").write_text(json.dumps({"schema": "pmos-structural-inventory/1",
            "province": self.province.id, "entries": entries}))
        self.tree.write_text(json.dumps({**self.tree_payload, "menus": nodes}))
        names = [row["id"] for row in entries]
        planned, _ = plan_menus(self.province, names, {}, self.tree, default_conditions=True)
        self.assertEqual([m.kind for m in planned], kinds)
        page = WirePage()
        page.nodes = nodes
        gate = MenuGate(page, self.province, self.root / "run", planned, limits, self.state, asyncio.Event(),
                        interval=0, paths=DISCLOSURE_TARGETS | {"/known-dataset"})
        gate.native = DefaultWire(page, self.province, gate)
        return page, gate

    async def default_batch(self, gate):
        with patch("pmos.production_menu_observation.QUIET", 0):
            return await _observe(gate, gate.native, gate.plan, None, None, meter_redirects)

    async def test_default_batch_has_three_scoped_shapes_and_uses_one_ledger_and_meter(self):
        page, gate = self.defaults()
        items, login = await self.default_batch(gate)
        self.assertTrue(login["verified"])
        self.assertEqual([item["status"] for item in items], ["observed"] * 3)
        self.assertEqual([item["query_requests"] for item in items], [1, 1, 1])
        self.assertEqual(gate.counts()["route_categories"], {"shared_entry": 1, "report_document": 2, "automatic": 3,
                                                             "companion": 1, "target": 3, "document": 1})
        self.assertEqual(gate.used["http_routes"], len(page.sends))
        self.assertEqual(sum(row["count"] for row in gate.refusal_receipt()["refused_routes"]
                             if row["category"] == "target_already_sent"), 3)
        self.assertEqual(sum(row["count"] for row in gate.refusal_receipt()["refused_routes"]
                             if row["category"] == "query_initiator_unproved"), 3)
        for item in items:
            target = item["target_response"]
            self.assertEqual((target["http_status"], target["business_status"], target["rows"]), (200, "0", 1))
            self.assertTrue(target["native_query_verified"])
            self.assertEqual(sha256((gate.path / target["original"]).read_bytes()).hexdigest(), target["sha256"])
            self.assertEqual(item["controls"]["pager"], DEFAULT_PAGER)

    def test_default_plans_refuse_changed_identity_for_each_shape_and_registered_path(self):
        page, gate = self.defaults()
        for planned, original in zip(gate.plan, page.nodes, strict=True):
            with self.subTest(kind=planned.kind):
                with self.assertRaisesRegex(MenuIssue, "native_menu_identity_changed"):
                    planned.resolve([{**original, "id": "other"}])
                with self.assertRaisesRegex(ValueError, "native_menu_not_unregistered"):
                    plan_menus(self.province, [planned.alias], {"other": SimpleNamespace(source={"menu_path": original["path"]})},
                               self.tree, default_conditions=True)

    async def test_default_directory_refuses_wrong_column_or_page_and_target_redirect(self):
        page, gate = self.defaults()
        async with gate.install(meter_redirects):
            report, directory = gate.plan[:2]
            gate.select(report, report.resolve(page.nodes))
            gate.select(directory, directory.resolve(page.nodes))
            page.active = gate.node
            gate.frame, gate.stage = page, "query"
            gate.native.prepared = {"pager": DEFAULT_PAGER}
            for column, page_no in [("other", 3), (gate.node["id"], 1)]:
                route = await page.attempt(DIRECTORY_QUERY, gate, body={"data": {"menuId": column},
                                                                      "pageInfo": {"pageNum": page_no, "pageSize": 20}})
                self.assertTrue(route.aborted.is_set())
            self.assertEqual(gate.used["http_routes"], 0)
            await page.attempt(DIRECTORY_QUERY, gate, status=307, location=DIRECTORY_QUERY,
                               body={"data": {"menuId": gate.node["id"]}, "pageInfo": {"pageNum": 3, "pageSize": 20}})
        self.assertEqual(len(page.sends), 1)
        self.assertFalse(gate.blocked)
        self.assertEqual((gate.results[-1]["http_status"], gate.results[-1]["redirect"]), (307, "refused"))

    async def test_default_480th_route_settles_before_next_menu(self):
        page, gate = self.defaults()
        gate.stage = "entry"
        for _ in range(475):
            await page.attempt("/fixture.css", gate, method="GET", kind="stylesheet")
        # Begin the menu pass after the already metered bootstrap. The open,
        # auto-load, companion and first query use the five remaining routes.
        gate.stage = "login_check"
        items, _ = await self.default_batch(gate)
        self.assertEqual(len(page.sends), 480)
        self.assertEqual(gate.reason, "native_menu_route_limit")
        self.assertEqual([item["status"] for item in items], ["observed", "not_started", "not_started"])
        self.assertEqual([item["query_requests"] for item in items], [1, 0, 0])
        self.assertFalse(gate.blocked)

    async def test_default_5030_at_open_and_after_click_keep_the_batch_moving(self):
        page, gate = self.defaults()
        page.unavailable = {page.nodes[0]["id"]}
        page.query_responses = {page.nodes[1]["id"]: UNAVAILABLE}
        items, _ = await self.default_batch(gate)
        self.assertEqual([item["status"] for item in items], ["service_unavailable", "service_unavailable", "observed"])
        self.assertEqual([item["query_requests"] for item in items], [0, 1, 1])
        self.assertEqual(items[0]["responses"][-1]["business_status"], "5030")
        self.assertEqual(items[1]["target_response"]["business_status"], "5030")
        self.assertFalse(gate.blocked)

    async def test_default_protection_stops_before_next_menu(self):
        for status, body, reason in ((200, {"status": 401}, "observation_business_unauthenticated"),
                                     (200, {"status": 40302}, "observation_business_denied"),
                                     (401, None, "observation_http_401"), (429, None, "observation_http_429")):
            with self.subTest(status=status, body=body):
                self.state.remove("block")
                page, gate = self.defaults()
                gate.path = self.root / reason
                gate.log.path = gate.path / "requests.jsonl"
                page.query_responses, page.status = {page.nodes[0]["id"]: body}, status
                items, _ = await self.default_batch(gate)
                self.assertEqual(gate.reason, reason)
                self.assertEqual([item["status"] for item in items], ["stopped", "not_started", "not_started"])
                self.assertEqual([item["query_requests"] for item in items], [1, 0, 0])

    async def test_default_unknown_target_delivery_spends_the_reservation_and_stops(self):
        page, gate = self.defaults()
        page.query_failure = "synthetic delivery unknown"
        items, _ = await self.default_batch(gate)
        self.assertEqual(gate.reason, "observation_unknown_request")
        self.assertEqual([item["status"] for item in items], ["stopped", "not_started", "not_started"])
        self.assertEqual([item["query_requests"] for item in items], [1, 0, 0])
        self.assertEqual(items[0]["target_response"]["outcome"], "delivery_or_evidence_unknown")
        self.assertEqual(sum(row["category"] == "target" for _, row in page.sends), 1)

    async def test_default_menu_observation_writes_only_its_private_evidence(self):
        (self.instance / "state/.worker.lock").touch()
        path = self.instance / "ledger.sqlite3"
        with closing(Ledger(path)) as ledger:
            initialize_accounting(ledger)
        checksum = sha256(path.read_bytes()).hexdigest()
        page, _ = self.defaults()
        driver = SimpleNamespace(stop=AsyncMock())
        with (patch("pmos.browser.observation._province_lock_directory", return_value=self.root / "owners"),
              patch("pmos.production_menu_observation.ensure_receipt", return_value={"receipt_sha256": "ab" * 32}),
              patch("pmos.production_menu_observation.QUIET", 0)):
            with province_owner(self.province.id):
                pass  # The stopped production owner has already created its lock file.
            result = await run_menu_observation(self.province, ["HL001", "HL002", "HL003"], None, None,
                                                Limits(8, 12, 60, 480), "合成批准", attach=AsyncMock(return_value=(driver, page)),
                                                stopped=asyncio.Event(), record=Mock(), native_factory=DefaultWire)
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["default_conditions"])
        self.assertEqual(sha256(path.read_bytes()).hexdigest(), checksum)
        evidence = self.instance / result["receipt"]
        self.assertEqual(evidence.parent.stat().st_mode & 0o777, 0o700)
        self.assertTrue(all((evidence.parent / item["target_response"]["original"]).is_file() for item in result["menus"]))

    async def test_default_trace_requires_marker_unique_wire_and_current_loader(self):
        frame = object()
        trace = NativeActionTrace(None, frame, ("frame-id", "loader-id"), "marker", 20)
        request = Request(ORIGIN + DIRECTORY_QUERY, body={"data": {"menuId": "fixture"}})
        request.frame = frame
        event = {"frameId": "frame-id", "loaderId": "loader-id", "type": "XHR", "requestId": "1",
                 "request": {"url": request.url, "method": "POST", "postData": request.post_data},
                 "initiator": {"type": "script", "stack": {"parent": {"callFrames": [{"functionName": "marker"}]}}}}
        trace.observe(event)
        with patch.object(trace, "frame_document", return_value=trace.document) as document:
            self.assertTrue(await trace.verified(request))
            document.return_value = ("frame-id", "next-loader")
            self.assertFalse(await trace.verified(request))
            document.return_value = trace.document
            trace.observe({**event, "requestId": "2", "initiator": {}})
            self.assertFalse(await trace.verified(request))

    async def test_entry_point_holds_both_locks_and_writes_receipt_without_production_attempts(self):
        (self.instance / "state/.worker.lock").touch()
        path = self.instance / "ledger.sqlite3"
        run_inputs = {"native_factory": Native, "stopped": asyncio.Event(), "record": Mock()}
        with closing(Ledger(path)) as ledger:
            initialize_accounting(ledger)
            ledger.db.execute("CREATE TABLE owner_fixture (a INT)")
        page = WirePage()
        page.try_login_request = True
        driver = SimpleNamespace(stop=AsyncMock())
        attach = AsyncMock(return_value=(driver, page))
        with (patch("pmos.browser.observation._province_lock_directory", return_value=self.root / "owners"),
              patch("pmos.production_menu_observation.ensure_receipt", return_value={"receipt_sha256": "ab" * 32}),
              patch("pmos.production_menu_observation.QUIET", 0)):
            with province_owner(self.province.id):
                with self.assertRaisesRegex(ValueError, "province_browser_already_owned"):
                    await run_menu_observation(self.province, ["HL001"], DAY, 1, Limits(4, 10, 50, 120), "合成批准",
                                               attach=attach, **run_inputs)
            attach.assert_not_awaited()
            self.state.set_control(stop_all=False)
            with self.assertRaisesRegex(ValueError, "native_menu_requires_stop_all"):
                await run_menu_observation(self.province, ["HL001"], DAY, 1, Limits(4, 10, 50, 120), "合成批准",
                                           attach=attach, **run_inputs)
            attach.assert_not_awaited()
            self.state.set_control(stop_all=True)
            result = await run_menu_observation(self.province, ["HL001"], DAY, 1, Limits(4, 10, 50, 120), "合成批准",
                                                attach=attach, **run_inputs)
        self.assertTrue(result["ok"], result)
        saved = json.loads((self.instance / result["receipt"]).read_text())
        self.assertEqual(saved["refused_routes"], [
            {"method": "POST", "path": AUTH.lower(), "stage": "login_check", "category": "login_check", "count": 1},
        ])
        self.assertEqual(result["used"]["http_routes"], 3)
        driver.stop.assert_awaited_once()
        with closing(Ledger(path, read_only=True)) as ledger:
            self.assertEqual(ledger.db.execute("SELECT COUNT(*) FROM attempts").fetchone()[0], 0)
            self.assertEqual(ledger.db.execute("SELECT COUNT(*) FROM production_requests").fetchone()[0], 0)

    def test_date_and_options_require_a_known_editable_control_or_a_loaded_choice(self):
        date = {"type": "date", "tag": "INPUT", "value": "2026-11-21", "label": "日期", "disabled": False, "readonly": False}
        select = {"type": "select", "tag": "SELECT", "value": "", "disabled": False,
                  "options": [{"value": "x", "label": "一", "disabled": True},
                              {"value": "y", "label": "二", "disabled": False}]}
        self.assertEqual(_filter_plan([date, select], DAY), [(date, DAY, None), (select, "y", "二")])
        with self.assertRaisesRegex(MenuIssue, "native_menu_date_readonly"):
            _filter_plan([{**date, "readonly": True}], DAY)
        with self.assertRaisesRegex(MenuIssue, "native_menu_options_unproved"):
            _filter_plan([{**select, "options": []}], DAY)
