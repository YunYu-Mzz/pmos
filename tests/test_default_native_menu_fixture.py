"""Exercise the actual native controls and pre-send guard on loopback Edge."""
from hashlib import sha256
from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import asyncio
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from pmos.browser import inspection
from pmos.browser.native_menu_defaults import DefaultNativeMenus
from pmos.browser.native_menu_observation import ENTRY, PORTAL
from pmos.browser.native_menu_redirects import meter_redirects
from pmos.finereport import MAPPING_PATH, PATH as FORM_PATH
from pmos.pacing import Policy
from pmos.production_menu_observation import Limits, Menu, MenuGate, _observe
from pmos.state import StateStore

import test_navigation_inspection_fixture as local_ui
from test_production_menu_observation import DIRECTORY_QUERY, PORTAL_QUERY

ENTRY_DOCUMENT = urlsplit(ENTRY).path
PORTAL_DOCUMENT = urlsplit(PORTAL).path
PORTAL_FRAME = "/pxf-synthetic-report/"
PORTAL_CONFIG = "/fixture/menu-details"

FORM = """
<label>日期<input name=day aria-label=日期 type=date value=2026-11-21></label>
<label>选项<select aria-label=选项 name=scope><option value=alpha>甲</option><option value=beta selected>乙</option></select></label>
<div class=el-pagination><span aria-current=page>3</span></div>
<button type=button>查询</button>
"""
HEAD = '<meta charset=utf-8><link rel=icon href="data:,">'
READ = """const filters = () => ({day: document.querySelector('input').value,
  scope: document.querySelector('select').value, page: Number(document.querySelector('[aria-current]').textContent)});
  const send = (path, body) => fetch(path, {method: 'POST', body: JSON.stringify(body)});"""


@unittest.skipUnless(os.environ.get("PMOS_LOCAL_UI_TEST") == "1", "local UI browser test is opt-in")
class DefaultMenuFixture(unittest.IsolatedAsyncioTestCase):
    async def test_report_directory_and_portal_keep_default_controls_and_admit_one_query_each(self):
        if not hasattr(inspection, "DISCLOSURE_TREE_JS"):
            self.skipTest("requires the merged Heilongjiang native menu readers")
        wire = []
        disclosure = HEAD + f"""<body><div id=header></div><aside>目录树</aside><main></main>
        <script>
        {READ}
        const main = document.querySelector('main'), aside = document.querySelector('aside');
        const report = {{guid:'report', label:'报表', viewname:'spotgoods', infoCode:'source-report'}};
        const directory = {{guid:'directory', label:'目录', viewname:'recordList'}};
        const branch = {{guid:'branch', label:'分组', children:[report,directory]}};
        const group = {{data:branch, level:1, parent:{{level:0}}, expanded:false, expand(){{this.expanded=true;}}}};
        const leaves = {{report:{{data:report,level:2,parent:group}}, directory:{{data:directory,level:2,parent:group}}}};
        let selected;
        document.querySelector('#header').__vue__ = {{$options:{{name:'chHeader'}}, menuBoxObj:{{items:[branch]}}}};
        aside.__vue__ = {{$options:{{name:'chAside'}}, $el:aside, decryData:x=>x, $refs:{{tree:{{
          getNode:id=>id==='branch' ? group : group.expanded ? leaves[id] : null, getCurrentNode:()=>selected
        }}}}, handleNodeClick:open}};
        async function open(row) {{
          selected=row;
          main.replaceChildren();
          main.__vue__={{$options:{{name:row.viewname}},$el:main,viewId:row.guid,infoCode:row.infoCode}};
          if (row===report) {{
            const mapped = await (await send({MAPPING_PATH!r}, {{tableName:row.infoCode}})).json();
            const frame=document.createElement('iframe');
            frame.src=mapped.data.url;
            main.append(frame);
          }} else {{
            main.innerHTML={json.dumps(FORM)};
            main.__vue__.queryParam = {{data:{{menuId:row.guid}},pageInfo:{{pageNum:3,pageSize:20}}}};
            const run = (action) => send({DIRECTORY_QUERY!r}, {{data:{{menuId:row.guid,...filters(),action}},
                pageInfo:{{pageNum:3,pageSize:20}}}});
            await run('automatic');
            main.querySelector('button').onclick = () => {{
              Promise.resolve().then(() => run('query')).then(() => run('duplicate')).catch(() => null);
            }};
          }}
        }}
        </script>"""
        report = HEAD + FORM + f"""<script>
        {READ}
        const base = {FORM_PATH!r};
        const query = (cmd, op, fields) => fetch(base, {{method:'POST', body:new URLSearchParams({{cmd,op,...fields}})}});
        fetch(base + '?op=fr_form&cmd=form_getsource');
        document.querySelector('button').onclick = () => {{
          query('parameters_d','fr_dialog',filters()).then(() => fetch(base+'?op=fr_form&cmd=load_content'))
             .then(() => query('load_report_content','fr_form',filters()))
             .then(() => query('load_report_content','fr_form',{{...filters(),duplicate:1}})).catch(() => null);
        }};
        </script>"""
        portal = HEAD + f"""<body><button class=el-menu-item data-menu-id=portal onclick=openMenu()>门户报表</button>
        <button role=tab aria-selected=false aria-controls=content data-menu-id=portal>门户报表</button>
        <section role=tabpanel id=content hidden><iframe></iframe></section>
        <script>
        {READ}
        window.__MENU_TREE__ = [{{id:'portal-root',label:'门户组',children:[{{id:'portal',label:'门户报表'}}]}}];
        async function openMenu() {{
          await send({PORTAL_CONFIG!r}, {{menuId:'portal',menuCode:'test',menuPath:'/view',menuType:'leaf'}});
          document.querySelector('[role=tab]').setAttribute('aria-selected','true');
          document.querySelector('section').hidden=false;
          document.querySelector('iframe').src={PORTAL_FRAME!r}+'#/view';
        }}
        </script>"""
        portal_view = HEAD + FORM + f"""<script>
        {READ}
        document.querySelector('button').onclick = async () => {{
          await send({PORTAL_QUERY!r}, filters());
          await send({PORTAL_QUERY!r}, {{...filters(), duplicate:1}}).catch(() => null);
        }};
        </script>"""
        pages = {ENTRY_DOCUMENT: disclosure, PORTAL_DOCUMENT: portal, FORM_PATH: report, PORTAL_FRAME: portal_view}

        class Site(BaseHTTPRequestHandler):
            def answer(self, payload, media="application/json"):
                self.send_response(200)
                self.send_header("Content-Type", media)
                self.end_headers()
                self.wfile.write(payload.encode())

            def do_GET(self):
                wire.append(("GET", self.path, None))
                path = urlsplit(self.path)
                if path.path in pages and (path.path != FORM_PATH or path.query.startswith("viewlet=")):
                    self.answer(pages[path.path], "text/html; charset=utf-8")
                else:
                    self.answer('{"status":0}')

            def do_POST(self):
                raw = self.rfile.read(int(self.headers["content-length"])).decode()
                data = parse_qs(raw) if self.path == FORM_PATH else json.loads(raw)
                wire.append(("POST", self.path, data))
                if self.path == MAPPING_PATH:
                    self.answer(json.dumps({"status": 0, "data": {"tableName": "source-report",
                                                                  "url": FORM_PATH + "?viewlet=fixture"}}))
                elif self.path == FORM_PATH:
                    self.answer(json.dumps({"htmlTag": "<table><tr><td>一行</td></tr></table>"}))
                else:
                    self.answer('{"status":0,"data":[{"value":1}]}')

            def log_message(self, *args):
                pass

        menu_plan = [Menu(alias, path, sha256(identity.encode()).hexdigest(), identity)
                     for alias, identity, path in [("HL123", "report", ("disclosure", "分组", "报表")),
                                                   ("HL100", "directory", ("disclosure", "分组", "目录")),
                                                   ("HL011", "portal", ("门户组", "门户报表"))]]
        async with local_ui.NavigationInspectionFixture().browser_fixture(Site) as (page, origin):
            await page.goto(origin + ENTRY, timeout=5000)
            wire.clear()
            with TemporaryDirectory() as temporary:
                root = Path(temporary)
                state = StateStore(root / "state")
                state.set_control(stop_all=True)
                province = SimpleNamespace(id="fixture", origin=origin, browser={}, policy=Policy(request_timeout_seconds=5))
                gate = MenuGate(page, province, root / "run", menu_plan, Limits(12, 12, 80, 480), state, asyncio.Event(),
                                paths={DIRECTORY_QUERY}, interval=0)
                gate.native = DefaultNativeMenus(page, province, gate)
                with patch("pmos.production_menu_observation.QUIET", .2):
                    items, login = await _observe(gate, gate.native, menu_plan, None, None, meter_redirects)
                self.assertTrue(login["verified"], (gate.reason, gate.errors))
                self.assertEqual([item["status"] for item in items], ["observed"] * 3,
                                 (gate.reason, gate.refusal_receipt(), gate.results))
                self.assertEqual([item["query_requests"] for item in items], [1, 1, 1])
                self.assertEqual([item["target_response"]["rows"] for item in items], [1, 1, 1])
                for item in items:
                    self.assertEqual([f["value"] for f in item["controls"]["filters"]], ["2026-11-21", "beta"])
                    self.assertEqual(item["controls"]["pager"]["page"], 3)
                self.assertEqual(gate.used["http_routes"], len(wire))
                self.assertEqual(gate.counts()["route_categories"].get("navigation"), 1)
                self.assertEqual(gate.counts()["route_categories"].get("companion"), 2)
                self.assertEqual(sum(r["count"] for r in gate.refusal_receipt()["refused_routes"]
                                     if r["category"] == "target_already_sent"), 3)
        dates = {"day": "2026-11-21", "scope": "beta", "page": 3}
        self.assertEqual([body for method, path, body in wire if method == "POST" and path == PORTAL_QUERY], [dates])
        self.assertEqual([body["data"] for method, path, body in wire if method == "POST" and path == DIRECTORY_QUERY],
                         [{"menuId": "directory", **dates, "action": action} for action in ("automatic", "query")])
        reports = [body for method, path, body in wire if method == "POST" and path == FORM_PATH
                   and body["cmd"] == ["load_report_content"]]
        self.assertEqual(reports, [{"cmd": ["load_report_content"], "op": ["fr_form"], "day": ["2026-11-21"],
                                    "scope": ["beta"], "page": ["3"]}])
