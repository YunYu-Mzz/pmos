"""Synthetic Jilin publication responses and an offline DOM-shaped Node fixture."""
import json
import shutil
import subprocess
import unittest

from pmos.browser.jilin_leaf_verify import arm_leaf_render, render_script, verify_leaf_reply
from pmos.browser.jilin_navigation import COMPREHENSIVE


REQUEST = {'_jilin_navigation': {'path': ['栏目', '合成报表'],
                                'binding': {'component': 'operationOrganizationQuery', 'title': '合成报表'}},
           'args': ['2026-01-01', 1, 20]}
MENU = 'fixture-leaf'
CLICK = 'fixture-click'
STAMP = 1704124800000  # 2024-01-02 in Asia/Shanghai
ROWS = [{'title': '首条  合成信息', 'operateDate': STAMP}, {'title': '末条合成信息', 'operateDate': STAMP}]
SUCCESS = {'page': 1, 'size': 2, 'total': 3, 'rows': 2,
           'first': ['首条 合成信息', '2024-01-02'], 'last': ['末条合成信息', '2024-01-02']}
CONTRACT = {'kind': 'json', 'shape': 'publication_page', 'required_row_fields': ['title', 'operateDate'],
            'allow_zero_reported_pages': True, 'allow_null_empty_list': True}


def reply(rows=ROWS, total=3, size=2, page=1):
    return json.dumps({'status': 0, 'data': {'pageNum': page, 'pageSize': size, 'total': total, 'list': rows}},
                      ensure_ascii=False).encode()


class Frame:
    def __init__(self, *answers):
        self.page, self.main_frame = self, self
        self.url = 'https://fixture.invalid' + COMPREHENSIVE
        self.answers = list(answers)
        self.queries = []

    def is_detached(self):
        return False

    async def evaluate(self, script, arguments):
        action = arguments['action']
        self.queries.append((action, arguments['click_id']))
        if action in ('arm', 'clear'):
            return True
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]


class JilinLeafReplyTests(unittest.IsolatedAsyncioTestCase):
    async def verify(self, frame, body=None, **kwargs):
        return await verify_leaf_reply(frame, REQUEST, MENU, reply() if body is None else body, click_id=CLICK,
                                       contract=CONTRACT, timeout=kwargs.pop('timeout', 0.25), **kwargs)

    async def test_waits_for_post_reply_render_and_uses_actual_size_for_a_multi_page_result(self):
        frame = Frame({'reason': 'render_not_updated'}, SUCCESS, SUCCESS)
        self.assertTrue(await arm_leaf_render(frame, REQUEST, CLICK))
        self.assertEqual(await self.verify(frame), {'ok': True, 'reason': None, 'page_number': 1, 'page_size': 2,
                                                    'reported_total': 3, 'records': 2})
        self.assertEqual(frame.queries, [(action, CLICK) for action in ('arm', 'read', 'read', 'read', 'clear')])

    async def test_stale_wrong_total_count_first_last_menu_and_page_are_not_accepted(self):
        mismatches = (
            ({'reason': 'render_not_updated'}, 'render_not_updated'),
            ({'reason': 'selected_menu_mismatch'}, 'selected_menu_mismatch'),
            ({**SUCCESS, 'total': 2}, 'rendered_total_mismatch'),
            ({**SUCCESS, 'rows': 1}, 'rendered_row_count_mismatch'),
            ({**SUCCESS, 'page': 2}, 'rendered_page_mismatch'),
            ({**SUCCESS, 'size': 20}, 'rendered_page_size_mismatch'),
            ({**SUCCESS, 'first': ['其他信息', '2024-01-02']}, 'rendered_first_row_mismatch'),
            ({**SUCCESS, 'last': ['末条合成信息', '2024-01-01']}, 'rendered_last_row_mismatch'),
            ({'reason': 'fixture-confidential-text'}, 'render_unavailable'),
        )
        for value, expected in mismatches:
            with self.subTest(reason=expected):
                result = await self.verify(Frame(value), timeout=0.01)
                self.assertEqual((result['ok'], result['reason']), (False, expected))

    async def test_empty_is_verified_with_page_size_and_pagination_can_advance(self):
        empty = Frame({'page': 1, 'size': 20, 'total': 0, 'rows': 0})
        result = await self.verify(empty, reply(None, total=0, size=20))
        self.assertEqual((result['ok'], result['page_size'], result['reported_total'], result['records']),
                         (True, 20, 0, 0))
        last = Frame({**SUCCESS, 'page': 2, 'rows': 1, 'first': SUCCESS['last']})
        result = await self.verify(last, reply(ROWS[1:], page=2), expected_page=2)
        self.assertEqual((result['ok'], result['page_number'], result['records']), (True, 2, 1))

    async def test_refuses_missing_total_and_wrong_response_page_without_probing_table(self):
        for body, reason in ((b'{"status":0,"data":{"list":[]}}', 'response_total_missing_or_invalid'),
                             (reply(ROWS[1:], page=2), 'response_page_number_mismatch')):
            frame = Frame()
            result = await self.verify(frame, body)
            self.assertEqual((result['ok'], result['reason']), (False, reason))
            self.assertEqual(frame.queries, [('clear', CLICK)])


FAKE_SITE_JS = r"""
global.window = global;
global.top = window;
global.getComputedStyle = () => ({visibility: 'visible'});
class Element {
  constructor(text = '', tagName = 'DIV') { this.innerText = text; this.tagName = tagName; this.nodes = {}; }
  getClientRects() { return [1]; }
  querySelectorAll(selector) { return this.nodes[selector] || []; }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
  matches() { return false; }
  closest() { return null; }
  contains(node) { return Object.values(this.nodes).some(nodes => nodes.includes(node)); }
}
global.MutationObserver = class { observe() {} disconnect() {} };
const root = new Element(), tree = new Element(), app = new Element();
const first = new Element(), last = new Element(), table = new Element(), wrapper = new Element();
const pager = new Element('共 3 条 1 前往页'), activePage = new Element('1');
const makeCells = (row, title) => row.nodes[':scope > td'] = [new Element(title), new Element('2024-01-02'), new Element('查看')];
makeCells(first, '首条 合成信息'); makeCells(last, '末条合成信息');
root.nodes['.el-table,table'] = [table]; root.nodes['.el-pagination'] = [pager];
table.nodes['.el-table__body-wrapper'] = [wrapper];
table.nodes['thead th'] = [new Element('标题'), new Element('更新时间'), new Element('')];
wrapper.nodes['tbody tr'] = [first, last];
pager.nodes['.el-pager .number.is-active,.el-pager .number.active,[aria-current="page"]'] = [activePage];
const leaf = {guid: 'fixture-leaf', label: '合成报表', infoCode: 'fixture-code'};
const node = {data: leaf};
tree.__vue__ = {data: [{label: '栏目', children: [leaf]}], getNode: () => node, getCurrentNode: () => leaf};
app.nodes['.el-tree'] = [tree];
global.document = {readyState: 'complete', querySelector: () => app, querySelectorAll: s => app.querySelectorAll(s)};
const view = {$el: root, $options: {name: 'operationOrganizationQuery'}, infoCode: leaf.infoCode,
  viewId: leaf.guid, queryParam: {data: {menuId: leaf.guid}, pageInfo: {pageNum: 1, pageSize: 2,
  pageSizes1: ['2', '20'], pageSizes: [2, 20]}}, total: 3, resultValue: [{}, {}]};
const aside = {$options: {name: 'chAside'}, viewName: view.$options.name, viewCode: leaf.infoCode};
app.__vue__ = {$children: [view, aside], $nextTick: resolve => queueMicrotask(resolve)};
async function main() {
  const args = {path: ['栏目', '合成报表'], binding: {component: view.$options.name, title: leaf.label},
    leaf: leaf.guid, click_id: 'fixture-click'};
  await render({...args, action: 'arm'});
  const stale = await render({...args, action: 'read'});
  view.resultValue = view.resultValue.slice();
  const displayed = await render({...args, action: 'read'});
  const moved = await render({...args, leaf: 'sibling-leaf', action: 'read'});
  root.nodes['.el-date-editor,input[type="date"],input[type="month"]'] = [new Element()];
  const dateControl = await render({...args, action: 'read'});
  delete root.nodes['.el-date-editor,input[type="date"],input[type="month"]'];
  root.nodes['.el-table,table'].push(new Element());
  const ambiguous = await render({...args, action: 'read'});
  await render({...args, action: 'clear'});
  console.log(JSON.stringify({stale, displayed, moved, dateControl, ambiguous}));
}
main().catch(error => { console.error(error); process.exitCode = 1; });
"""


class JilinLeafRenderScriptTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which('node'), 'Node is required for the offline DOM fixture')
    def test_render_checks_active_report_freshness_row_text_and_table_uniqueness(self):
        result = subprocess.run(['node'], input=f'const render = {render_script()};\n{FAKE_SITE_JS}',
                                capture_output=True, text=True, timeout=5, check=True)
        value = json.loads(result.stdout)
        self.assertEqual(value['stale'], {'reason': 'render_not_updated'})
        self.assertEqual(value['displayed'], SUCCESS)
        self.assertEqual(value['moved'], {'reason': 'selected_menu_mismatch'})
        self.assertEqual(value['dateControl'], {'reason': 'unexpected_visible_date_control'})
        self.assertEqual(value['ambiguous'], {'reason': 'visible_table_not_unique'})
