"""Run production acceptance in Edge with locally fulfilled responses."""
import asyncio
from contextlib import closing
import json
import os
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit

from pmos import production
from pmos.ledger import Ledger
from sampling_helpers import DECODER, profile
import test_recon_fixture as recon_fixture
from test_production import approve, sample, set_production


class LocalProductionGate(recon_fixture.LocalFileGate, production.ProductionGate):
    """Keep production admission and only replace the network destination."""


@unittest.skipUnless(os.environ.get("PMOS_LOCAL_UI_TEST") == "1", "local production browser fixture is opt-in")
class ProductionFixture(unittest.IsolatedAsyncioTestCase):
    cancel_finished_waiters = recon_fixture.ReconFixture.cancel_finished_waiters

    async def asyncSetUp(self):
        self.pages = []
        self.empty_reply = False
        await recon_fixture.ReconFixture.asyncSetUp(self)

    async def asyncTearDown(self):
        await recon_fixture.ReconFixture.asyncTearDown(self)

    async def fulfill_local(self, route):
        address = urlsplit(route.request.url)
        if f"{address.scheme}://{address.netloc}" == self.origin and address.path == "/sample-data":
            number = route.request.post_data_json["page"]
            self.pages.append(number)
            return await route.fulfill(status=200, content_type="application/json", body=json.dumps({
                "status": 0, "data": {"records": [] if self.empty_reply else [{"value": number}],
                                     "total": 0 if self.empty_reply else 4, "current": number, "size": 1}}))
        await recon_fixture.ReconFixture.fulfill_local(self, route)

    async def accept(self, province, budget):
        with patch.dict(os.environ, PMOS_DATA=str(self.root / "production")):
            approve(province, self.root, budget)
            with closing(Ledger(province.instance() / "ledger.sqlite3")) as ledger:
                handoff = ledger.handoff()
            attach = AsyncMock(return_value=(SimpleNamespace(stop=AsyncMock()), self.page))
            with patch.object(production, "ProductionGate", side_effect=lambda *args, **kw: LocalProductionGate(
                              *args, **kw, fulfill_local=self.fulfill_local)):
                result = await asyncio.wait_for(production.accept(province, handoff, attach=attach,
                                                stopped=asyncio.Event(), decoder=DECODER), timeout=12)
            return result

    async def test_registered_decoder_pagination_and_trial_budget_in_real_browser(self):
        province, path = profile(self.root, pages=(2,), origin=self.origin)
        result = await sample(province, path, self.root, total=4)
        self.assertTrue(result["completed_all"], result)
        set_production(province)
        await self.page.evaluate("""() => {
            document.querySelector('[data-observe-data]').__vue__ = {
                $options: {name: 'Fixture'},
                query(date, page, size) {
                    fetch('/sample-data', {method: 'POST', headers: {'Content-Type': 'application/json'},
                        body: JSON.stringify({page, size, date})}).catch(() => {});
                }
            };
        }""")
        result = await self.accept(province, 3)
        self.assertEqual(result["attempts"], 3)
        self.assertEqual(result["status"]["phase"], "handoff_request_budget_exhausted")
        self.assertIsNone(result["block"])
        self.assertEqual(self.pages, [1, 3, 4])

    async def test_rechecks_sampled_empty_only_through_the_matched_browser_request(self):
        from pmos.production_recheck import EMPTY, PURPOSE
        from test_production import TRIAL

        province, path = profile(self.root, pages=(1,), origin=self.origin)
        sampled = await sample(province, path, self.root, empty=True)
        self.assertTrue(sampled["completed_all"], sampled)
        set_production(province)
        spec = province.datasets()["fixture"]
        spec.request["match_request_body"] = {"date": "{date}"}
        spec.save()
        self.empty_reply = True
        await self.page.evaluate("""() => {
            document.querySelector('[data-observe-data]').__vue__ = {
                $options: {name: 'Fixture'},
                query(date, page, size) {
                    fetch('/sample-data', {method: 'POST', headers: {'Content-Type': 'application/json'},
                        body: JSON.stringify({page, size, date})}).catch(() => {});
                }
            };
        }""")
        result = await self.accept(province, 1)
        self.assertIsNone(result["block"], result)
        self.assertEqual(self.pages, [1])
        ledger_path = self.root / "production/jilin/ledger.sqlite3"
        with closing(Ledger(ledger_path, read_only=True)) as ledger:
            self.assertEqual(ledger.task("fixture", TRIAL)["reason"], EMPTY)
            self.assertEqual(tuple(ledger.db.execute("SELECT source_attempt_id,reason FROM production_empty_period_rechecks").fetchone()),
                             (sampled["completed"][0]["official_attempt_id"], PURPOSE))


@unittest.skipUnless(os.environ.get("PMOS_LOCAL_UI_TEST") == "1", "local 吉林 navigation fixture is opt-in")
class JilinNavigationFixture(unittest.IsolatedAsyncioTestCase):
    cancel_finished_waiters = recon_fixture.ReconFixture.cancel_finished_waiters

    async def asyncSetUp(self):
        from pathlib import Path

        self.sent = []
        self.deny_home = False
        await recon_fixture.ReconFixture.asyncSetUp(self)
        directory = Path(__file__).parent / "fixtures"
        self.files.update({"/": directory / "jilin_navigation_shell.html",
                           "/pxf-settlement-outnetpub/": directory / "jilin_navigation_shell.html",
                           "/fixture-report/": directory / "jilin_navigation_report.html"})
        await self.page.evaluate("clearInterval(window.fixtureBackgroundTimer)")
        self.province, self.plan = profile(self.root, pages=(1,), origin=self.origin)
        sampled = self.province.datasets()["fixture"]
        sampled.id = "sampled_fixture"
        sampled.request["path"] = "/sampled-fixture"
        sampled.save(self.province.datasets_dir / "sampled_fixture.json")
        selections = json.loads(self.plan.read_bytes())
        selections["tasks"][0]["dataset"] = sampled.id
        self.plan.write_text(json.dumps(selections))
        result = await sample(self.province, self.plan, self.root, total=4)
        self.assertTrue(result["completed_all"], result)
        set_production(self.province)

    async def asyncTearDown(self):
        self.assertEqual(self.unexpected_requests, [])

    async def fulfill_local(self, route):
        address = urlsplit(route.request.url)
        if f"{address.scheme}://{address.netloc}" == self.origin and address.path in {
                "/sample-data", "/outside", "/dictionary", "/home-load"}:
            data = route.request.post_data_json or {}
            number = data.get("page", 1)
            self.sent.append((address.path, data.get("stage", "aux"), number))
            status = 40302 if self.deny_home and address.path == "/home-load" else 0
            size = data.get("size", 1)
            total = 3 if address.path == "/sample-data" else 1
            count = min(size, max(0, total - (number - 1) * size))
            return await route.fulfill(status=200, content_type="application/json", body=json.dumps({
                "status": status,
                "data": {"records": [{"value": n} for n in range(count)], "total": total,
                         "current": number, "size": size}}))
        await recon_fixture.ReconFixture.fulfill_local(self, route)

    def configure(self, name, menu_path, *, vue2=False):
        from pmos.browser.jilin_navigation import COMPREHENSIVE

        script = self.province.directory / "scripts/jilin_bind_query.js"
        script.parent.mkdir(exist_ok=True)
        script.write_text("""binding => {
          const app = document.querySelector('#app');
          const marker = document.createElement('span');
          document.querySelector('#fixture-native-binding')?.remove();
          marker.id = 'fixture-native-binding';
          marker.__vue__ = {$options:{name:'Fixture'}, query: (period, page, size) => binding.component ?
            fetch('/outside', {method:'POST',headers:{'Content-Type':'application/json'},
              body: JSON.stringify({page, size, stage:'query'})}).catch(() => {}) :
            window.fixtureQuery(period, page, size)};
          app.append(marker);
        }""")
        spec = self.province.datasets()[name]
        spec.status = "enabled"
        spec.period = {"kind": "month", "start": "2026-01", "end": "today"}
        frame = COMPREHENSIVE if vue2 else "/fixture-report/#/shared"
        spec.request.update(frame=frame, args=["{month}", 1, 1 if vue2 else 2],
                            path="/outside" if vue2 else "/sample-data",
                            prepare=[{"script": "jilin_bind_query", "args": {
                                "dataset": name, "title": menu_path[-1], "component": "FixtureView" if vue2 else None,
                                "dateLabels": ["选择月份"], "periodKind": "month", "dateInputCount": 1, "pending": False}}])
        spec.request["pagination"]["page_size"] = 1 if vue2 else 2
        spec.source["menu_path"] = menu_path
        spec.save()

    async def with_accept(self, budget, names="fixture", *, trial="2026-01-19", existing=False, until_hold=False):
        with patch.dict(os.environ, PMOS_DATA=str(self.root / "production")):
            instance = self.province.instance()
            if not existing:
                approve(self.province, self.root, budget, datasets=names, trial_date=trial)
            with closing(Ledger(instance / "ledger.sqlite3")) as ledger:
                handoff = ledger.handoff()
            attach = AsyncMock(return_value=(SimpleNamespace(stop=AsyncMock()), self.page))
            stopped = asyncio.Event()

            async def stop_when_held():
                while not (instance / "state/dataset_holds.json").exists():
                    await asyncio.sleep(.05)
                stopped.set()

            observer = asyncio.create_task(stop_when_held()) if until_hold else None
            with patch.object(production, "ProductionGate", side_effect=lambda *args, **kw: LocalProductionGate(
                              *args, **kw, fulfill_local=self.fulfill_local)):
                try:
                    result = await asyncio.wait_for(production.accept(self.province, handoff, attach=attach,
                                                    stopped=stopped, decoder=DECODER), timeout=16)
                except TimeoutError:
                    states = {path.stem: path.read_text() for path in (instance / "state").glob("*.json")}
                    audit = instance / "evidence/production_requests.jsonl"
                    self.fail(f"accept timed out with {self.sent}, {states}, {audit.read_text().splitlines()[-12:]}")
                finally:
                    if observer and not observer.done():
                        observer.cancel()
                        await asyncio.gather(observer, return_exceptions=True)
            return result, instance

    async def test_portal_defaults_size_and_budget_then_restart_at_next_page(self):
        from pmos.browser.jilin_navigation import PORTAL

        self.configure("fixture", ["信息披露", "省内现货信息披露", "系统负荷预测（月）"])
        result, instance = await self.with_accept(2, trial="2026-02-03")
        self.assertIsNone(result["block"], result)
        self.assertEqual(result["attempts"], 2)
        self.assertEqual(self.sent, [("/sample-data", "default", 1), ("/sample-data", "query", 1)])
        old = self.page.frames[-1]
        await self.page.goto(self.origin + "/recon_menu.html")
        self.assertTrue(old.is_detached())
        with closing(Ledger(instance / "ledger.sqlite3")) as ledger:
            ledger.extend_handoff(2, "合成续跑")
        result, _ = await self.with_accept(2, existing=True)
        self.assertIsNone(result["block"], result)
        self.assertEqual(result["attempts"], 4)
        self.assertTrue(self.page.url.endswith(PORTAL))
        self.assertEqual(self.sent, [("/sample-data", "default", 1), ("/sample-data", "query", 1),
                                     ("/sample-data", "default", 1), ("/sample-data", "query", 2)])
        self.assertEqual(await self.page.frames[-1].evaluate("document.querySelector('input').value"), "2026-02")
        self.assertEqual(await self.page.frames[-1].evaluate(
            "document.querySelector('#app')._vnode.children[1].component.props.modelValue"), "202602")
        with closing(Ledger(instance / "ledger.sqlite3")) as ledger:
            not_sent = ledger.db.execute("SELECT COUNT(*) FROM production_requests WHERE outcome='not_sent' "
                                         "AND reason='production_navigation_default_not_sent'").fetchone()[0]
            self.assertGreaterEqual(not_sent, 3)
        events = [json.loads(line) for line in (instance / "evidence/production_requests.jsonl").read_text().splitlines()]
        navigation = [event for event in events if event["event"] == "production_navigation_response"]
        self.assertEqual([(event["stage"], event["dataset"], event["http_status"]) for event in navigation],
                         [("leaf", "fixture", 200)] * 2)
        self.assertTrue(all(len(event["sha256"]) == 64 for event in navigation))

    async def test_comprehensive_shared_route_rebuilds_frame_for_second_leaf(self):
        self.configure("fixture", ["综合查询", "供需与约束", "检修计划"])
        self.configure("outside", ["综合查询", "电网运行", "检修执行"])
        result, _ = await self.with_accept(9, names="fixture,outside")
        self.assertIsNone(result["block"], result)
        self.assertEqual(result["attempts"], 9)
        self.assertEqual(self.sent.count(("/sample-data", "default", 1)), 2)
        self.assertEqual([number for path, stage, number in self.sent if stage == "query"], [1, 2, 1, 2])
        self.assertEqual(len(self.page.frames), 2)

    async def test_cold_comprehensive_home_permission_stops_before_leaf(self):
        self.configure("fixture", ["综合查询", "政策规则", "电力市场政策"], vue2=True)
        self.deny_home = True
        result, _ = await self.with_accept(4)
        self.assertEqual(result["block"]["reason"], "observation_business_denied")
        self.assertEqual(self.sent, [("/home-load", "aux", 1)])

    async def test_comprehensive_vue2_leaf_binds_current_node_and_query(self):
        self.configure("fixture", ["综合查询", "政策规则", "电力市场政策"], vue2=True)
        result, _ = await self.with_accept(4)
        self.assertIsNone(result["block"], result)
        self.assertEqual(self.sent, [("/home-load", "aux", 1), ("/dictionary", "aux", 1),
                                     ("/dictionary", "aux", 1), ("/outside", "query", 1)])

    async def test_duplicate_exact_menu_path_is_refused_before_leaf_click(self):
        self.configure("fixture", ["信息披露", "省内现货信息披露", "系统负荷预测（月）"])
        await self.page.goto(self.origin + "/#/dashboard?duplicate=1")
        result, instance = await self.with_accept(4, until_hold=True)
        self.assertIsNone(result["block"])
        with closing(Ledger(instance / "ledger.sqlite3")) as ledger:
            self.assertEqual(ledger.last_attempt("collect")["reason"], "jilin_menu_path_ambiguous")
        self.assertFalse(self.sent)

    async def test_ambiguous_visible_frames_refuse_the_formal_query(self):
        self.configure("fixture", ["信息披露", "省内现货信息披露", "系统负荷预测（月）"])
        await self.page.goto(self.origin + "/#/dashboard?frames=1")
        result, instance = await self.with_accept(8, until_hold=True)
        self.assertIsNone(result["block"])
        with closing(Ledger(instance / "ledger.sqlite3")) as ledger:
            self.assertEqual(ledger.last_attempt("collect")["reason"], "jilin_report_frame_ambiguous")
        self.assertFalse(any(stage == "query" for _, stage, _ in self.sent))

    async def test_budget_exhausted_during_cold_entry_leaves_target_unsent(self):
        self.configure("fixture", ["综合查询", "政策规则", "电力市场政策"], vue2=True)
        result, instance = await self.with_accept(1)
        self.assertIsNone(result["block"])
        self.assertEqual(result["status"]["phase"], "handoff_request_budget_exhausted")
        self.assertEqual(self.sent, [("/home-load", "aux", 1)])
        with closing(Ledger(instance / "ledger.sqlite3")) as ledger:
            self.assertEqual(ledger.last_attempt("collect")["outcome"], "not_sent")
