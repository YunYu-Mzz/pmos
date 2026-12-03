"""Read the selected Jilin publication table after its native query finishes."""
from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from functools import lru_cache
from urllib.parse import urlsplit

from .. import paging
from ..adapters.jilin import decode, display_equal, format_publication_date
from ..faults import Fault


RENDER_REFUSALS = frozenset({
    'not_main_frame', 'report_missing', 'selected_menu_mismatch', 'selected_report_mismatch',
    'result_still_loading', 'unexpected_visible_date_control', 'visible_table_not_unique', 'table_columns_unproved',
    'rendered_empty_unproved', 'rendered_total_unproved', 'rendered_pagination_unproved',
    'rendered_page_mismatch', 'rendered_page_size_mismatch', 'render_baseline_missing', 'render_not_updated',
})


_RENDER = r"""async ({action, path, binding, leaf, click_id}) => {
  const key = Symbol.for('pmos.jilin.leaf.render');
  const previous = window[key];
  const stop = state => {
    if (!state) return;
    state.observer.disconnect();
    clearTimeout(state.timer);
    if (window[key] === state) delete window[key];
  };
  if (action === 'clear') {
    if (previous?.token === click_id) stop(previous);
    return true;
  }
  const fail = reason => ({reason});
  if (window !== window.top) return fail('not_main_frame');
  const visible = node => node?.getClientRects().length &&
    !['hidden', 'collapse'].includes(getComputedStyle(node).visibility);
  const shown = (root, css) => [...root.querySelectorAll(css)].filter(visible);
  const text = node => (node.innerText || '').trim().replace(/\s+/gu, ' ');
  const app = document.querySelector('#app');
  if (!app?.__vue__) return fail('report_missing');
  const model = () => {
    const views = [], asides = [], all = [], seen = new Set();
    const walk = vm => {
      if (!vm || seen.has(vm)) return;
      seen.add(vm);
      all.push(vm);
      const name = vm.$options?.name;
      if (name === binding.component && visible(vm.$el)) views.push(vm);
      if (name === 'chAside') asides.push(vm);
      (vm.$children || []).forEach(walk);
    };
    walk(app.__vue__);
    return {views, asides, all};
  };
  const resultSelector = '.el-table__body-wrapper tbody, .el-table__body-wrapper tr, .el-pagination__total';
  if (action === 'arm') {
    stop(previous);
    const {views} = model();
    const state = {token: click_id, app, views: new Map(views.map(view => [view, view.resultValue])), changed: new Set()};
    const changed = node => {
      const element = node?.nodeType === 1 ? node : node?.parentElement;
      if (!element) return;
      for (const view of state.views.keys()) {
        if (view.$el.contains(element) && (element.closest(resultSelector) || element.querySelector(resultSelector)))
          state.changed.add(view);
      }
    };
    state.observer = new MutationObserver(records => {
      for (const item of records) {
        // A spinner, query controls or active-page changes are not row renders.
        if (item.type === 'characterData' || item.target.closest?.(resultSelector)) changed(item.target);
        for (const node of item.addedNodes) changed(node);
      }
    });
    state.observer.observe(app, {subtree: true, childList: true, characterData: true});
    state.timer = setTimeout(() => stop(state), 90000);
    window[key] = state;
    return true;
  }
  if (typeof app.__vue__.$nextTick === 'function') await new Promise(resolve => app.__vue__.$nextTick(resolve));
  const menu = await (__PMOS_MENU__)({path, action: 'read'});
  if (menu.count !== 1 || menu.selected !== true || menu.id !== leaf) return fail('selected_menu_mismatch');
  const {views, asides, all} = model();
  const [view] = views;
  if (views.length !== 1 || asides.length !== 1 || asides[0].viewName !== binding.component ||
      !view.infoCode || asides[0].viewCode !== view.infoCode || !view.viewId ||
      view.queryParam?.data?.menuId !== view.viewId) return fail('selected_report_mismatch');
  const selected = shown(app, '.el-tree').map(element => element.__vue__?.getCurrentNode?.())
    .map(raw => raw?.currentNode || raw)
    .filter(node => node && (node.label || node.name) === binding.title && node.guid === view.viewId &&
      (!node.infoCode || node.infoCode === view.infoCode));
  if (selected.length !== 1) return fail('selected_menu_mismatch');
  const root = view.$el;
  if (document.readyState !== 'complete' || root.matches('[aria-busy=true]') ||
      shown(root, '.el-loading-mask,[aria-busy=true]').length)
    return fail('result_still_loading');
  if (shown(root, '.el-date-editor,input[type="date"],input[type="month"]').length)
    return fail('unexpected_visible_date_control');
  const tables = shown(root, '.el-table,table').filter(e => !(e.tagName === 'TABLE' && e.closest('.el-table')));
  if (root.matches('.el-table,table') && visible(root)) tables.unshift(root);
  if (tables.length !== 1) return fail('visible_table_not_unique');
  const [table] = tables;
  const wrappers = shown(table, '.el-table__body-wrapper');
  if (wrappers.length > 1) return fail('visible_table_not_unique');
  const body = wrappers[0] || table;
  const headers = shown(table, 'thead th').filter(e => !e.closest('.el-table__fixed,.el-table__fixed-right'));
  if (!headers.length || headers.length > 32) return fail('table_columns_unproved');
  const heading = headers.map(text);
  const mapped = ['标题', '更新时间'].map(name => heading.indexOf(name));
  if (mapped.some((column, i) => column < 0 || column !== heading.lastIndexOf(['标题', '更新时间'][i])))
    return fail('table_columns_unproved');
  const rows = shown(body, 'tbody tr').filter(e => !e.closest('.el-table__fixed,.el-table__fixed-right'));
  const cells = row => {
    const shownCells = [...row.querySelectorAll(':scope > td')];
    return mapped.map(index => shownCells[index] && visible(shownCells[index]) ? text(shownCells[index]) : null);
  };
  if (!rows.length && !shown(table, '.el-table__empty-block,.el-empty,[data-observe-empty]')
      .some(node => /暂无|无数据|没有|empty|no data/i.test(text(node)))) return fail('rendered_empty_unproved');
  const pagers = shown(root, '.el-pagination');
  const totalMatch = pagers.length === 1 ? [...text(pagers[0]).matchAll(/共\s*([\d,]+)\s*条/gu)] : [];
  const nativeTotal = view.total;
  const total = totalMatch.length === 1 ? Number(totalMatch[0][1].replace(/,/g, '')) :
    (pagers.length === 0 && nativeTotal === 0 && rows.length === 0 ? 0 : null);
  if (!Number.isSafeInteger(total) || total < 0 || nativeTotal !== total) return fail('rendered_total_unproved');
  const page = view.queryParam?.pageInfo?.pageNum;
  const size = view.queryParam?.pageInfo?.pageSize;
  const valid = (n, max = Number.MAX_SAFE_INTEGER) => Number.isSafeInteger(n) && n >= 1 && n <= max;
  if (!valid(page) || !valid(size, 1000)) return fail('rendered_pagination_unproved');
  if (pagers.length === 1) {
    const active = shown(pagers[0], '.el-pager .number.is-active,.el-pager .number.active,[aria-current="page"]');
    const pagerVM = all.filter(vm => vm.$options?.name === 'ElPagination' && vm.$el === pagers[0]);
    if (active.length > 1 || (active.length === 1 && text(active[0]) !== String(page)) || pagerVM.length > 1)
      return fail('rendered_page_mismatch');
    const [pager] = pagerVM;
    if (pager) {
      const current = pager.internalCurrentPage ?? pager.currentPage;
      const pageSize = pager.internalPageSize ?? pager.pageSize;
      if (valid(current) && current !== page) return fail('rendered_page_mismatch');
      if (valid(pageSize, 1000) && pageSize !== size) return fail('rendered_page_size_mismatch');
    }
    const shownSize = [...text(pagers[0]).matchAll(/(\d+)\s*条\s*\/\s*页/gu)];
    if (shownSize.length > 1 || (shownSize.length === 1 && Number(shownSize[0][1]) !== size))
      return fail('rendered_page_size_mismatch');
  }
  const state = window[key];
  if (click_id && (state?.token !== click_id || state.app !== app)) return fail('render_baseline_missing');
  if (click_id && state.views.has(view) && state.views.get(view) === view.resultValue && !state.changed.has(view))
    return fail('render_not_updated');
  return {total, rows: rows.length, page, size, first: rows.length ? cells(rows[0]) : null,
    last: rows.length ? cells(rows[rows.length - 1]) : null};
}"""


@lru_cache(maxsize=1)
def render_script():
    from .jilin_navigation import MENU_JS
    return _RENDER.replace('__PMOS_MENU__', MENU_JS)


def _argument(request, action, click_id, menu_id=None):
    plan = request['_jilin_navigation']
    return {'action': action, 'path': plan['path'], 'binding': plan['binding'],
            'click_id': click_id, 'leaf': menu_id}


async def arm_leaf_render(frame, request, click_id, *, timeout=0.75):
    """Record a temporary page-local baseline; no query or page change."""
    if not click_id:
        return False
    async with asyncio.timeout(timeout):
        return await frame.evaluate(render_script(), _argument(request, 'arm', click_id)) is True


def _response(body, pagination, requested, contract):
    try:
        value = json.loads(body, parse_float=Decimal)
    except (ValueError, UnicodeError):
        return 'response_json_invalid', None
    records_path, total_path = pagination.get('records', 'data.list'), pagination.get('total', 'data.total')
    total = paging.get_path(value, total_path)
    if type(total) is not int or total < 0:
        return 'response_total_missing_or_invalid', None
    parent, _, field = records_path.rpartition('.')
    data = paging.get_path(value, parent) if parent else value
    if not isinstance(data, dict) or field not in data:
        return 'response_records_missing_or_invalid', None
    rows = data[field]
    if rows is None and total == 0:
        rows = []
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        return 'response_records_missing_or_invalid', None
    page = data.get('current' if field == 'records' else 'pageNum')
    size = data.get('size' if field == 'records' else 'pageSize')
    if type(page) is not int or page < 1 or type(size) is not int or not 1 <= size <= 1000:
        return 'response_page_metadata_invalid', None
    if page != requested:
        return 'response_page_number_mismatch', None
    pages = max(1, (total + size - 1) // size)
    if page > pages or pages > pagination.get('max_pages', 10000) or len(rows) != min(size, max(0, total - (page - 1) * size)):
        return 'response_page_row_count_mismatch', None
    if contract is not None:
        if contract.get('shape') not in {'publication_page', 'pagehelper_page', 'mybatis_page'}:
            return 'response_contract_shape_invalid', None
        try:
            checked = decode(body, {k: v for k, v in contract.items() if k != 'source_sha256'} |
                             {'request_page': page, 'request_page_size': size})
        except (Fault, ValueError):
            return 'response_spec_decode_failed', None
        rows = checked.rows
    return None, (page, size, total, rows)


def _render_mismatch(shown, page, size, total, rows):
    if not isinstance(shown, dict):
        return 'render_unavailable'
    if reason := shown.get('reason'):
        return reason if type(reason) is str and reason in RENDER_REFUSALS else 'render_unavailable'
    for key, value, reason in (('total', total, 'rendered_total_mismatch'), ('rows', len(rows), 'rendered_row_count_mismatch'),
                               ('page', page, 'rendered_page_mismatch'), ('size', size, 'rendered_page_size_mismatch')):
        if type(shown.get(key)) is not int or shown[key] != value:
            return reason
    if not rows:
        return None
    for key, raw in (('first', rows[0]), ('last', rows[-1])):
        cells = shown.get(key)
        if not isinstance(cells, list) or len(cells) != 2 or any(type(cell) is not str for cell in cells):
            return f'rendered_{key}_row_mismatch'
        if not isinstance(raw.get('title'), str) or not raw['title'].strip() or 'operateDate' not in raw:
            return 'response_visible_fields_invalid'
        try:
            date = format_publication_date(raw['operateDate'])
        except Fault:
            return 'response_visible_fields_invalid'
        if ' '.join(raw['title'].split()) != ' '.join(cells[0].split()) or not display_equal(date, cells[1]):
            return f'rendered_{key}_row_mismatch'
    return None


async def verify_leaf_reply(frame, request, menu_id, body, *, timeout, click_id=None, pagination=None,
                            expected_page=None, contract=None, origin=None, sleep=asyncio.sleep):
    """Wait for a stable, newly rendered bound table. Return only counts and reasons."""
    from .jilin_navigation import COMPREHENSIVE, same_route

    def frame_ok():
        return (not frame.is_detached() and frame == frame.page.main_frame
                and same_route(frame.url, COMPREHENSIVE, origin))

    def report(reason, page=None, size=None, total=None, rows=None):
        return {'ok': reason is None, 'reason': reason, 'page_number': page, 'page_size': size,
                'reported_total': total, 'records': rows}

    if origin is None:
        parsed = urlsplit(frame.url)
        origin = f'{parsed.scheme}://{parsed.netloc}'
    requested = expected_page if expected_page is not None else request['args'][1]
    try:
        if not frame_ok():
            return report('frame_changed')
        reason, reply = _response(body, pagination or {}, requested, contract)
        if reason:
            return report(reason)
        page, size, total, rows = reply
        prior_match = False
        reason = 'render_unavailable'
        try:
            async with asyncio.timeout(timeout):
                while frame_ok():
                    shown = await frame.evaluate(render_script(), _argument(request, 'read', click_id, menu_id))
                    if not frame_ok():
                        reason = 'frame_changed'
                        break
                    reason = _render_mismatch(shown, page, size, total, rows)
                    if reason is None and prior_match:
                        return report(None, page, size, total, len(rows))
                    prior_match = reason is None
                    await sleep(0.1)
                if not frame_ok():
                    reason = 'frame_changed'
        except TimeoutError:
            pass
        except Exception:
            reason = 'render_evaluate_failed' if frame_ok() else 'frame_changed'
        return report(reason or 'render_unstable', page, size, total, len(rows))
    finally:
        if click_id and frame_ok():
            try:
                async with asyncio.timeout(0.5):
                    await frame.evaluate(render_script(), _argument(request, 'clear', click_id))
            except Exception:
                pass
