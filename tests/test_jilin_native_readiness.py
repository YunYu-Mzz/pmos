"""Synthetic DOM fixtures for Jilin's native menu and member initialization."""
import json
from pathlib import Path
import shutil
import subprocess
import unittest

from pmos.browser.jilin_navigation import (
    ATTACHMENT_ENTRY_DIAGNOSTIC_JS, ATTACHMENT_HOME_CLICK_JS, ATTACHMENT_HOME_DIAGNOSTIC_JS, MENU_JS, VIEW_JS,
)


@unittest.skipUnless(shutil.which("node"), "Node is required for the offline DOM fixture")
class JilinNativeReadinessTests(unittest.TestCase):
    binder = Path(__file__).parents[1] / "provinces/jilin/scripts/jilin_bind_query.js"
    filter_controls = binder.with_name("jilin_filter_controls.js")

    def run_js(self, script):
        result = subprocess.run(["node", "-"], input=script, text=True, capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_licence_snapshot_calls_only_the_verified_native_component(self):
        spec = json.loads((self.binder.parents[1] / "datasets/JL593.json").read_bytes())
        request = spec["request"]
        args = request["prepare"][0]["args"]
        self.assertEqual(request["path"], "/px-settlement-infpubquery/electricityLicence/getLicenceInfo")
        self.assertEqual(request["args"], [])
        result = self.run_js(f"const bind = ({self.binder.read_text()});\nconst args = {json.dumps(args)};\n" + r"""
global.location = new URL('https://pmos.jl.sgcc.com.cn/pxf-settlement-outnetpub/#/pxf-settlement-outnetpub/columnHomeLeftMenuNew');
global.getComputedStyle = element => ({visibility: element.hidden ? 'hidden' : 'visible'});
const visible = () => [1];
let selected = {currentNode: {label: args.title, guid: 'synthetic-menu'}};
const tree = {getClientRects: visible, __vue__: {getCurrentNode: () => selected}};
const calls = [];
const view = {$options: {name: 'electricityLicence'}, $el: {getClientRects: visible},
  tableData: [], infoCode: 'synthetic-info', viewId: 'synthetic-menu',
  queryParam: {data: {menuId: 'synthetic-menu'}},
  getLicenceInfo: () => calls.push('licence'), getIpc: () => calls.push('publication')};
const aside = {$options: {name: 'chAside'}, viewName: 'electricityLicence', viewCode: view.infoCode};
const root = {$children: [view, aside]};
const app = {__vue__: root};
global.document = {querySelector: () => app, querySelectorAll: () => [tree]};
async function run() {
  const ready = await bind(args);
  const before = calls.slice();
  root.__pmosJilinQuery();
  selected = {currentNode: {label: args.title, guid: 'other-menu'}};
  let changed;
  try { root.__pmosJilinQuery(); } catch (error) { changed = error.message; }
  console.log(JSON.stringify({ready, before, calls, changed}));
}
run();
""")
        self.assertEqual(result, {"ready": True, "before": [], "calls": ["licence"],
                                  "changed": "jilin_selected_menu_changed"})

    def test_attachment_home_records_only_visible_control_counts_in_the_latest_panel(self):
        reply = self.run_js(f"const inspect = ({ATTACHMENT_HOME_DIAGNOSTIC_JS});\n" + r"""
global.getComputedStyle = element => ({visibility: element.hidden ? 'hidden' : 'visible'});
global.location = new URL('https://fixture.test/home');
const visible = () => [1];
const input = {getClientRects: visible, getAttribute: key => key === 'placeholder' ? '请输入标题' : null};
const button = {getClientRects: visible, innerText: '搜索'};
const link = href => ({getClientRects: visible, getAttribute: () => href});
const panel = {querySelectorAll: selector => ({
  'input[type=text],input[type=search]': [input, {...input, hidden: true}],
  'button,[role=button]': [button], 'tbody tr': [button],
  'a[href]': [link('/private-fixture'), link('https://other.test/file'), link('#'), link('https://%')]
})[selector]};
const label = {getClientRects: visible, innerText: '最新信息', childElementCount: 0, closest: () => panel};
const view = {getClientRects: visible, querySelectorAll: () => [label, {...label, hidden: true}]};
const component = {$options: {name: 'overViewInformationDisclosure'}, $el: view};
const root = {$children: [component, component]};
global.document = {querySelector: () => ({__vue__: root})};
const result = inspect();
root.$children.push({...component});
console.log(JSON.stringify({result, ambiguous: inspect()}));
""")
        self.assertEqual(reply, {
            "result": {"view_count": 1, "latest_label_count": 1, "panel_bound": True,
                       "title_inputs": 1, "search_controls": 1, "visible_rows": 1,
                       "links": {"same_origin": 1, "other_origin": 1, "invalid": 1}},
            "ambiguous": {"view_count": 2},
        })

    def test_attachment_home_click_requires_one_visible_native_home_control(self):
        reply = self.run_js(f"const probe = ({ATTACHMENT_HOME_CLICK_JS});\n" + r"""
global.getComputedStyle = element => ({visibility: element.hidden ? 'hidden' : 'visible'});
const visible = () => [1];
const openWindow = () => { throw Error('unexpected popup'); };
global.window = {open: openWindow};
let clicks = 0;
const home = {getClientRects: visible, innerText: '首页', closest: () => null,
  querySelector: () => null, matches: () => false, click: () => { clicks++; window.open(); }};
const controls = [home, {...home, hidden: true}];
const header = {$options: {name: 'chHeader'}, $el: {getClientRects: visible, querySelectorAll: () => controls},
  catalogues: [{label: '首页'}]};
global.document = {querySelector: () => ({__vue__: {$children: [header]}})};
async function run() {
  const inspected = await probe({inspectOnly: true});
  const clicksBefore = clicks;
  const clicked = await probe(null);
  controls.push({...home});
  const ambiguous = await probe();
  console.log(JSON.stringify({inspected, clicksBefore, clicked, ambiguous, clicks, restored: window.open === openWindow}));
}
run();
""")
        self.assertTrue(reply["inspected"]["home_control_ready"])
        self.assertEqual(reply["clicksBefore"], 0)
        self.assertTrue(reply["clicked"]["home_clicked"] and reply["clicked"]["popup_requested"])
        self.assertEqual(reply["ambiguous"]["home_control_count"], 2)
        self.assertEqual(reply["clicks"], 1)
        self.assertTrue(reply["restored"])

    def test_attachment_inspects_native_title_and_row_handlers_without_invoking_them(self):
        reply = self.run_js(f"const inspect = ({ATTACHMENT_ENTRY_DIAGNOSTIC_JS});\n" + r"""
global.getComputedStyle = () => ({visibility: 'visible'});
const visible = () => [1];
const record = {id: 'fixture-leaf', label: 'Fixture notice'};
const node = {data: record};
const tree = {getClientRects: visible, __vue__: {data: [record], getNode: () => node,
  getCurrentNode: () => record}};
const title = {localName: 'span', nodeType: 1, getClientRects: visible, innerText: 'Fixture title',
  closest: () => null, matches: () => false, click: () => titleClick()};
const titleCell = {innerText: title.innerText, contains: element => element === title, click: () => rowClick()};
let actions = 0;
const rowClick = () => actions++;
const table = {__vue__: {$listeners: {'row-click': rowClick}}};
const row = {getClientRects: visible, cells: [titleCell], closest: () => table, querySelectorAll: () => [],
  contains: element => element === title};
const titleClick = () => actions++;
const titleVNode = {elm: title, componentOptions: {listeners: {click: {fns: titleClick}}}};
const view = {$options: {name: 'operationOrganizationQuery'},
  $el: {getClientRects: visible, querySelectorAll: selector => selector === '.el-dialog__wrapper' ? [] : [row]},
  _vnode: {componentInstance: {_vnode: {children: [titleVNode]}}}, viewId: record.id,
  infoCode: 'fixture-code', rowClick, titleClick,
  resultValue: [{guid: 'fixture-guid', title: title.innerText, attachment: [{id: 'fixture-file', name: 'fixture.pdf'}]}]};
const aside = {$options: {name: 'chAside'}, viewName: view.$options.name, viewCode: view.infoCode};
global.document = {querySelector: () => ({__vue__: {$children: [view, aside]}}), querySelectorAll: () => [tree]};
const openWindow = () => { throw Error('unexpected popup'); };
global.window = {open: openWindow};
const reference = {guid: 'fixture-guid', title: title.innerText, fileId: 'fixture-file', fileName: 'fixture.pdf'};
async function run() {
  const binding = await inspect({path: [record.label], reference});
  const wrongFile = await inspect({path: [record.label], reference: {...reference, fileId: 'different'}});
  const beforeProbe = actions;
  const probe = await inspect({path: [record.label], reference, action: 'probe-detail'});
  const control = await inspect({path: [record.label], reference, action: 'probe-control'});
  console.log(JSON.stringify({binding, wrongFile, beforeProbe, probe, control, actions, restored: window.open === openWindow}));
}
run();
""")
        self.assertTrue(reply["binding"]["ready"])
        self.assertEqual(reply["binding"]["title_control_count"], 0)
        self.assertEqual(reply["binding"]["vue_title_click_bindings"], [{"tag": "span", "handler": "titleClick"}])
        self.assertTrue(reply["binding"]["row_click_bound"])
        self.assertFalse(reply["wrongFile"]["ready"])
        self.assertEqual(reply["beforeProbe"], 0)
        self.assertTrue(reply["probe"]["row_clicked"] and reply["restored"])
        self.assertTrue(reply["control"]["detail_control_clicked"])
        self.assertEqual(reply["actions"], 2)

    def test_jl295_prepares_the_compact_native_month_before_querying(self):
        result = self.run_js(f"const bind = ({self.binder.read_text()});\n" + r"""
global.getComputedStyle = () => ({visibility: 'visible'});
const route = '/pxf-newSpottrade-out/dwfhztqk';
global.location = {origin: 'https://pmos.jl.sgcc.com.cn', pathname: '/pxf-newSpottrade-out/', hash: '#' + route};
const visible = () => [1];
const input = {placeholder: '选择年月', value: '2026-11', getClientRects: visible};
const pager = {getClientRects: visible, querySelectorAll: () => []};
const changes = [], queries = [];
const month = {valueFormat: 'YYYYMM', modelValue: '202611'};
const button = {textContent: '查询', getClientRects: visible, getAttribute: () => null,
  click: () => queries.push(month.modelValue)};
const picker = {el: {contains: candidate => candidate === input}, props: {'onUpdate:modelValue': () => {}},
  component: {type: {name: 'ElDatePicker'}, props: month, emit(event, value) {
    changes.push([event, value]);
    month.modelValue = value;
    input.value = value.slice(0, 4) + '-' + value.slice(4);
  }}};
const selectors = {'input': [input], 'button': [button], '.el-pagination': [pager]};
const app = {__vue_app__: {}, querySelectorAll: selector => selectors[selector] || [], appendChild(marker) {
  attached = marker;
  marker.isConnected = true;
}, _vnode: {children: [picker, {el: pager, component: {type: {name: 'ElPagination'}, props: {currentPage: 1, pageSize: 10}}}]}};
let attached = null;
const appendChild = app.appendChild;
global.document = {readyState: 'complete', body: {appendChild}, querySelector: () => app, getElementById: () => attached,
  createElement: () => ({remove() { attached = null; this.isConnected = false; }})};
async function run() {
  const args = {dataset: 'JL295', route, periodKind: 'month', dateInputCount: 1, dateLabels: ['选择年月'],
    preparePeriod: '2026-10', preparePageSize: 10, maxPageSize: 10};
  await bind(args);
  const before = queries.length;
  await attached.__vue__.__pmosJilinQuery('2026-10', 1, 10);
  console.log(JSON.stringify({before, changes, queries}));
}
run().catch(error => { console.error(error); process.exitCode = 1; });
""")
        self.assertEqual(result, {"before": 0, "changes": [["update:modelValue", "202610"]], "queries": ["202610"]})

    def test_filter_survey_uses_native_options_and_never_opens_the_pager(self):
        reply = self.run_js(f"const inspect = ({self.filter_controls.read_text()});\n" + r"""
global.getComputedStyle = () => ({visibility: 'visible'});
let opened = false, clicks = 0;
const form = {querySelector: () => ({textContent: 'Synthetic filter'})};
const pager = {};
const input = {value: '', matches: () => false, getClientRects: () => [1], click() {
  clicks++;
  opened = !opened;
}, getAttribute: name => name === 'aria-controls' ? 'option-list' : null};
const props = {modelValue: '', multiple: false};
const select = (pagination) => ({
  __vue__: {$props: props}, parentElement: {closest: () => null},
  matches: selector => selector === '.el-select', getClientRects: () => [1],
  closest: selector => selector === '.el-pagination' && pagination ? pager : selector === '.el-form-item' && !pagination ? form : null,
  querySelector: selector => selector.includes('input') ? input : null
});
const items = [
  {textContent: 'Choice', __vue__: {value: 5}, getAttribute: () => null, getClientRects: () => [1],
    matches: () => false, click: () => props.modelValue.push(5)},
  {textContent: 'Disabled', __vue__: {value: 9}, getAttribute: () => null, getClientRects: () => [1],
    matches: selector => selector.includes('.is-disabled')}
];
const app = {querySelectorAll: () => [select(false), select(true)]};
const list = {getClientRects: () => opened ? [1] : [], querySelectorAll: () => items};
global.document = {readyState: 'complete', querySelector: () => app, getElementById: () => list, querySelectorAll: () => [list]};
const inventory = inspect({action: 'inventory'});
const wrong = inspect({action: 'open', position: 1, expected: {...inventory[0], label: 'Other'}});
const paginator = inspect({action: 'open', position: 2, expected: inventory[1]});
const read = inspect({action: 'open', position: 1, expected: inventory[0]});
const choices = inspect({action: 'options', position: 1});
const closed = inspect({action: 'close', position: 1});
const unchanged = JSON.stringify(inventory) === JSON.stringify(inspect({action: 'inventory'}));
props.multiple = true;
props.modelValue = [5];
const [multi] = inspect({action: 'inventory'});
const stale = inspect({action: 'open', position: 1, expected: {...multi, nativeValue: []}});
const multiOpened = inspect({action: 'open', position: 1, expected: JSON.parse(JSON.stringify(multi))});
const multiChoices = inspect({action: 'options', position: 1});
const canChoose = inspect({action: 'choose', position: 1, expected: multi, choice: choices[0]});
const canAddToExisting = inspect({action: 'choose', position: 1, expected: multi, choice: choices[0], allowMultiple: true});
props.modelValue = [];
const [blank] = inspect({action: 'inventory'});
const selected = inspect({action: 'choose', position: 1, expected: blank, choice: choices[0], allowMultiple: true});
const multiClosed = inspect({action: 'close', position: 1});
console.log(JSON.stringify({inventory, wrong, paginator, read, choices, closed, clicks, unchanged,
  multi, stale, multiOpened, multiChoices, canChoose, canAddToExisting, selected, multiClosed, current: props.modelValue}));
""")
        self.assertFalse(reply["wrong"])
        self.assertFalse(reply["paginator"])
        self.assertTrue(reply["read"] and reply["closed"] and reply["unchanged"])
        self.assertEqual(reply["clicks"], 4)
        self.assertEqual([choice["value"] for choice in reply["choices"]], [5, 9])
        self.assertEqual([choice["disabled"] for choice in reply["choices"]], [False, True])
        self.assertTrue(reply["multi"]["multiple"] and reply["multiOpened"] and reply["multiClosed"])
        self.assertFalse(reply["stale"] or reply["canChoose"] or reply["canAddToExisting"])
        self.assertTrue(reply["selected"])
        self.assertEqual(reply["multi"]["nativeValue"], reply["current"])
        self.assertEqual(reply["multiChoices"], reply["choices"])

    def test_filter_survey_reads_vue3_teleported_options_without_dom_component_pointers(self):
        reply = self.run_js(f"const inspect = ({self.filter_controls.read_text()});\n" + r"""
global.getComputedStyle = () => ({visibility: 'visible'});
const visible = () => [1];
const props = {modelValue: '', multiple: false};
const input = {value: '', matches: () => false, getAttribute: () => 'native-options'};
const control = {parentElement: {closest: () => null}, matches: pattern => pattern === '.el-select',
  getClientRects: visible, closest: () => null, querySelector: selector => selector.includes('input') ? input : null};
const item = {textContent: 'Synthetic option', getClientRects: visible, getAttribute: () => null,
  matches: () => false, click() { props.modelValue = 5; }};
const option = {el: item, component: {type: {name: 'ElOption'}, props: {value: 5}}};
const picker = {el: control, component: {type: {name: 'ElSelect'}, props,
  subTree: {children: [{type: {__isTeleport: true}, children: [option]}]}}};
const app = {_vnode: {component: {subTree: picker}}, querySelectorAll: () => [control]};
const list = {getClientRects: visible, querySelectorAll: () => [item]};
global.document = {readyState: 'complete', querySelector: () => app, getElementById: () => list};
const [field] = inspect({action: 'inventory'});
const [choice] = inspect({action: 'options', position: 1});
const chosen = inspect({action: 'choose', position: 1, expected: field, choice});
console.log(JSON.stringify({field, choice, chosen, current: inspect({action: 'inventory'})[0].nativeValue}));
""")
        self.assertTrue(reply["field"]["modelBound"])
        self.assertEqual(reply["choice"]["value"], 5)
        self.assertTrue(reply["chosen"])
        self.assertEqual(reply["current"], 5)

    def test_vue2_filter_reads_its_native_popper_among_multiple_visible_menus(self):
        reply = self.run_js(f"const inspect = ({self.filter_controls.read_text()});\n" + r"""
global.getComputedStyle = () => ({visibility: 'visible'});
const visible = () => [1];
let ariaTarget = null;
function dropdown(label, value) {
  const item = {textContent: label, __vue__: {value}, getClientRects: visible, getAttribute: () => null,
    matches: () => false};
  return {getClientRects: visible, matches: selector => selector === '.el-select-dropdown',
    querySelectorAll: () => [item], contains: element => element === item};
}
const owned = dropdown('Province', 1), unrelated = dropdown('Other', 2);
const input = {value: '', matches: () => false, getAttribute: name => name === 'aria-expanded' ? 'false' : 'popover'};
const control = {parentElement: {closest: () => null}, matches: selector => selector === '.el-select',
  getClientRects: visible, closest: () => null, querySelector: selector => selector.includes('input') ? input : null,
  click() { this.__vue__.visible = !this.__vue__.visible; }};
control.__vue__ = {$el: control, visible: false, $options: {name: 'ElSelect'},
  $props: {value: ''}, $refs: {popper: {$el: owned}}};
const app = {querySelectorAll: () => [control]};
global.document = {readyState: 'complete', querySelector: () => app, getElementById: () => ariaTarget,
  querySelectorAll: () => [owned, unrelated]};
const [field] = inspect({action: 'inventory'});
const opened = inspect({action: 'open', position: 1, expected: field});
const options = () => inspect({action: 'options', position: 1});
const bound = options();
ariaTarget = unrelated;
const conflicting = options();
ariaTarget = null;
const closed = inspect({action: 'close', position: 1});
const alreadyClosed = inspect({action: 'close', position: 1});
console.log(JSON.stringify({opened, bound, conflicting, closed, alreadyClosed, finalOptions: options()}));
""")
        self.assertTrue(reply["opened"] and reply["closed"] and reply["alreadyClosed"])
        self.assertEqual([choice["value"] for choice in reply["bound"]], [1])
        self.assertIsNone(reply["conflicting"])
        self.assertIsNone(reply["finalOptions"])

    def test_collapsed_tree_resolves_child_nodes_added_after_expansion(self):
        reply = self.run_js(f"const menu = ({MENU_JS});\n" + r"""
global.getComputedStyle = () => ({visibility: 'visible'});
const category = {id: 'category', label: 'Section', children: []};
const leaf = {id: 'leaf', label: 'Report'};
const rootNode = {level: 1, data: category, expanded: false, childNodes: [], expand() {
  this.expanded = true;
  this.childNodes.push(leafNode);
}};
const leafNode = {data: leaf, parent: rootNode};
let rendered = false, clicks = 0, scrolls = 0;
const content = {getClientRects: () => [1], closest: () => null, querySelector: () => null,
  click: () => clicks++, scrollIntoView: () => scrolls++};
const entry = {__vue__: {node: leafNode}, querySelector: () => content};
const tree = {getClientRects: () => [1], querySelectorAll: () => rendered ? [entry] : [],
  __vue__: {store: {root: {childNodes: [rootNode]}}, getNode: () => undefined}};
global.document = {querySelectorAll: () => [tree]};
async function run() {
  const path = ['Section', 'Report'];
  const first = await menu({path, action: 'read'});
  const expanded = await menu({path: ['Section'], action: 'expand'});
  const pending = await menu({path, action: 'prepare-click'});
  rendered = true;
  const ready = await menu({path, action: 'prepare-click'});
  const wrong = await menu({path, action: 'click-only', expectedId: 'other-leaf'});
  const selected = await menu({path, action: 'click-only', expectedId: ready.id});
  console.log(JSON.stringify({first, expanded, pending, ready, wrong, selected, clicks, scrolls}));
}
run().catch(error => { console.error(error); process.exitCode = 1; });
""")
        self.assertEqual(reply["first"]["count"], 0)
        self.assertTrue(reply["expanded"]["expanded"])
        self.assertEqual(reply["pending"]["click_reason"], "target_not_rendered")
        self.assertTrue(reply["ready"]["prepared"])
        self.assertFalse(reply["wrong"]["clicked"])
        self.assertTrue(reply["selected"]["clicked"])
        self.assertEqual((reply["clicks"], reply["scrolls"]), (1, 1))

    def test_duplicate_element_keys_resolve_by_the_live_parent_chain(self):
        reply = self.run_js(f"const menu = ({MENU_JS});\n" + r"""
global.getComputedStyle = () => ({visibility: 'visible'});
const leaf = {data: {name: 'Report', id: 'direct'}};
const nested = {data: {name: 'Report', id: 'nested'}};
const group = {data: {name: 'Group', id: 'group'}, childNodes: [nested]};
const section = {data: {name: 'Section', id: 'section'}, childNodes: [leaf, group]};
let clicked = null;
const entry = node => ({__vue__: {node}, querySelector: () => ({
  getClientRects: () => [1], closest: () => null, querySelector: () => null, click: () => { clicked = node.data.id; }
})});
const tree = {getClientRects: () => [1], querySelectorAll: () => [entry(leaf), entry(nested)],
  __vue__: {props: {label: 'name'}, store: {root: {childNodes: [section]}}, getNode: () => nested,
    getCurrentNode: () => nested.data}};
global.document = {querySelectorAll: () => [tree]};
async function run() {
  const path = ['Section', 'Report'];
  const direct = await menu({path, action: 'read'});
  const grouped = await menu({path: ['Section', 'Group', 'Report'], action: 'read'});
  const click = await menu({path, action: 'click-only', expectedId: direct.id});
  console.log(JSON.stringify({direct, grouped, click, clicked}));
}
run().catch(error => { console.error(error); process.exitCode = 1; });
""")
        self.assertEqual(reply["direct"], {"count": 1, "id": "direct", "selected": False})
        self.assertEqual(reply["grouped"], {"count": 1, "id": "nested", "selected": True})
        self.assertTrue(reply["click"]["clicked"])
        self.assertEqual(reply["clicked"], "direct")

    def test_member_cold_start_and_switch_require_current_scope(self):
        source = self.binder.read_text()
        reply = self.run_js(f"const bind = ({source}\n);\n" + r"""
global.location = {origin: 'https://pmos.jl.sgcc.com.cn'};
global.getComputedStyle = () => ({visibility: 'visible'});
const box = {getClientRects: () => [1]};
const args = {dataset: 'JL594', title: 'Fixture A', component: 'marketShowQueryZHC', maxPageSize: 20};
let selected = {label: args.title, infoCode: 'fixture-a', guid: 'leaf-a'}, calls = [];
const view = {$el: box, $options: {name: args.component}, viewId: selected.guid, infoCode: selected.infoCode,
  queryParam: {data: {memberType: '', menuId: selected.guid}, pageInfo: {}}, pageObj: {},
  handleSize(size) { this.pageObj.pageSize = size; this.queryData(); },
  queryData() { calls.push([this.queryParam.data.memberType, this.pageObj.pageNum, this.pageObj.pageSize]); }};
const aside = {$options: {name: 'chAside'}, viewName: args.component, viewCode: view.infoCode};
const root = {$children: [view, aside]}, app = {__vue__: root};
const tree = {...box, __vue__: {getCurrentNode: () => selected}};
global.document = {querySelector: () => app, querySelectorAll: () => [tree]};
const write = value => view.fatherCode = view.queryParam.data.memberType = value;
const inspect = (wanted, type, initializing = true) => bind({...wanted, navigationMember: true,
  memberInitializing: initializing, memberType: type});
async function run() {
  const cold = await inspect(args, null);
  const configArrivedBeforeModel = await inspect(args, '10');
  write('10');
  const modelArrivedBeforeTabs = await inspect(args, null);
  const ready = await inspect(args, '10');
  await bind(args);
  await root.__pmosJilinQuery('2026-11-25', 1, 20);
  const warm = await inspect(args, null, false);
  view.pageObj.pageSizes = [500, 20, 200];
  const proof = {...args, memberProofPageSize: 500, maxPageSize: 500};
  await bind(proof);
  await root.__pmosJilinQuery('2026-11-25', 1, 500);
  view.pageObj.pageSizes = [20, 200];
  const missingProofSize = await Promise.resolve().then(() => root.__pmosJilinQuery('2026-11-25', 1, 500))
    .catch(error => error.message);
  view.pageObj.pageSizes = [500, 20, 200];
  view.total = 418;
  view.resultValue = [{synthetic: 'previous-member'}];
  const next = {...args, dataset: 'JL595', title: 'Fixture B'};
  selected = {label: next.title, guid: 'leaf-b', infoCode: 'fixture-b'};
  const staleSelection = await inspect(next, '30');
  view.viewId = view.queryParam.data.menuId = selected.guid;
  aside.viewCode = view.infoCode = selected.infoCode;
  const oldType = await inspect(next, '30');
  write('30');
  const switched = await inspect(next, '30');
  const stalePager = await inspect({...next, memberReadPager: true}, '30');
  await bind(next);
  await root.__pmosJilinQuery('2026-11-25', 2, 20);
  view.total = 166;
  view.resultValue = [{synthetic: 'selected-member'}];
  const pager = await inspect({...next, memberReadPager: true}, '30');
  const onePage = {...next, memberOnePage: {size: 200, total: 166}};
  await bind(onePage);
  await root.__pmosJilinQuery('2026-11-25', 1, 20);
  view.pageObj.pageSizes = [500, 20];
  let refused = false;
  await bind(onePage);
  try { await root.__pmosJilinQuery('2026-11-25', 1, 20); }
  catch (error) { refused = error.message === 'jilin_native_page_size_unlisted'; }
  console.log(JSON.stringify({cold, configArrivedBeforeModel, modelArrivedBeforeTabs, ready, warm,
    missingProofSize, staleSelection, oldType, switched, stalePager, pager, refused, calls}));
}
run().catch(error => { console.error(error); process.exitCode = 1; });
""")
        self.assertEqual(reply, {"cold": False, "configArrivedBeforeModel": False, "modelArrivedBeforeTabs": False,
                                 "ready": True, "warm": True, "staleSelection": False, "oldType": False,
                                 "missingProofSize": "jilin_native_page_size_unlisted",
                                 "switched": True, "stalePager": {"pager": {"sizes": [20, 200, 500], "total": None}},
                                 "pager": {"pager": {"sizes": [20, 200, 500], "total": 166}},
                                 "refused": True, "calls": [["10", 1, 20], ["10", 1, 500], ["30", 2, 20], ["30", 1, 200]]})

    def test_settlement_first_page_requires_both_dates_before_one_native_query(self):
        reply = self.run_js(f"const bind = ({self.binder.read_text()}\n);\n" + r"""
const route = '/fixture/report';
global.location = {origin: 'https://pmos.jl.sgcc.com.cn', hash: '#' + route};
const period = '2026-10-01', labels = ['开始日期', '结束日期'];
const inputs = labels.map(placeholder => ({placeholder, value: period, getClientRects: () => [1]}));
let clicks = 0;
const button = {getClientRects: () => [1], innerText: '查询', click: () => clicks++};
const root = {}, app = {__vue__: root, querySelectorAll: selector =>
  selector === 'input' ? inputs : selector === 'button' ? [button] : []};
global.document = {querySelector: () => app, querySelectorAll: selector => app.querySelectorAll(selector)};
async function run() {
  await bind({dataset: 'JL558', route, periodKind: 'day', maxPageSize: 20, dateLabels: labels, dateInputCount: 2});
  inputs[1].value = '2026-10-02';
  const stale = await root.__pmosJilinQuery(period, 1, 20).catch(error => error.message);
  inputs[1].value = period;
  const unsupportedPage = await root.__pmosJilinQuery(period, 2, 20).catch(error => error.message);
  const ready = await root.__pmosJilinQuery(period, 1, 20);
  console.log(JSON.stringify({stale, unsupportedPage, ready, clicks}));
}
run().catch(error => { console.error(error); process.exitCode = 1; });
""")
        self.assertEqual(reply, {"stale": "jilin_native_date_model_changed", "unsupportedPage": "jilin_unique_pager_required",
                                 "ready": True, "clicks": 1})

    def test_registration_notice_list_uses_only_its_own_ready_native_controls(self):
        reply = self.run_js(f"const inspect = ({VIEW_JS});\n" + r"""
const route = '/pxf-service-omarketservice/publicInfo';
global.location = {pathname: '/pxf-service-omarketservice/', hash: '#' + route};
global.getComputedStyle = () => ({visibility: 'visible'});
const visible = {getClientRects: () => [1]};
let clicks = 0;
const button = {...visible, innerText: '查 询', click: () => clicks++};
const pager = {...visible, innerText: '共 286 条'};
const model = {type: {name: 'ElPagination'}, props: {pageSize: 6}};
const vnode = {component: model, el: pager};
let buttons = [button], loading = false;
const app = {__vue_app__: {}, _vnode: {children: [vnode]}, querySelectorAll(selector) {
  if (selector === 'button') return buttons;
  if (selector === '.el-pagination') return [pager];
  if (selector.startsWith('.el-loading-mask') && loading) return [visible];
  return [];
}};
global.document = {readyState: 'complete', querySelector: () => app};
const binding = {dataset: 'JL320', route, periodKind: 'snapshot'};
const readiness = (args = binding) => inspect({binding: args, paginated: true,
  desired: {page: 1, size: 6}, action: 'inspect'});
async function run() {
  const ready = await readiness();
  const otherReport = await readiness({...binding, dataset: 'JL228'});
  location.hash = '#/other';
  const otherRoute = await readiness();
  location.hash = '#' + route;
  buttons.push({...button});
  const duplicate = await readiness();
  buttons.pop();
  button.getAttribute = () => 'true';
  const disabled = await readiness();
  delete button.getAttribute;
  loading = true;
  const pending = await readiness();
  loading = false;
  model.props.pageSize = undefined;
  const unboundPager = await readiness();
  const disclosureRoute = '/pxf-settlement-outnetpub/InformationDisclosureRouter/temporaryInformation';
  location.pathname = '/pxf-settlement-outnetpub/';
  location.hash = '#' + disclosureRoute;
  const disclosure = {route: disclosureRoute, periodKind: 'snapshot'};
  model.props.pageSize = 20;
  const direct = await readiness({...disclosure, dataset: 'JL227'});
  const nested = await readiness({...disclosure, dataset: 'JL307'});
  const unrelated = await readiness({...disclosure, dataset: 'JL320'});
  console.log(JSON.stringify({ready: ready.pageSize, otherReport, otherRoute, duplicate, disabled, pending,
    unboundPager, direct: direct.pageSize, nested: nested.pageSize, unrelated, clicks}));
}
run().catch(error => { console.error(error); process.exitCode = 1; });
""")
        self.assertEqual(reply, {"ready": 6, "otherReport": {"reason": "report_result_not_rendered"},
            "otherRoute": {"reason": "report_result_not_rendered"}, "duplicate": {"reason": "query_button_not_ready"},
            "disabled": {"reason": "query_button_not_ready"}, "pending": {"reason": "report_loading"},
            "unboundPager": {"reason": "pager_model_not_ready"}, "direct": 20, "nested": 20,
            "unrelated": {"reason": "report_result_not_rendered"}, "clicks": 0})
