"""Opt-in Chromium test in a fresh profile against a synthetic loopback menu."""
import asyncio
from hashlib import sha256
from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs

from pmos.browser import inspection
from pmos.browser.native_menu_observation import ENTRY, PORTAL, NativeReport
from pmos.browser.native_menu_redirects import meter_redirects
from pmos.finereport import PATH as FORM_PATH
from pmos.pacing import Policy
from pmos.production_menu_observation import ENTRY_CONFIG_PATHS, Limits, Menu, MenuGate, _observe
from pmos.state import StateStore

import test_navigation_inspection_fixture as local_ui
from test_production_menu_observation import CHANGE_TYPE, DAY, MAPPING_PATH, PARENT

ENTRY_DOCUMENT = ENTRY.split("#")[0]
PORTAL_DOCUMENT = PORTAL.split("#")[0]
ANCILLARY_CONFIG = ["/px-settlement-infpubquery/" + path for path in (
    "ipProvinceUrl/queryProvinceUrlList", "pSysparamConfig/getFootProg", "pSysparamConfig/getFootContact",
    "ipNoticeApply/getRollNoticeApplyData",
)]
UNKNOWN_POST = "/synthetic/unlisted"
BOOTSTRAP = FORM_PATH + "?op=fr_form&cmd=form_getsource"
LOAD_CONTENT = FORM_PATH + "?op=fr_form&cmd=load_content"
SENTINELS = [
    ("HL123", "供需与约束", "预测信息", "电力电量供需平衡预测（日）"),
    ("HL138", "电网运行", "实际负荷"),
]


@unittest.skipUnless(os.environ.get("PMOS_LOCAL_UI_TEST") == "1", "local UI browser test is opt-in")
class NativeMenuFixture(unittest.IsolatedAsyncioTestCase):
    async def test_native_report_with_redirect_and_one_fixed_query(self):
        await self.check_native_reports(cold=False)

    async def test_cold_portal_loads_disclosure_tree_then_queries_both_sentinels(self):
        await self.check_native_reports(cold=True)

    async def test_cold_portal_cannot_build_tree_without_the_parent_or_type_configuration(self):
        for path in (PARENT, CHANGE_TYPE):
            with self.subTest(path=path), patch("pmos.production_menu_observation.ENTRY_CONFIG_PATHS",
                                                ENTRY_CONFIG_PATHS - {path}):
                await self.check_native_reports(cold=True, missing=path)

    async def test_form_panel_click_proves_one_target_among_three_protocol_requests(self):
        await self.check_native_reports(cold=False, query_steps=True)

    async def test_two_unavailable_report_iframes_stop_the_batch(self):
        await self.check_native_reports(cold=False, unavailable=True)

    async def test_report_document_and_bootstrap_hit_limits_before_send(self):
        for limits, reason, wire_count in (
            (Limits(1, 10, 50, 120), "native_menu_business_limit", 1),
            (Limits(4, 10, 2, 120), "native_menu_batch_business_limit", 4),
            (Limits(4, 10, 50, 1), "native_menu_route_limit", 1),
            (Limits(4, 8, 50, 120), "native_menu_shared_entry_limit", 9),
        ):
            with self.subTest(reason=reason):
                await self.check_native_reports(cold=reason == "native_menu_shared_entry_limit",
                                                limited=(limits, reason, wire_count))

    async def check_native_reports(self, *, cold, missing=None, unavailable=False, query_steps=False, limited=None):
        if not hasattr(inspection, "DISCLOSURE_TREE_JS"):
            self.skipTest("requires the merged Heilongjiang native menu readers")
        wire = []
        plan, roots, reports = [], [], {}
        labels_to_open = ((*SENTINELS, ("HL124", "供需与约束", "省间联络线")) if unavailable
                          else SENTINELS if cold else SENTINELS[:1])
        for alias, *labels in labels_to_open:
            identity, source = "fixture-menu-" + alias, "fixture-source-" + alias
            plan.append(Menu(alias, ("disclosure", *labels), sha256(identity.encode()).hexdigest()))
            branch = {"guid": identity, "label": labels[-1], "viewname": "spotgoods", "infoCode": source}
            for index, label in reversed(list(enumerate(labels[:-1]))):
                branch = {"guid": f"fixture-group-{alias}-{index}", "label": label, "children": [branch]}
            roots.append(branch)
            reports[source] = FORM_PATH + "?viewlet=fixture-private-view-" + alias
        roots.append({"guid": "fixture-auxiliary-group", "label": "其他", "children": []})

        boot = f"""
        async function loadTree() {{
          for (const path of {json.dumps(ANCILLARY_CONFIG)}) await post(path, {{}});
          for (const lookup of ['fixture-private-one', 'fixture-private-two']) {{
            await post({json.dumps(UNKNOWN_POST)} + '?lookup=' + lookup, {{lookup}}).catch(() => null);
          }}
          const parents = await post({json.dumps(PARENT)}, {{}});
          const tree = [];
          for (const [slot, parent] of parents.entries()) {{
            const children = await post({json.dumps(CHANGE_TYPE)}, {{slot}});
            tree.push({{...parent, children}});
          }}
          header.__vue__.menuBoxObj = {{z:tree}};
        }}
        loadTree().catch(() => {{}});
        """ if cold else ""
        menu_box = "null" if cold else json.dumps({"z": roots}, ensure_ascii=False)
        blank = b'<meta charset=utf-8><link rel=icon href="data:,">'
        entry = blank + f"""<body>
        <div id=header></div><div id=aside></div><div id=report></div>
        <script>
          const header=document.querySelector('#header');
          const aside=document.querySelector('#aside');
          const report=document.querySelector('#report');
          const pending=document.createComment('Vue placeholder');
          report.before(pending);
          header.__vue__={{$options:{{name:'chHeader'}}, menuBoxObj:{menu_box}}};
          report.__vue__={{$options:{{name:'spotgoods'}}, $el:report, $children:[{{$el:pending}}]}};
          aside.__vue__={{$options:{{name:'chAside'}}, decryData:x=>x, handleNodeClick}};
          async function post(path, body) {{
            return (await (await fetch(path, {{method:'POST',body:JSON.stringify(body)}})).json()).data;
          }}
          async function handleNodeClick(item){{
            Object.assign(report.__vue__,{{infoCode:item.infoCode,viewId:item.guid}});
            const mapped=await post({json.dumps(MAPPING_PATH)}, {{tableName:item.infoCode}});
            const frame=document.createElement('iframe');
            frame.hidden=true;
            frame.addEventListener('load', () => {{frame.hidden=false;}}, {{once:true}});
            frame.src=mapped.url;
            report.replaceChildren(frame);
          }}
          {boot}
        </script>""".encode()
        report = blank + f"""<link rel=stylesheet href='/from.css'>
        <label>日期<input name=day aria-label=日期 type=date value=2026-11-21></label>
        <label>选项<select name=scope><option value='' selected>选择</option><option value='first'>首项</option></select></label>
        <button onclick="query()">查询</button><output></output><script>
        fetch({json.dumps(BOOTSTRAP)}).then(response => response.json()).catch(() => null);
        async function send(fields) {{
          return fetch({json.dumps(FORM_PATH)}, {{method:'POST',body:new URLSearchParams(fields)}});
        }}
        async function query(){{
          const date=document.querySelector('input').value;
          const scope=document.querySelector('select').value;
          if ({json.dumps(query_steps)}) {{
            await (await send({{op:'fr_dialog',cmd:'parameters_d',date,scope}})).json();
            await (await fetch({json.dumps(LOAD_CONTENT)})).json();
          }}
          const response = await send({{op:'fr_form',cmd:'load_report_content',date,scope}});
          document.querySelector('output').value = (await response.json()).data.length;
        }}
        </script>""".encode()

        class Site(BaseHTTPRequestHandler):
            def do_GET(self):
                wire.append(("GET", self.path, None))
                if self.path == "/from.css":
                    self.send_response(302)
                    self.send_header("Location", "/to.css")
                    self.end_headers()
                elif self.path == "/to.css":
                    self.reply(b"body {color: #141414}", "text/css")
                elif self.path == ENTRY_DOCUMENT:
                    self.reply(entry, "text/html; charset=utf-8")
                elif self.path in (BOOTSTRAP, LOAD_CONTENT):
                    self.reply(b'{"status":"success"}', "application/json")
                else:
                    document = (blank + "<main>服务不可用</main>".encode() if unavailable else report)
                    self.reply(document if self.path in reports.values() else blank, "text/html; charset=utf-8")

            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("content-length", "0")))
                body = ({k: values[0] for k, values in parse_qs(raw.decode()).items()}
                        if self.path == FORM_PATH else json.loads(raw))
                wire.append(("POST", self.path, body))
                if self.path == PARENT:
                    data = [{key: value for key, value in root.items() if key != "children"} for root in roots]
                elif self.path == CHANGE_TYPE:
                    data = roots[body["slot"]]["children"]
                elif self.path in ANCILLARY_CONFIG:
                    data = {}
                elif self.path == MAPPING_PATH:
                    source = body["tableName"]
                    data = {"url": reports[source], "tableName": source, "guid": "fixture-private-guid",
                            "infoName": "合成报表", "state": "1", "marketId": "fixture-private-market"}
                else:
                    data = [{"quantity": 1}]
                self.reply(json.dumps({"status": 0, "data": data}).encode(), "application/json")

            def reply(self, payload, media):
                self.send_response(200)
                self.send_header("Content-Type", media)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        async with local_ui.NavigationInspectionFixture().browser_fixture(Site) as (page, origin):
            await page.goto(origin + (PORTAL if cold else ENTRY))
            wire.clear()
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                province = SimpleNamespace(id="fixture", origin=origin, browser={}, policy=Policy(
                    response_interval_seconds=.2, request_timeout_seconds=10))
                state = StateStore(root / "state")
                state.set_control(stop_all=True)
                limits = limited[0] if limited else Limits(6 if query_steps else 4, 10, 50, 120)
                gate = MenuGate(page, province, root / "run", plan, limits, state, asyncio.Event())
                gate.native = native = NativeReport(page, province, gate)
                if cold:
                    self.assertEqual(page.url, origin + PORTAL_DOCUMENT + "#/dashboard")
                    self.assertEqual(await native.loaded(), [])
                with patch("pmos.production_menu_observation.QUIET", 0.3):
                    items, login = await _observe(gate, native, plan, DAY, 2 if unavailable else len(plan), meter_redirects)
                if missing:
                    self.assertEqual(gate.reason, "native_menu_entry_tree_missing", (gate.errors, items, wire))
                    self.assertTrue(all(item["status"] == "not_started" for item in items))
                    self.assertNotIn(missing, [path for _, path, _ in wire])
                    self.assertFalse(state.blocked())
                    return
                if limited:
                    _, reason, wire_count = limited
                    self.assertEqual(gate.reason, reason, (gate.errors, items, wire))
                    self.assertEqual((len(wire), gate.counts()["http_routes"]), (wire_count, wire_count))
                    self.assertFalse(state.blocked())
                    return
                if unavailable:
                    self.assertEqual(gate.reason, "native_menu_sentinels_unavailable", (gate.errors, items, wire))
                    self.assertEqual([item["status"] for item in items], ["service_unavailable"] * 2 + ["not_started"])
                    self.assertTrue(all(not item["query_clicked"] for item in items))
                    self.assertEqual([path for _, path, _ in wire], [MAPPING_PATH, reports["fixture-source-HL123"],
                                                                  MAPPING_PATH, reports["fixture-source-HL138"]])
                    self.assertFalse(state.blocked())
                    return
                self.assertIsNone(gate.reason, (gate.reason, gate.errors, items, wire))
                self.assertEqual(login, {"verified": True, "http_routes": 9 if cold else 0,
                                         "method": "metered_entry" if cold else "loaded_page_only"})
                self.assertEqual([item["status"] for item in items], ["observed"] * len(plan))
                expected = []
                if cold:
                    expected = [("GET", ENTRY_DOCUMENT, None), *[("POST", path, {}) for path in ANCILLARY_CONFIG],
                                ("POST", PARENT, {}), *[("POST", CHANGE_TYPE, {"slot": index}) for index in range(3)]]
                    self.assertEqual(gate.refusal_receipt()["refused_routes"], [{"method": "POST", "path": UNKNOWN_POST,
                        "stage": "entry", "category": "unattributed", "count": 2}])
                for menu, item in zip(plan, items, strict=True):
                    source = "fixture-source-" + menu.alias
                    self.assertEqual(item["report_admissions"], [{"menu": menu.alias, "stage": "open", "path": FORM_PATH,
                        "result": "verified", "step": "budget", "request_frame": "child", "owner_verified": True,
                        "mapping_sequence": item["responses"][0]["sequence"]}])
                    self.assertEqual(item["controls"]["filters"][0]["kind"], "date")
                    self.assertEqual(item["controls"]["filters"][1]["options"], 2)
                    target = next(row for row in item["responses"] if row["sequence"] == item["target_sequence"])
                    document = next(row for row in item["responses"] if row["category"] == "report_document")
                    self.assertEqual((target["path"], target["report_target"], target["rows"], target["row_fields"]),
                                     (FORM_PATH, True, 1, ["quantity"]))
                    self.assertEqual(target["report_document_sequence"], document["sequence"])
                    self.assertEqual(target["body"]["fields"], {k: {"type": "string"} for k in ("op", "cmd", "date", "scope")})
                    expected += [("POST", MAPPING_PATH, {"tableName": source}), ("GET", reports[source], None)]
                    remaining = wire[len(expected):]
                    self.assertIn(remaining[0][1], ("/from.css", BOOTSTRAP))
                    # CSS and the initial script fetch may race. Both complete before the query.
                    bootstrap = [("GET", "/from.css", None), ("GET", "/to.css", None), ("GET", BOOTSTRAP, None)]
                    self.assertCountEqual(remaining[:3], bootstrap)
                    self.assertLess(remaining.index(bootstrap[0]), remaining.index(bootstrap[1]))
                    expected.extend(remaining[:3])
                    if query_steps:
                        expected += [("POST", FORM_PATH, {"op": "fr_dialog", "cmd": "parameters_d", "date": DAY, "scope": "first"}),
                                     ("GET", LOAD_CONTENT, None)]
                    expected += [("POST", FORM_PATH, {"op": "fr_form", "cmd": "load_report_content", "date": DAY, "scope": "first"})]
                self.assertEqual(wire, expected)
                self.assertEqual(gate.counts()["http_routes"], len(wire))
                self.assertEqual(gate.counts()["shared_entry_business"], 10 if cold else 1)
                self.assertEqual(gate.counts()["batch_business"], 16 if cold else 6 if query_steps else 4)
                self.assertEqual(gate.counts()["menu_business"], {item.alias: 6 if query_steps else 4 for item in plan})
                self.assertNotIn("fixture-private", gate.log.path.read_text())
