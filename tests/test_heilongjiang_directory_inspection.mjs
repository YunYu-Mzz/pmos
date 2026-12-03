import assert from 'node:assert/strict';
import { createHash, webcrypto } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import { runInNewContext } from 'node:vm';

const script = readFileSync(new URL('../provinces/heilongjiang/scripts/heilongjiang_inspect_directory.js', import.meta.url), 'utf8');
const sha = text => createHash('sha256').update(text).digest('hex');

function fixture() {
  const visible = {nodeType: 1, isConnected: true, getClientRects: () => [1], closest: () => null};
  const menu = 'synthetic-menu';
  const owner = {$options: {name: 'operationOrganizationQuery'}, $el: {...visible},
    $data: {viewId: menu, queryParam: {data: {menuId: '模拟栏目', columnCode: [3], unrelated: 'ignored'}}},
    $props: {menuId: 77}};
  Object.defineProperty(owner.$data, 'unrelated', {get() { throw new Error('unexpected property read'); }});
  const nodes = [{__vue__: owner}];
  const masks = [];
  const document = {readyState: 'complete', visibilityState: 'visible', querySelectorAll: sel => sel === '*' ? nodes : masks};
  const location = {origin: 'https://fixture.invalid', pathname: '/fixture/', hash: '#/report'};
  const start = runInNewContext(script, {TextEncoder, crypto: webcrypto, location, document,
    getComputedStyle: () => ({visibility: 'visible'})});
  const args = {origin: location.origin, documentPath: location.pathname, route: '/report', menuSha256: sha(menu)};
  return {owner, nodes, masks, document, location, args, start, visible, menu};
}

test('reads only listed fields and keeps the private values inside the page', async () => {
  const {start, args, owner} = fixture();
  owner.$children = [3, 8].map(nodeType => ({
    $options: {name: 'ConditionalChild'}, $el: {nodeType, isConnected: true},
  }));
  const probe = start(args);
  const first = await probe(false);
  const result = JSON.parse(JSON.stringify(first));
  assert.equal(result.menu_matches, true);
  assert.deepEqual(result.fields, [
    {path: '$data.viewId', type: 'string', sha256: sha('"synthetic-menu"')},
    {path: '$data.queryParam.data.menuId', type: 'string', sha256: sha('"模拟栏目"')},
    {path: '$data.queryParam.data.columnCode', type: 'array', sha256: null},
    {path: '$props.menuId', type: 'number', sha256: sha('77')},
  ]);
  assert.doesNotMatch(JSON.stringify(result), /模拟栏目|synthetic-menu|ignored/);
  owner.$data.queryParam.data.menuId = '换栏';
  const settled = await probe(true);
  assert.equal(settled.menu_matches, true);
  assert.equal(first.generation, settled.generation);
  assert.notEqual(first.fields[1].sha256, settled.fields[1].sha256);
});

test('rejects a wrong menu, duplicate live component and changed route', async () => {
  const {start, args, owner, nodes, location} = fixture();
  assert.equal(await start({...args, menuSha256: sha('wrong')})(false), null);
  nodes.push({__vue__: {...owner}});
  assert.equal(await start(args)(false), null);
  nodes.pop();
  const probe = start(args);
  assert.ok(await probe(false));
  location.hash = '#/unrelated';
  assert.equal(await probe(true), null);
});

test('requires a stable mount and a completed page on the second read', async () => {
  const {start, args, owner, masks, visible, document} = fixture();
  const probe = start(args);
  assert.ok(await probe(false));
  masks.push(visible);
  assert.equal(await probe(true), null);
  masks.pop();
  document.readyState = 'loading';
  assert.equal(await probe(true), null);
  document.readyState = 'complete';
  assert.ok(await probe(true));
  owner.$el = {...visible};
  assert.equal(await probe(true), null);
});

test('validates a unique selected tree node if the component has no view id', async () => {
  const {start, args, owner, nodes, visible, menu} = fixture();
  delete owner.$data.viewId;
  const tree = {$options: {name: 'ElTree'}, $el: visible, store: {currentNode: {data: {guid: menu}}}};
  nodes.push({__vue__: tree});
  const probe = start(args);
  assert.equal((await probe(false)).menu_matches, false);
  assert.equal((await probe(true)).menu_matches, false);
  tree.store.currentNode.data.guid = 'previous-column';
  assert.equal(await probe(true), null);
});

test('matches a new viewId on an existing component and does not trust a matching tree over a stale viewId', async () => {
  const {start, args, owner, nodes, visible, menu} = fixture();
  const next = 'fixture-next';
  nodes.push({__vue__: {$options: {name: 'ElTree'}, $el: visible, store: {currentNode: {data: {guid: next}}}}});
  assert.equal((await start(args)(false)).menu_matches, true);
  const probe = start({...args, menuSha256: sha(next)});
  assert.equal(await probe(false), null);
  assert.equal(owner.$data.viewId, menu);
  owner.$data.viewId = next;
  assert.equal((await probe(false)).menu_matches, true);
  assert.equal((await probe(true)).menu_matches, true);
});
