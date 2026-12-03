"""Run the disclosure opener against synthetic Vue/ElTree state on loopback."""
import asyncio
from contextlib import closing
from hashlib import sha256
from http.server import BaseHTTPRequestHandler
import os
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest

from pmos.browser import inspection
from pmos.browser.disclosure_navigation import HOME_PATHS, HOME_VIEW, open_disclosure_leaf
from pmos.faults import Fault
from pmos.ledger import Ledger
from pmos.pacing import Policy
from pmos.production_accounting import SCHEMA as ACCOUNTING, ProductionLog
from pmos.production_candidates import SCHEMA
from pmos.production_navigation_inspection import MenuPlan, inspect_menus
from pmos.province_registry import NAVIGATION_KEY
from pmos.state import StateStore

import test_navigation_inspection_fixture as local_ui

TREE = Path(__file__).with_name("fixtures").joinpath("disclosure_el_tree.js").read_text(encoding="utf-8")
ENTRY = "/disclosure#/reports"
HOME = next(path for path in HOME_PATHS if path.endswith("getLatest"))
TARGET = "/fixture/target"
HTML = f"""<!doctype html><meta charset=utf-8><link rel=icon href=data:,>
<div id=header>列</div><aside>菜单</aside><main>报告</main>
<script>{TREE}
const opts = new URLSearchParams(location.search);
const depth = Number(opts.get('depth'));
const leaf = {{guid:'fixture-leaf', label:'叶', viewname:'FixtureReport'}};
let branch = leaf;
for (let i = depth - 2; i >= 1; i--) branch = {{guid:`fixture-group-${{i}}`, label:`目录${{i}}`, children:[branch]}};
const roots = [branch];
const tree = fixtureDisclosureTree(roots, {{lazy:opts.get('eager') !== '1', failure:opts.get('failure')}});
const header = document.querySelector('#header'), aside = document.querySelector('aside'), view = document.querySelector('main');
const events = {{clicks:0, nodeLevel:null, expansions:tree.expansions}};
header.__vue__ = {{$options:{{name:'chHeader'}}, menuBoxObj:{{fixture:roots}}}};
aside.__vue__ = {{$el:aside, $options:{{name:'chAside'}}, $refs:{{tree}}, decryData:rows=>rows,
  handleNodeClick(row, node) {{
    events.clicks++;
    events.nodeLevel = node?.level ?? null;
    const report = node?.level === depth - 1 && opts.get('failure') !== 'home';
    view.__vue__ = {{$el:view, $options:{{name:report ? 'FixtureReport' : 'FixtureHome'}}, viewId:report ? row.guid : null}};
    view.innerHTML = report ? '<button>查询</button>' : '<span>栏目首页</span>';
    if (report) fetch('{TARGET}', {{method:'POST'}}).catch(() => null);
    else fetch('{HOME}', {{method:'POST'}}).catch(() => null);
  }}
}};
</script>""".encode()


def menus(depth):
    chain = [(f"fixture-group-{i}", f"目录{i}") for i in range(1, depth - 1)] + [("fixture-leaf", "叶")]
    path = ["disclosure"]
    entries = []
    for key, label in chain:
        path = [*path, label]
        entries.append({"id": key, "path": path})
    return entries[-1], entries


class Site(BaseHTTPRequestHandler):
    def do_GET(self):
        self.reply(HTML, "text/html; charset=utf-8")

    def do_POST(self):
        self.reply(b'{"status":0,"data":[]}', "application/json")

    def reply(self, body, media):
        self.send_response(200)
        self.send_header("Content-Type", media)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@unittest.skipUnless(os.environ.get("PMOS_LOCAL_UI_TEST") == "1", "local browser fixture is opt-in")
class DisclosureNavigationFixture(unittest.IsolatedAsyncioTestCase):
    async def test_legacy_click_proves_lazy_lookup_but_not_eager_collapse(self):
        old_open = getattr(inspection, "OPEN_DISCLOSURE_JS", None)
        if old_open is None:
            self.skipTest("requires original province opener")
        async with local_ui.NavigationInspectionFixture().browser_fixture(Site) as (page, origin):
            for depth, eager, expected in ((3, 0, TARGET), (4, 0, HOME), (5, 0, HOME), (5, 1, TARGET)):
                with self.subTest(depth=depth, eager=eager):
                    await page.goto(f"{origin}/disclosure?depth={depth}&eager={eager}#/reports")
                    menu, _ = menus(depth)
                    async with page.expect_response(origin + expected, timeout=2000):
                        self.assertTrue((await page.evaluate(old_open, menu))["opened"])
                    node_level = await page.evaluate("events.nodeLevel")
                    self.assertEqual(node_level, depth - 1 if expected == TARGET else None)
                    self.assertEqual(await page.evaluate("events.expansions"), [])

    async def test_opener_expands_3_4_5_layers_and_halts_before_invalid_clicks(self):
        async with local_ui.NavigationInspectionFixture().browser_fixture(Site) as (page, origin):
            # Deny local report requests here as candidate-run would.
            await page.route(origin + TARGET, lambda route: route.abort())
            for depth, failure, reason in (
                (3, "", None), (4, "", None), (5, "", None),
                (4, "missing", "disclosure_tree_node_missing"), (4, "level", "disclosure_tree_level_mismatch"),
                (4, "parent", "disclosure_tree_path_mismatch"), (5, "expand", "disclosure_ancestor_not_expanded"),
                (5, "collapse_between", "disclosure_ancestor_not_expanded"),
            ):
                with self.subTest(depth=depth, failure=failure):
                    await page.goto(f"{origin}/disclosure?depth={depth}&failure={failure}#/reports")
                    request = {"path": TARGET}
                    gate = SimpleNamespace(origin=origin, stage="leaf", navigation_request=request,
                                           record=lambda *_args, **_fields: None)
                    menu, rows = menus(depth)

                    async def check():
                        if failure == "collapse_between":
                            await page.evaluate("() => {tree.getNode('fixture-group-1').expanded = false;}")

                    async def open_leaf():
                        await open_disclosure_leaf(page, gate, request, {"entry": ENTRY}, menu, rows,
                                                   check=check, timeout=.35)

                    if reason:
                        with self.assertRaisesRegex(Fault, "^" + reason + "$") as fault:
                            await open_leaf()
                        self.assertTrue(fault.exception.unsent)
                        self.assertEqual(await page.evaluate("events.clicks"), 0)
                    else:
                        await open_leaf()
                        self.assertEqual(await page.evaluate("events"), {"clicks": 1, "nodeLevel": depth - 1,
                                                                        "expansions": list(range(2, depth - 1))})
                        facts = gate.last_disclosure_leaf.diagnostic()
                        self.assertEqual(facts["disclosure_tree_node_found_before_expansion"], depth == 3)
                        self.assertEqual(facts["disclosure_tree_node_level"], depth - 1)
                        self.assertEqual(facts["disclosure_ancestors_expanded"], depth - 2)

    async def test_only_navigation_uses_the_deep_leaf_and_stops_early_on_home(self):
        if not hasattr(inspection, "DISCLOSURE_TREE_JS"):
            self.skipTest("requires merged Heilongjiang navigator")
        menu, _ = menus(4)
        plan = MenuPlan("HL220", "fixture", {"frame": ENTRY, "path": TARGET, NAVIGATION_KEY: {
            "dataset": "HL220", "entry": ENTRY, "path": menu["path"], "disclosure": True,
            "menu_sha256": sha256(menu["id"].encode()).hexdigest(),
            "binding": {"documentPath": "/disclosure", "route": "/reports", "component": "FixtureReport",
                        "queryText": "查询", "periodKind": "snapshot"},
        }})
        script = """() => async () => ({generation:'1'.repeat(32), menu_matches:true,
                      fields:[{path:'$data.viewId',type:'string',sha256:'a'.repeat(64)}]})"""
        async with local_ui.NavigationInspectionFixture().browser_fixture(Site) as (page, origin):
            async def no_op():
                pass

            async def attach(_province):
                return SimpleNamespace(stop=no_op), page

            for mode in ("report", "home"):
                with self.subTest(mode=mode), tempfile.TemporaryDirectory() as temporary:
                    await page.goto(f"{origin}/disclosure?depth=4&failure={mode}#/reports")
                    root = Path(temporary)
                    with closing(Ledger(root / "ledger.sqlite3")) as ledger:
                        policy = Policy(response_interval_seconds=.2, request_timeout_seconds=8)
                        province = SimpleNamespace(id="heilongjiang", origin=origin, policy=policy, browser={})
                        engine = SimpleNamespace(province=province, policy=policy, instance=root,
                                                 state=StateStore(root / "state"), ledger=ledger, clock=ledger.clock)
                        ledger.db.executescript(ACCOUNTING + SCHEMA)
                        ledger._write("INSERT INTO production_candidate_runs(run,receipt_json,receipt_sha256) VALUES(?,?,?)",
                                      (mode, "{}", "fixture"))
                        started = time.monotonic()
                        result = await inspect_menus(engine, ProductionLog(ledger, mode), [plan], script, 12,
                                                     {TARGET, HOME}, [], [], attach, asyncio.Event())
                        elapsed = time.monotonic() - started
                    item, = result["items"]
                    self.assertEqual((result["targets_sent"], result["requests_reserved"], result["block"]), (0, 0, None))
                    self.assertLess(elapsed, 5, result)
                    facts = item["disclosure_navigation"]
                    self.assertEqual(facts["disclosure_tree_node_found_before_expansion"], False)
                    self.assertEqual(facts["disclosure_tree_node_level"], 3)
                    self.assertEqual(facts["disclosure_ancestors_expanded"], 2)
                    if mode == "home":
                        self.assertEqual((item["phase"], item["reason"], result["reason"]),
                                         ("navigation", HOME_VIEW, HOME_VIEW))
                        self.assertTrue(facts["disclosure_home_request_seen"])
                        self.assertEqual(facts["visible_target_component_count"], 0)
                        self.assertEqual(facts["visible_view_component_counts"]["FixtureHome"], 1)
                        self.assertEqual(result["requests"][0]["outcome"], "not_sent")
                    else:
                        self.assertEqual((item["outcome"], item["reason"], result["reason"]), ("inspected", None, None))
                        self.assertIs(item["stable"]["menu_matches"], True)
                        self.assertIs(facts["disclosure_home_request_seen"], False)
