const assert = require('node:assert/strict');
const {createHash, webcrypto} = require('node:crypto');
const {readFileSync} = require('node:fs');
const {runInNewContext} = require('node:vm');

const wrapperScript = JSON.parse(readFileSync(0, 'utf8'));
const sha = value => createHash('sha256').update(value).digest('hex');
const attempts = [];
const forbidden = action => () => { attempts.push(action); throw Error(action); };

function element(localName, attributes = {}, children = []) {
  return {
    localName, nodeType: 1, isConnected: true, children, getClientRects: () => [1],
    contains(candidate) { return this === candidate || children.some(child => child.contains(candidate)); },
    closest(selector) {
      if (selector === 'tr') return localName === 'tr' ? this : this.parent?.closest(selector);
      return null;
    },
    matches: selector => selector === 'a,button,[role="button"],[onclick]' &&
      (localName === 'a' || localName === 'button' || attributes.role === 'button' || 'onclick' in attributes),
    querySelectorAll(selector) {
      if (selector === ':scope > tr.el-table__row') return children.filter(child => child.localName === 'tr');
      return selector === '*' ? children.flatMap(child => [child, ...child.querySelectorAll('*')]) : [];
    },
    hasAttribute: name => Object.hasOwn(attributes, name),
    getAttribute: name => attributes[name] ?? null,
    getAttributeNames: () => Object.keys(attributes),
    click: forbidden('click'),
    dispatchEvent: forbidden('dispatchEvent')
  };
}

async function run() {
  const privateId = 'fixture-private-id';
  const oddId = 'other-reference';
  const extra = 'unreported-query-value';
  const anchor = element('a', {href: `/download/${privateId}?fileId=${privateId}&ticket=${extra}`,
                               'data-file-id': privateId, 'data-label': 'unreported-value'});
  const button = element('button', {'data-file-id': oddId});
  const span = element('span');
  const offOrigin = element('a', {href: `https://external.invalid/download/${privateId}.pdf?文件=${extra}`, target: '_self'});
  const pdf = element('a', {href: `/files/private-filename.pdf?ticket=${extra}`, target: 'private-window',
    download: 'private-download-name'});
  const blob = element('a', {href: 'blob:https://fixture.invalid/private-blob-id'});
  const detail = element('a', {href: `/report#/directory/detail?token=${extra}`, target: '_self'});
  const popup = element('button');
  popup.onclick = () => window.open('private-popup-argument');
  const row = element('tr', {}, [anchor, button, span, offOrigin, pdf, blob, detail, popup]);
  row.children.forEach(child => child.parent = row);
  const body = element('tbody', {}, [row, element('tr')]);
  const bodyWrapper = element('div', {}, [body]);
  bodyWrapper.querySelectorAll = selector => selector === ':scope > table > tbody' ? [body] : [];
  const tableRoot = element('div', {}, [bodyWrapper]);
  const report = element('main', {}, [tableRoot]);
  const menu = 'fixture-menu';
  const model = 'fixture-column-request';
  const column = 'fixture-column-response';
  const rows = [{infoCode: column, attachment: JSON.stringify([{id: privateId}])}, {infoCode: column, attachment: []}];
  const download = forbidden('Vue method');
  const table = {$el: tableRoot, $options: {name: 'ElTable'}, $refs: {bodyWrapper}, store: {states: {data: rows}}};
  const owner = {$el: report, $options: {name: 'Report', methods: {download}}, $children: [table], download,
    $data: {viewId: menu, queryParam: {data: {menuId: model}}}};
  report.__vue__ = owner;
  const inline = function($event){return _vm.download(scope.row)};
  table._vnode = {children: [
    {elm: button, context: owner, data: {on: {click: {fns: download}}}},
    {elm: span, context: owner, data: {on: {click: inline}}},
  ]};
  const base = element('base', {target: '_blank'});
  const document = {readyState: 'complete', baseURI: 'https://fixture.invalid/report',
    querySelector: selector => selector === 'base[target]' ? base : null,
    querySelectorAll: selector => selector === '*' ? [report] : []};
  const location = new URL('https://fixture.invalid/report#/directory');
  const inspect = runInNewContext(wrapperScript, {document, location, URL, TextEncoder, crypto: webcrypto,
    getComputedStyle: () => ({visibility: 'visible'}), fetch: forbidden('fetch'),
    XMLHttpRequest: forbidden('XMLHttpRequest'), open: forbidden('open')});
  const args = {run: 'fixture', component: 'Report', origin: location.origin, documentPath: location.pathname,
    route: '/directory', menuSha256: sha(menu)};
  await inspect({...args, phase: 'before'});
  const {mount_generation} = await inspect({...args, phase: 'first'});
  const attachmentPlan = {positions: [0, 5, 1], columnPath: 'infoCode', columnSha256: sha(JSON.stringify(column)),
    modelPath: 'queryParam.data.menuId', modelSha256: sha(JSON.stringify(model)), attachmentPath: 'attachment', idPath: 'id'};
  const request = {...args, phase: 'attachments', expectedMount: mount_generation, attachmentPlan};
  const serialized = JSON.stringify(await inspect(request));
  const result = JSON.parse(serialized);
  assert.deepEqual(result.map(({row, status}) => [row, status]),
    [[0, 'inspected'], [5, 'row_unavailable'], [1, 'references_unavailable']]);
  const [link, action, inlineAction, external, downloadLink, blobLink, detailLink, popupButton] = result[0].controls;
  assert.deepEqual(link, {element_type: 'a', anchor_has_href: true, same_origin: true, path: '/download/:id',
    query_names: ['fileId', 'ticket'], data_attributes: ['data-file-id', 'data-label'], target: '_blank', target_blank: true,
    download: false, has_click_handler: false, vue_method: false, href_kind: 'http', pdf_path: false,
    expected_behavior: 'new_tab', query_id_matches: {fileId: true, ticket: false},
    data_id_matches: {'data-file-id': true, 'data-label': false}, path_id_matches: true});
  assert.equal(action.vue_method, true);
  assert.equal(action.has_click_handler, true);
  assert.equal(action.expected_behavior, 'handler_unresolved');
  assert.equal(action.data_id_matches['data-file-id'], false);
  assert.equal(inlineAction.vue_method, true);
  assert.equal(external.same_origin, false);
  assert.equal(external.target_blank, false);
  assert.equal(external.path, '/download/:id');
  assert.deepEqual(external.query_names, ['文件']);
  assert.deepEqual([downloadLink.path, downloadLink.target, downloadLink.download, downloadLink.pdf_path,
    downloadLink.expected_behavior], ['/files/:file.pdf', ':named', true, true, 'direct_download']);
  assert.deepEqual([blobLink.href_kind, blobLink.same_origin, blobLink.path, blobLink.expected_behavior],
    ['blob', true, null, 'blob']);
  assert.equal(detailLink.expected_behavior, 'detail_page');
  assert.deepEqual([popupButton.has_click_handler, popupButton.expected_behavior], [true, 'popup']);
  for (const value of [privateId, oddId, extra, 'unreported-value', 'external.invalid', 'fixture-column',
    'private-filename', 'private-window', 'private-download', 'private-blob', 'private-popup'])
    assert.equal(serialized.includes(value), false);

  rows[1].infoCode = 'unverified';
  assert.equal(await inspect(request), 'row_ownership_unconfirmed');
  rows[1].infoCode = column;
  owner.$data.queryParam.data.menuId = 'wrong model';
  assert.equal(await inspect(request), 'view_unconfirmed');
  owner.$data.queryParam.data.menuId = model;
  assert.equal(await inspect({...request, expectedMount: 'a'.repeat(32)}), 'view_unconfirmed');
  assert.deepEqual(attempts, []);
}

run().catch(error => { console.error(error); process.exitCode = 1; });
