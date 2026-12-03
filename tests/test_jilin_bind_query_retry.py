"""Exercise the browser-side native pagination retry handle."""
import json
from pathlib import Path
import shutil
import subprocess
import unittest


@unittest.skipUnless(shutil.which("node"), "Node is required for the offline DOM fixture")
class JilinBindQueryRetryTests(unittest.TestCase):
    binder = Path(__file__).parents[1] / "provinces/jilin/scripts/jilin_bind_query.js"

    def run_js(self, script):
        result = subprocess.run(["node", "-"], input=script, text=True, capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_retry_reuses_native_query_and_is_single_use(self):
        args = {
            "dataset": "JL254",
            "route": "/fixture",
            "periodKind": "day",
            "dateLabels": ["日期"],
            "dateInputCount": 1,
            "maxPageSize": 10,
            "preparePeriod": "2026-11-25",
            "preparePageSize": 10,
            "paginationSession": {"token": "synthetic", "period": "2026-11-25", "page": 1, "size": 10},
        }
        script = f"const bind = ({self.binder.read_text()});\nconst args = {json.dumps(args)};\n" + r'''
global.location = new URL('https://pmos.jl.sgcc.com.cn/pxf-newSpottrade-out/#/fixture');
global.document = {readyState: 'complete'};
global.getComputedStyle = () => ({visibility: 'visible'});
const input = {value: '2026-11-25', getClientRects: () => [1],
  getAttribute: name => name === 'aria-label' ? '日期' : null};
const button = {getClientRects: () => [1], innerText: '查询', clicks: 0,
  click() { this.clicks += 1; }};
const pagerElement = {getClientRects: () => [1], querySelectorAll: () => []};
const pickerComponent = {type: {name: 'ElDatePicker'},
  props: {valueFormat: 'YYYY-MM-DD', modelValue: '2026-11-25'}, emit() {}};
const pagerComponent = {type: {name: 'ElPagination'}, props: {pageSize: 10, currentPage: 1, pageSizes: [10]}};
const rootComponent = {type: {name: 'FixtureRoot'}, subTree: {}};
const app = {querySelectorAll(selector) {
  if (selector === 'input') return [input];
  if (selector === 'button') return [button];
  if (selector === '.el-pagination') return [pagerElement];
  if (selector === '.el-loading-mask,[aria-busy="true"]') return [];
  return [];
}, __vue_app__: {}, _vnode: {component: rootComponent}};
const pickerVNode = {el: input, component: pickerComponent, props: {'onUpdate:modelValue': () => {}}};
const pagerVNode = {el: pagerElement, component: pagerComponent};
const pagerPageVNode = {component: {type: {name: 'ElPaginationPager'}, props: {currentPage: 1}}};
pagerComponent.subTree = {children: [pagerPageVNode]};
rootComponent.subTree = {children: [pickerVNode, pagerVNode]};
let marker;
global.document.querySelector = selector => selector === '#app' ? app : null;
global.document.getElementById = id => id === 'pmos-jilin-query-binding' && marker?.isConnected ? marker : null;
global.document.createElement = () => ({});
global.document.body = {appendChild(node) {
  marker = node;
  node.isConnected = true;
  node.remove = () => { node.isConnected = false; };
}};
async function run() {
  const ready = await bind(args);
  const first = await marker.__vue__.__pmosJilinQuery('2026-11-25', 1, 10);
  const retry = () => bind({...args, paginationRetry: args.paginationSession});
  const retried = await retry();
  const duplicate = await retry();
  console.log(JSON.stringify({ready, first, retried, duplicate, clicks: button.clicks}));
}
run().catch(error => { console.error(error); process.exitCode = 1; });
'''
        self.assertEqual(self.run_js(script), {"ready": True, "first": True, "retried": True,
                                                "duplicate": False, "clicks": 2})
