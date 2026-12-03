"""Run production acceptance in Edge with locally fulfilled responses."""
import asyncio
from contextlib import closing
import json
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit

from pmos import production
from pmos.adapters import jilin as jilin_decoder
from pmos.ledger import Ledger
from sampling_helpers import DECODER, profile
import test_recon_fixture as recon_fixture
from test_production import approve, sample, set_production

INFO = "/px-settlement-infpubquery"
FOOT_CONTACT = INFO + "/pSysparamConfig/getFootContact"
QUERY_PARENT = INFO + "/ipHomeMenu/queryParent"
SWITCH_SECTION = INFO + "/ipHomeMenu/changeInformationTypeIdNew"
ENTRY_COMPANIONS = (
    INFO + "/ipProvinceUrl/queryProvinceUrlList",
    INFO + "/pSysparamConfig/getFootProg",
    INFO + "/ipNoticeApply/getRollNoticeApplyData",
    INFO + "/ipDisclosureApply/getHot",
    INFO + "/ipDisclosureApply/getLatest",
)
PERSONAL_FOLDERS = INFO + "/ipMemberFolder/queryMemberFolders"
OPTIONAL_PATHS = (
    PERSONAL_FOLDERS,
    INFO + "/ipMemberFolder/queryMemberFoldersAndMenus",
    INFO + "/pSysparamConfig/getZxMenuConfig",
)
GET_DATA = INFO + "/ipDisclosureApply/getData"
PUBLISH_TYPE = INFO + "/ipParameterConfiguration/getByConditionByPublishType"
GRID_CONFIG = "/px-spottrade-sn-out/tradeConfig/getConfig"
UNPROVEN = INFO + "/intelligentRecommend/getRecommendDatas"
LOCAL_STATIC = "/fixture-comprehensive.js"
UNPROVEN_REASON = "jilin_comprehensive_navigation_unproven"
PRICE_LEAF = ["综合查询", "供需与约束", "参数信息", "价格限值"]
POLICY_LEAF = ["综合查询", "政策规则", "电力市场政策"]
GRID_LEAF = ["综合查询", "电网运行", "运行信息"]


COMPREHENSIVE_SHELL = r"""<!doctype html>
<html lang="zh-CN"><meta charset="utf-8"><title>吉林合成综合查询</title>
<body><div id="app"><header></header><div class="el-tree"></div></div></body>
<script src="/fixture-comprehensive.js"></script>
<script>
const urls = __ROUTES__;
const opts = window.fixtureComprehensive || {};
const app = document.querySelector('#app');
const tree = app.querySelector('.el-tree');
const header = app.querySelector('header');
const labels = {
  '供需与约束': [['参数信息', '价格限值'], ['检修计划']],
  '政策规则': [['电力市场政策']],
  '电网运行': [['运行信息'], ['检修执行']]
};
const post = (path, body) => fetch(path, {method: 'POST', headers: {'Content-Type': 'application/json'},
  body: JSON.stringify(body)}).then(r => r.json()).catch(() => null);
const optional = (stage, category) => {
  for (const path of urls.optional) void post(path, {stage, category});
};
let counter = 0, byRow = new Map(), viewNode = null, currentFrame = null, currentCategory = null;
const aside = {$options: {name: 'chAside'}};
const view = {$options: {name: 'FixtureView'}, infoCode: 'public-fixture', queryParam: {data: {}, pageInfo: {}},
  queryData() {
    const route = opts.gridFormal && currentCategory === '电网运行' ? urls.grid : urls.data;
    const {pageNum: page, pageSize: size} = this.queryParam.pageInfo;
    return post(route, {page, size, stage:'query', leaf: viewNode.label, category: currentCategory});
  }};
const treeVm = tree.__vue__ = {data: [], props: {label:'label', children:'nextNode'},
  getNode: row => byRow.get(row), getCurrentNode: () => viewNode, $nextTick: cb => queueMicrotask(cb)};
const catalog = {$options: {name: 'chHeader'}, catalogues: [], async queryParent() {
  if (opts.prepareOptional) optional('prepare');
  const [parent] = await Promise.all([post(urls.parent, {stage:'prepare'}),
    ...urls.companions.map(path => post(path, {stage:'prepare'}))]);
  if (parent?.status === 0 && window.fixtureStaticLoaded && !opts.missingHeader) mountHeader();
}};
app.__vue__ = {$options: {name:'Shell'}, $children: [catalog, aside, view]};

function querySnapshot(page) {
  const size = opts.leafMultiPage ? 2 : 1;
  view.queryParam.pageInfo = {pageNum: page, pageSize: size};
  const opaqueMarker = `${opts.leafMultiPage ? 'fixture-multi' : 'fixture'}-${page}`;
  void post(urls.data, {publicKey: 'fixture', authKey: {sm4: opaqueMarker, sm2: 'fixture'}}).then(reply => {
    if (!reply?.data?.list) return;
    view.resultValue = reply.data.list;
    view.total = reply.data.total;
    const table = document.createElement('table');
    const heading = table.createTHead().insertRow();
    for (const title of ['标题', '更新时间']) {
      const cell = document.createElement('th');
      cell.textContent = title;
      heading.append(cell);
    }
    const body = table.createTBody();
    for (const record of view.resultValue) {
      const row = body.insertRow();
      row.insertCell().textContent = opts.leafRenderMismatch ? '合成错误标题' : record.title;
      row.insertCell().textContent = new Date(record.operateDate).toLocaleDateString('sv-SE', {timeZone: 'Asia/Shanghai'});
    }
    const pager = document.createElement('div');
    pager.className = 'el-pagination';
    pager.innerHTML = `<span class="el-pagination__total">共 ${view.total} 条</span><ul class="el-pager"></ul>`;
    for (let number = 1; number <= Math.ceil(view.total / size); number++) {
      const button = document.createElement('li');
      button.className = number === page ? 'number active' : 'number';
      button.textContent = number;
      if (number !== page) button.onclick = () => querySnapshot(number);
      pager.querySelector('ul').append(button);
    }
    view.$el.replaceChildren(table, pager);
  });
}

function render(category) {
  currentCategory = category;
  viewNode = null;
  byRow = new Map();
  tree.replaceChildren();
  view.$el?.remove();
  const branch = (label, nextNode) => ({label, nextNode, guid: String(++counter), infoCode:'public-fixture'});
  function element(data, parent) {
    const node = {data, parent, level: (parent?.level || 0) + 1, expanded: false,
      expand() { this.expanded = true; }};
    byRow.set(data, node);
    const row = document.createElement('div');
    row.className = 'el-tree-node';
    row.__vue__ = {node};
    const title = document.createElement('div');
    title.className = 'el-tree-node__content';
    title.textContent = data.label;
    row.append(title);
    for (const child of data.nextNode || []) row.append(element(child, node));
    if (!data.nextNode) title.onclick = () => {
      viewNode = data;
      currentFrame?.remove();
      if (opts.frameReports) {
        currentFrame = document.createElement('iframe');
        currentFrame.src = '/fixture-report/#/shared?leaf=' + encodeURIComponent(data.guid);
        app.append(currentFrame);
        return;
      }
      view.viewId = data.guid;
      view.queryParam.data.menuId = data.guid;
      aside.viewName = 'FixtureView';
      aside.viewCode = view.infoCode;
      view.$el = document.createElement('section');
      if (!opts.missingView) {
        view.$el.innerHTML = '<table><tbody><tr><td>公开目录行</td></tr></tbody></table><div class="el-pagination">1</div>';
      } else view.$el.innerHTML = '<div class="el-loading-mask">加载中</div>';
      app.append(view.$el);
      if (opts.leafSnapshot) {
        querySnapshot(1);
        if (opts.leafDuplicate) void post(urls.data, {publicKey: 'fixture-duplicate'});
      }
    };
    return row;
  }
  const build = path => branch(path[0], path.length > 1 ? [build(path.slice(1))] : undefined);
  treeVm.data = [branch(category, labels[category].map(build))];
  tree.append(element(treeVm.data[0]));
}

function mountHeader() {
  if (catalog.catalogues.length) return;
  catalog.catalogues = Object.keys(labels);
  for (const category of catalog.catalogues) {
    const button = document.createElement('button');
    button.setAttribute('role', 'menuitem');
    button.textContent = category;
    button.onclick = async () => {
      if (opts.wrongMethod) {
        void fetch(urls.optional[0]).catch(() => {});
        return;
      }
      if (opts.warmOptional) optional('section', category);
      const pending = post(urls.section, {stage:'section', category});
      if (opts.policyAux && category === '政策规则') void post(urls.publishType, {stage:'section', category});
      const unknown = () => {
        if (opts.gridAux && category === '电网运行') void post(urls.grid, {stage:'section', category});
        if (opts.extra) void post(opts.extra, {stage:'section', category});
        if (opts.sibling) {
          currentFrame?.remove();
          currentFrame = document.createElement('iframe');
          currentFrame.src = '/fixture-comprehensive-sibling.html';
          app.append(currentFrame);
        }
      };
      if (opts.whilePending && category === '电网运行') window.fixtureTryUnproven = unknown;
      const section = await pending;
      if (section?.status !== 0) return;
      if (!opts.whilePending) unknown();
      if (opts.autoData) void post(urls.data, {stage:'default', category});
      if (!opts.missingTree) render(category);
    };
    header.append(button);
  }
}
if (opts.warm) mountHeader();
else {
  void post(urls.foot, {stage:'entry'});
  if (opts.entryOptional) optional('entry');
}
</script></html>""".replace("__ROUTES__", json.dumps({
    "foot": FOOT_CONTACT, "parent": QUERY_PARENT, "section": SWITCH_SECTION, "companions": ENTRY_COMPANIONS,
    "optional": OPTIONAL_PATHS, "data": GET_DATA, "grid": GRID_CONFIG, "publishType": PUBLISH_TYPE,
}))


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
        self.sent = []
        self.received = []
        self.response_overrides = {}
        self.delayed_section_code = None
        self.section_delayed = asyncio.Event()
        self.release_section = asyncio.Event()
        await recon_fixture.ReconFixture.asyncSetUp(self)
        directory = Path(__file__).parent / "fixtures"
        shell = self.root / "comprehensive.html"
        shell.write_text(COMPREHENSIVE_SHELL, encoding="utf-8")
        sibling = self.root / "comprehensive-sibling.html"
        sibling.write_text(f"<!doctype html><script>fetch({json.dumps(FOOT_CONTACT)}, {{method:'POST'}})"
                           ".catch(() => {});</script>", encoding="utf-8")
        self.files.update({"/": directory / "jilin_navigation_shell.html",
                           "/pxf-settlement-outnetpub/": shell,
                           "/fixture-report/": directory / "jilin_navigation_report.html",
                           "/fixture-comprehensive-sibling.html": sibling})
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
        self.assertEqual(self.unexpected_requests, [], "fixture traffic must stay in the offline browser")

    async def fulfill_local(self, route):
        address = urlsplit(route.request.url)
        if f"{address.scheme}://{address.netloc}" == self.origin and address.path in {
                "/sample-data", *ENTRY_COMPANIONS, FOOT_CONTACT, QUERY_PARENT, SWITCH_SECTION,
                GET_DATA, GRID_CONFIG, PUBLISH_TYPE, UNPROVEN, *OPTIONAL_PATHS}:
            data = route.request.post_data_json or {}
            opaque_marker = (data.get("authKey") or {}).get("sm4")
            number = int(opaque_marker.rsplit("-", 1)[-1]) if opaque_marker else data.get("page", 1)
            self.sent.append((address.path, data.get("stage", "aux"), number))
            self.received.append((route.request.method, address.path, data, route.request.frame == self.page.main_frame))
            default = 40302 if address.path in OPTIONAL_PATHS else 40301 if address.path == GRID_CONFIG else 0
            http, status = self.response_overrides.get(address.path, (200, default))
            if (address.path == SWITCH_SECTION and data.get("category") == "电网运行"
                    and self.delayed_section_code is not None):
                self.section_delayed.set()
                await asyncio.wait_for(self.release_section.wait(), timeout=4)
                status = self.delayed_section_code
            multi = bool(opaque_marker and opaque_marker.startswith("fixture-multi-"))
            size = 2 if multi else data.get("size", 1)
            total = 3 if multi or address.path == "/sample-data" else 1
            count = min(size, max(0, total - (number - 1) * size))
            if opaque_marker:
                value = {"list": [{"guid": f"synthetic-publication-{n}",
                                    "title": "合成快照标题" + (f" {n}" if multi else ""),
                                    "operateDate": 1768814400000, "attachment": []}
                                   for n in range((number - 1) * size, (number - 1) * size + count)],
                         "total": total, "pageNum": number, "pageSize": size, "pages": 0}
            else:
                value = {"records": [{"value": n, "leaf": data.get("leaf"), "source": data.get("stage")}
                                      for n in range(count)], "total": total, "current": number, "size": size}
            return await route.fulfill(status=http, content_type="application/json",
                                       body=json.dumps({"status": status, "data": value}))
        if f"{address.scheme}://{address.netloc}" == self.origin and address.path == LOCAL_STATIC:
            self.fulfilled.append(LOCAL_STATIC)
            return await route.fulfill(status=200, content_type="application/javascript", body="window.fixtureStaticLoaded=true;")
        await recon_fixture.ReconFixture.fulfill_local(self, route)

    def configure(self, name, menu_path, *, vue2=False, path=GET_DATA):
        from pmos.browser.jilin_navigation import COMPREHENSIVE

        script = self.province.directory / "scripts/jilin_bind_query.js"
        script.parent.mkdir(exist_ok=True)
        # Real Vue 2 binder, with only the test's synthetic origin substituted.
        # The legacy Vue 3 iframe fixture still has its previous small binding.
        native_script = (Path(__file__).parents[1] / "provinces/jilin/scripts/jilin_bind_query.js").read_text(encoding="utf-8")
        native_script = native_script.replace("https://pmos.jl.sgcc.com.cn", self.origin)
        script.write_text("""binding => binding.component ? (""" + native_script + """
          )(binding) : (() => {
          const app = document.querySelector('#app');
          const marker = document.createElement('span');
          document.querySelector('#fixture-native-binding')?.remove();
          marker.id = 'fixture-native-binding';
          marker.__vue__ = {$options:{name:'Fixture'}, query: window.fixtureQuery};
          app.append(marker);
        })()""", encoding="utf-8")
        spec = self.province.datasets()[name]
        spec.status = "enabled"
        spec.period = {"kind": "month", "start": "2026-01", "end": "today"}
        frame = COMPREHENSIVE if vue2 else "/fixture-report/#/shared"
        spec.request.update(frame=frame, args=["{month}", 1, 1 if vue2 else 2],
                            path=path if vue2 else "/sample-data",
                            prepare=[{"script": "jilin_bind_query", "args": {
                                "dataset": name, "title": menu_path[-1], "component": "FixtureView" if vue2 else None,
                                "dateLabels": ["选择月份"], "periodKind": "month", "dateInputCount": 1, "pending": False,
                                "maxPageSize": 2}}])
        if vue2:
            spec.request.update(component="*", match={"__pmosJilinDataset": name}, call="__pmosJilinQuery",
                                match_request_body={"leaf": menu_path[-1], "stage": "query"})
        else:
            spec.request.update(component="Fixture", call="query")
            spec.request.pop("match", None)
            spec.request.pop("match_request_body", None)
        spec.request["pagination"]["page_size"] = 1 if vue2 else 2
        spec.source["menu_path"] = menu_path
        spec.save()

    async def with_accept(self, budget, names="fixture", *, trial="2026-01-19", existing=False, until_hold=False,
                          decoder=DECODER):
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
                                                    stopped=stopped, decoder=decoder), timeout=18)
                except TimeoutError:
                    states = {path.stem: path.read_text() for path in (instance / "state").glob("*.json")}
                    audit = instance / "evidence/production_requests.jsonl"
                    self.fail(f"accept timed out with {self.sent}, {states}, {audit.read_text().splitlines()[-12:] if audit.exists() else []}")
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
            ledger.extend_handoff(1, "合成续跑")
        result, _ = await self.with_accept(1, existing=True)
        self.assertIsNone(result["block"], result)
        self.assertEqual(result["attempts"], 3)
        self.assertTrue(self.page.url.endswith(PORTAL))
        self.assertEqual(self.sent, [("/sample-data", "default", 1), ("/sample-data", "query", 1),
                                     ("/sample-data", "query", 2)])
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
                         [("leaf", "fixture", 200)])
        self.assertTrue(all(len(event["sha256"]) == 64 for event in navigation))
        aborted = [event for event in events if event["event"] == "business_aborted"
                   and event["path"] == "/sample-data" and event.get("navigation_stage") == "leaf"]
        self.assertEqual([event["reason"] for event in aborted], ["production_navigation_default_not_sent"])

    async def test_comprehensive_shared_route_rebuilds_frame_for_second_leaf(self):
        await self.prepare_comprehensive(warm=True, frameReports=True)
        self.configure("fixture", ["综合查询", "供需与约束", "检修计划"])
        self.configure("outside", ["综合查询", "电网运行", "检修执行"])
        result, instance = await self.with_accept(6, names="fixture,outside")
        self.assertIsNone(result["block"], result)
        self.assertEqual(result["attempts"], 6)
        self.assertNotIn(("/sample-data", "default", 1), self.sent)
        defaults = [event for event in self.events(instance) if event.get("path") == "/sample-data"
                    and event["event"] == "business_aborted" and event.get("navigation_stage") == "leaf"]
        self.assertEqual([event["reason"] for event in defaults], ["production_navigation_default_not_sent"] * 2)
        self.assertEqual([number for path, stage, number in self.sent if stage == "query"], [1, 2, 1, 2])
        self.assertEqual(len(self.page.frames), 2)

    async def prepare_comprehensive(self, *, warm=False, menu=PRICE_LEAF, **options):
        from pmos.browser.jilin_navigation import COMPREHENSIVE

        self.configure("fixture", menu, vue2=True, path=GRID_CONFIG if options.get("gridFormal") else GET_DATA)
        await self.page.add_init_script(f"window.fixtureComprehensive = {json.dumps({**options, 'warm': warm})};")
        if warm:
            await self.page.goto(self.origin + COMPREHENSIVE)

    def events(self, instance):
        return [json.loads(line) for line in (instance / "evidence/production_requests.jsonl").read_text().splitlines()]

    def path_rows(self, instance, *paths):
        with closing(Ledger(instance / "ledger.sqlite3", read_only=True)) as ledger:
            rows = ledger.db.execute("SELECT path,method,charged,outcome,http_status,reason FROM production_requests "
                                     "WHERE path IN (" + ",".join("?" for _ in paths) + ") ORDER BY path,sequence", paths)
            return [tuple(row) for row in rows]

    def assert_optional_not_sent(self, instance, stage):
        self.assertFalse(any(path in OPTIONAL_PATHS for path, _, _ in self.sent))
        reason = "jilin_optional_member_menu_not_sent"
        self.assertEqual(self.path_rows(instance, *OPTIONAL_PATHS),
                         [(path, "POST", 0, "not_sent", None, reason) for path in sorted(OPTIONAL_PATHS)])
        self.assertCountEqual([(event["path"], event["method"], event["event"], event["outcome"], event["reason"],
                                event["navigation_stage"], event["dataset"]) for event in self.events(instance)
                               if event.get("path") in OPTIONAL_PATHS and event["event"].startswith("business_")],
                              [(path, "POST", "business_aborted", "not_sent", reason, stage, "fixture")
                               for path in OPTIONAL_PATHS])

    def assert_held_dataset(self, instance, failure, *, permanent=False):
        holds = json.loads((instance / "state/dataset_holds.json").read_text())
        self.assertEqual(list(holds), ["fixture"])
        self.assertEqual((holds["fixture"]["status"], holds["fixture"]["reason"]), ("paused", "unsent:" + failure))
        if permanent:
            self.assertIsNone(holds["fixture"].get("until"), holds)
        with closing(Ledger(instance / "ledger.sqlite3", read_only=True)) as ledger:
            attempt = ledger.db.execute("SELECT * FROM attempts WHERE dataset='fixture' ORDER BY id DESC LIMIT 1").fetchone()
            self.assertEqual((attempt["outcome"], attempt["reason"]), ("not_sent", failure))
            self.assertEqual(ledger.task("fixture", "2026-01")["status"], "pending")
            self.assertFalse(ledger.consumed("fixture", "2026-01", "p0001"))

    def assert_navigation_actions(self, instance, actions, *, load=()):
        names = ("jilin_comprehensive_directory_prepare", "jilin_comprehensive_section_click",
                 "jilin_comprehensive_section_tree_ready")
        observations = [event for event in self.events(instance) if event["event"] in names]
        self.assertEqual([names.index(event["event"]) for event in observations], actions, observations)
        self.assertTrue(all(event.get("navigation_stage") == "section" for event in observations), observations)
        self.assertEqual([event["load_required"] for event in observations if event["event"] == names[0]], list(load))

    def assert_original(self, instance, dataset, leaf):
        directory = instance / "original"
        manifest = [json.loads(line) for line in (directory / "manifest.jsonl").read_text().splitlines()]
        matches = [entry for entry in manifest if entry["dataset"] == dataset]
        self.assertEqual(len(matches), 1)
        raw = json.loads((directory / matches[0]["path"]).read_bytes())
        self.assertEqual(raw["data"]["records"], [{"value": 0, "leaf": leaf, "source": "query"}])

    async def test_cold_comprehensive_skips_personal_folders_and_loads_public_catalog(self):
        await self.prepare_comprehensive(entryOptional=True)
        result, instance = await self.with_accept(9)
        self.assertIsNone(result["block"], result)
        self.assertEqual(result["attempts"], 9)
        self.assertEqual(self.sent[0], (FOOT_CONTACT, "entry", 1))
        self.assertCountEqual(self.sent[1:-2], [(path, "prepare", 1) for path in (QUERY_PARENT, *ENTRY_COMPANIONS)])
        self.assertEqual(self.sent[-2:], [(SWITCH_SECTION, "section", 1), (GET_DATA, "query", 1)])
        self.assertTrue(all(main for _, _, _, main in self.received))
        self.assertEqual(self.fulfilled.count(LOCAL_STATIC), 1)
        self.assert_navigation_actions(instance, [0, 1, 2], load=[True])
        self.assert_optional_not_sent(instance, "entry")
        self.assert_original(instance, "fixture", PRICE_LEAF[-1])

    async def test_warm_comprehensive_skips_personal_folders_on_public_category_click(self):
        await self.prepare_comprehensive(warm=True, warmOptional=True)
        result, instance = await self.with_accept(2)
        self.assertIsNone(result["block"], result)
        self.assertEqual(self.sent, [(SWITCH_SECTION, "section", 1), (GET_DATA, "query", 1)])
        self.assert_navigation_actions(instance, [0, 1, 2], load=[False])
        self.assert_optional_not_sent(instance, "section")

    async def test_comprehensive_missing_public_tree_holds_only_current_dataset(self):
        await self.prepare_comprehensive(warm=True, missingTree=True, warmOptional=True)
        result, instance = await self.with_accept(4, until_hold=True)
        self.assertIsNone(result["block"], result)
        self.assertEqual(self.sent, [(SWITCH_SECTION, "section", 1)])
        self.assert_navigation_actions(instance, [0, 1], load=[False])
        self.assert_optional_not_sent(instance, "section")
        self.assert_held_dataset(instance, "jilin_category_tree_not_loaded")

    async def test_comprehensive_missing_header_never_claims_to_click_or_load_tree(self):
        await self.prepare_comprehensive(missingHeader=True)
        result, instance = await self.with_accept(10, until_hold=True)
        self.assertIsNone(result["block"], result)
        self.assertCountEqual(self.sent, [(FOOT_CONTACT, "entry", 1),
                              *((path, "prepare", 1) for path in (QUERY_PARENT, *ENTRY_COMPANIONS))])
        self.assert_navigation_actions(instance, [0], load=[True])
        self.assert_held_dataset(instance, "jilin_category_missing")

    async def test_cold_comprehensive_home_permission_stops_before_leaf(self):
        await self.prepare_comprehensive(entryOptional=True)
        self.response_overrides[FOOT_CONTACT] = (200, 40302)
        result, instance = await self.with_accept(4)
        self.assertEqual(result["block"]["reason"], "observation_business_denied")
        self.assertEqual(result["block"]["category"], "permission")
        self.assertEqual(self.sent, [(FOOT_CONTACT, "entry", 1)])
        self.assertEqual(self.path_rows(instance, FOOT_CONTACT),
                         [(FOOT_CONTACT, "POST", 1, "stopped", 200, "observation_business_denied")])
        self.assert_navigation_actions(instance, [])

    async def test_comprehensive_unknown_business_get_is_not_a_static_or_optional_request(self):
        await self.prepare_comprehensive(warm=True, wrongMethod=True)
        result, instance = await self.with_accept(4, until_hold=True)
        self.assertIsNone(result["block"], result)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.path_rows(instance, PERSONAL_FOLDERS),
                         [(PERSONAL_FOLDERS, "GET", 0, "not_sent", None, UNPROVEN_REASON)])
        self.assert_held_dataset(instance, UNPROVEN_REASON, permanent=True)

    async def test_comprehensive_vue2_formal_getdata_binds_only_selected_leaf_and_body(self):
        await self.prepare_comprehensive(warm=True, autoData=True)
        result, instance = await self.with_accept(2)
        self.assertIsNone(result["block"], result)
        self.assertEqual(self.sent, [(SWITCH_SECTION, "section", 1), (GET_DATA, "query", 1)])
        actual_target = [(method, body, main) for method, path, body, main in self.received if path == GET_DATA]
        self.assertEqual(actual_target, [("POST", {"page": 1, "size": 1, "stage": "query", "leaf": PRICE_LEAF[-1],
                                                    "category": PRICE_LEAF[1]}, True)])
        self.assertEqual(self.path_rows(instance, GET_DATA), [
            (GET_DATA, "POST", 0, "not_sent", None, "production_navigation_default_not_sent"),
            (GET_DATA, "POST", 1, "finished", 200, None)])
        audit = self.events(instance)
        starts = [event for event in audit if event.get("path") == GET_DATA and event["event"] == "business_request"]
        self.assertEqual(len(starts), 1)
        target = starts[0]
        events = [event for event in audit if (
            event.get("path") == GET_DATA and event["event"] in {"business_aborted", "business_request"}) or (
            event["event"] == "business_response" and (event["run"], event["sequence"]) == (target["run"], target["sequence"]))]
        self.assertEqual([(event["event"], event.get("navigation_stage")) for event in events],
                         [("business_aborted", "section"), ("business_request", None), ("business_response", None)])
        self.assertEqual(len({event["official_attempt_id"] for event in events}), 1)
        self.assert_original(instance, "fixture", PRICE_LEAF[-1])

    def configure_snapshot(self):
        spec = self.province.datasets()["fixture"]
        spec.period = {"kind": "snapshot"}
        spec.request["args"][0] = "{date}"
        spec.request.pop("match_request_body")
        spec.request["prepare"][0]["args"].update(periodKind="snapshot", dateLabels=[])
        spec.request["pagination"]["records"] = "data.list"
        spec.source["decoder_contract"] = {"kind": "json", "shape": "publication_page",
                                           "required_row_fields": ["guid", "title", "operateDate", "attachment"],
                                           "allow_zero_reported_pages": True}
        spec.save()

    async def test_comprehensive_snapshot_archives_the_leaf_post_without_invoking_query(self):
        await self.prepare_comprehensive(warm=True, leafSnapshot=True, leafDuplicate=True)
        self.configure_snapshot()
        result, instance = await self.with_accept(2, trial="2026-01-19", decoder=jilin_decoder)
        self.assertIsNone(result["block"], result)
        self.assertEqual(self.sent, [(SWITCH_SECTION, "section", 1), (GET_DATA, "aux", 1)])
        self.assertEqual(self.path_rows(instance, GET_DATA), [
            (GET_DATA, "POST", 1, "finished", 200, None),
            (GET_DATA, "POST", 0, "not_sent", None, production.JILIN_LEAF_DUPLICATE)])
        _, _, opaque_envelope, main_frame = next(row for row in self.received if row[1] == GET_DATA)
        self.assertEqual(set(opaque_envelope), {"publicKey", "authKey"})
        self.assertTrue(main_frame)
        admitted, = [entry for entry in self.events(instance)
                     if entry["event"] == "jilin_comprehensive_leaf_target_admitted"]
        self.assertEqual((admitted["page_number"], admitted["navigation_stage"], admitted["render_baseline_armed"]),
                         (1, "leaf", True))
        rendered, = [entry for entry in self.events(instance) if entry["event"] == "jilin_comprehensive_leaf_render_check"]
        self.assertEqual((rendered["ok"], rendered["page_size"], rendered["reported_total"], rendered["records"]),
                         (True, 1, 1, 1))
        manifest = (instance / "original/manifest.jsonl").read_text().splitlines()
        self.assertEqual(len(manifest), 1)
        self.assertEqual(json.loads(manifest[0])["records"], 1)

    async def test_comprehensive_snapshot_keeps_original_on_real_table_mismatch(self):
        await self.prepare_comprehensive(warm=True, leafSnapshot=True, leafRenderMismatch=True)
        self.configure_snapshot()
        result, instance = await self.with_accept(4, trial="2026-01-19", until_hold=True, decoder=jilin_decoder)
        self.assertIsNone(result["block"], result)
        self.assertEqual(self.sent, [(SWITCH_SECTION, "section", 1), (GET_DATA, "aux", 1)])
        rendered, = [entry for entry in self.events(instance) if entry["event"] == "jilin_comprehensive_leaf_render_check"]
        self.assertEqual((rendered["ok"], rendered["reason"]), (False, "rendered_first_row_mismatch"))
        self.assertFalse((instance / "original/manifest.jsonl").exists())
        isolated = json.loads((instance / "quarantine/manifest.jsonl").read_text())
        raw = json.loads((instance / "quarantine" / isolated["path"]).read_bytes())
        self.assertEqual(raw["data"]["list"][0]["title"], "合成快照标题")
        holds = json.loads((instance / "state/dataset_holds.json").read_text())
        self.assertEqual(holds["fixture"]["status"], "quarantined")

    async def test_comprehensive_policy_section_allows_reviewed_publish_type_post(self):
        await self.prepare_comprehensive(warm=True, menu=POLICY_LEAF, policyAux=True, leafSnapshot=True)
        self.configure_snapshot()
        result, instance = await self.with_accept(3, trial="2026-01-19", decoder=jilin_decoder)
        self.assertIsNone(result["block"], result)
        self.assertEqual(result["attempts"], 3)
        self.assertEqual(self.path_rows(instance, PUBLISH_TYPE), [(PUBLISH_TYPE, "POST", 1, "finished", 200, None)])
        event, = [entry for entry in self.events(instance) if entry["event"] == "business_request"
                  and entry["path"] == PUBLISH_TYPE]
        self.assertEqual(event["navigation_stage"], "section")
        self.assertEqual(self.sent[-1], (GET_DATA, "aux", 1))

    async def test_comprehensive_snapshot_turns_native_pager_at_observed_size_after_restart(self):
        await self.prepare_comprehensive(warm=True, leafSnapshot=True, leafMultiPage=True)
        self.configure_snapshot()
        result, instance = await self.with_accept(2, trial="2026-01-19", decoder=jilin_decoder)
        self.assertIsNone(result["block"], result)
        cursor = json.loads((instance / "state/page_cursor.json").read_text())
        self.assertEqual((cursor["page"], cursor["page_size"], cursor["records"]), (2, 2, 2))
        with closing(Ledger(instance / "ledger.sqlite3")) as ledger:
            ledger.extend_handoff(1, "合成续跑")
        result, _ = await self.with_accept(1, existing=True, decoder=jilin_decoder)
        self.assertIsNone(result["block"], result)
        self.assertEqual(self.sent, [(SWITCH_SECTION, "section", 1), (GET_DATA, "aux", 1), (GET_DATA, "aux", 2)])
        pager, = [entry for entry in self.events(instance) if entry["event"] == "jilin_comprehensive_page_click"]
        self.assertEqual((pager["page_number"], pager["clicked"]), (2, True))
        manifest = [json.loads(line) for line in (instance / "original/manifest.jsonl").read_text().splitlines()]
        self.assertEqual([(row["page"], row["records"]) for row in manifest], [(1, 2), (2, 1)])

    async def test_comprehensive_default_getdata_does_not_make_missing_component_ready(self):
        await self.prepare_comprehensive(warm=True, autoData=True, missingView=True)
        result, instance = await self.with_accept(4, until_hold=True)
        self.assertIsNone(result["block"], result)
        self.assertEqual(self.sent, [(SWITCH_SECTION, "section", 1)])
        self.assertEqual(self.path_rows(instance, GET_DATA),
                         [(GET_DATA, "POST", 0, "not_sent", None, "production_navigation_default_not_sent")])
        self.assert_navigation_actions(instance, [0, 1, 2], load=[False])
        self.assert_held_dataset(instance, "jilin_report_view_not_ready")

    async def test_comprehensive_cross_category_rebinds_same_url_to_the_second_leaf(self):
        await self.prepare_comprehensive(warm=True, autoData=True)
        self.configure("outside", POLICY_LEAF, vue2=True)
        original_route = self.page.url
        result, instance = await self.with_accept(4, names="fixture,outside")
        self.assertIsNone(result["block"], result)
        self.assertEqual(self.page.url, original_route)
        self.assertEqual([body["leaf"] for _, path, body, _ in self.received if path == GET_DATA],
                         [PRICE_LEAF[-1], POLICY_LEAF[-1]])
        self.assert_navigation_actions(instance, [0, 1, 2, 0, 1, 2], load=[False, False])
        self.assert_original(instance, "fixture", PRICE_LEAF[-1])
        self.assert_original(instance, "outside", POLICY_LEAF[-1])

    async def test_grid_unproven_config_is_unsent_and_the_next_indicator_still_collects(self):
        await self.prepare_comprehensive(warm=True, menu=GRID_LEAF, gridAux=True)
        self.configure("outside", POLICY_LEAF, vue2=True)
        result, instance = await self.with_accept(3, names="fixture,outside")
        self.assertIsNone(result["block"], result)
        self.assertFalse(any(path == GRID_CONFIG for path, _, _ in self.sent))
        self.assertEqual(self.path_rows(instance, GRID_CONFIG),
                         [(GRID_CONFIG, "POST", 0, "not_sent", None, UNPROVEN_REASON)])
        refused = [event for event in self.events(instance) if event["event"] == "jilin_comprehensive_navigation_refused"]
        self.assertEqual([(r["path"], r["method"], r["frame_role"], r["navigation_stage"], r["dataset"]) for r in refused],
                         [(GRID_CONFIG, "POST", "main", "section", "fixture")])
        self.assert_held_dataset(instance, UNPROVEN_REASON, permanent=True)
        self.assert_original(instance, "outside", POLICY_LEAF[-1])

    async def test_a_proven_post_from_a_sibling_frame_is_not_authorized_as_main_navigation(self):
        await self.prepare_comprehensive(warm=True, sibling=True, missingTree=True)
        result, instance = await self.with_accept(4, until_hold=True)
        self.assertIsNone(result["block"], result)
        self.assertIn("/fixture-comprehensive-sibling.html", self.fulfilled)
        self.assertEqual(self.sent, [(SWITCH_SECTION, "section", 1)])
        self.assertEqual(self.path_rows(instance, FOOT_CONTACT),
                         [(FOOT_CONTACT, "POST", 0, "not_sent", None, UNPROVEN_REASON)])
        self.assert_held_dataset(instance, UNPROVEN_REASON, permanent=True)

    async def test_grid_config_formal_40301_keeps_the_actual_stopped_request_and_does_not_archive(self):
        await self.prepare_comprehensive(warm=True, menu=GRID_LEAF, gridFormal=True)
        result, instance = await self.with_accept(4)
        self.assertIsNone(result["block"], result)
        self.assertEqual(self.sent, [(SWITCH_SECTION, "section", 1), (GRID_CONFIG, "query", 1)])
        self.assertEqual(self.path_rows(instance, GRID_CONFIG),
                         [(GRID_CONFIG, "POST", 1, "stopped", 200, "observation_unexpected_business_status")])
        self.assertEqual(result["status"]["phase"], "observation_unexpected_business_status")
        self.assertFalse((instance / "original/manifest.jsonl").exists())

    async def accept_with_unproven_during_delayed_section(self, business_code):
        await self.prepare_comprehensive(warm=True, menu=GRID_LEAF, gridAux=True, whilePending=True)
        self.configure("outside", POLICY_LEAF, vue2=True)
        self.delayed_section_code = business_code

        async def interleave():
            await asyncio.wait_for(self.section_delayed.wait(), timeout=5)
            await self.page.evaluate("window.fixtureTryUnproven()")
            path = self.root / "production/jilin/evidence/production_requests.jsonl"
            for _ in range(200):
                events = [json.loads(line) for line in path.read_text().splitlines()]
                if any(event["event"] == "business_aborted" and event.get("path") == GRID_CONFIG for event in events):
                    starts = [(event["run"], event["sequence"]) for event in events
                              if event["event"] == "business_request" and event.get("path") == SWITCH_SECTION]
                    self.assertEqual(len(starts), 1, "expected one in-flight approved request")
                    self.assertFalse(any(event["event"] == "business_response"
                                         and (event["run"], event["sequence"]) == starts[0] for event in events),
                                     "approved response completed before unproven request")
                    return
                await asyncio.sleep(.01)
            self.fail("unproven POST did not settle as unsent while the approved response was delayed")

        async def release_once_refused():
            try:
                await interleave()
            finally:
                self.release_section.set()

        result, _ = await asyncio.gather(self.with_accept(3, names="fixture,outside"), release_once_refused())
        return result

    async def test_delayed_approved_success_settles_while_unproven_grid_post_holds_only_its_indicator(self):
        result, instance = await self.accept_with_unproven_during_delayed_section(0)
        self.assertIsNone(result["block"], result)
        self.assertEqual(self.path_rows(instance, GRID_CONFIG),
                         [(GRID_CONFIG, "POST", 0, "not_sent", None, UNPROVEN_REASON)])
        self.assertEqual(self.path_rows(instance, SWITCH_SECTION), [(SWITCH_SECTION, "POST", 1, "finished", 200, None)] * 2)
        self.assert_held_dataset(instance, UNPROVEN_REASON, permanent=True)
        self.assert_original(instance, "outside", POLICY_LEAF[-1])

    async def test_delayed_approved_40302_takes_priority_over_local_unproven_grid_refusal(self):
        result, instance = await self.accept_with_unproven_during_delayed_section(40302)
        self.assertEqual((result["block"]["reason"], result["block"]["category"]),
                         ("observation_business_denied", "permission"))
        self.assertEqual(self.sent, [(SWITCH_SECTION, "section", 1)])
        self.assertEqual(self.path_rows(instance, GRID_CONFIG),
                         [(GRID_CONFIG, "POST", 0, "not_sent", None, UNPROVEN_REASON)])
        self.assertEqual(self.path_rows(instance, SWITCH_SECTION),
                         [(SWITCH_SECTION, "POST", 1, "stopped", 200, "observation_business_denied")])
        self.assertFalse((instance / "original/manifest.jsonl").exists())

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
        await self.prepare_comprehensive()
        result, instance = await self.with_accept(1)
        self.assertIsNone(result["block"])
        self.assertEqual(result["status"]["phase"], "handoff_request_budget_exhausted")
        self.assertEqual(self.sent, [(FOOT_CONTACT, "entry", 1)])
        with closing(Ledger(instance / "ledger.sqlite3")) as ledger:
            self.assertEqual(ledger.last_attempt("collect")["outcome"], "not_sent")
