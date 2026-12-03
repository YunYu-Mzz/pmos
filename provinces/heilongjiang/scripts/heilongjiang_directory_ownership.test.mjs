import assert from 'node:assert/strict';
import {createHash, webcrypto} from 'node:crypto';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';
import {runInNewContext} from 'node:vm';

// Synthetic Vue controls, configuration and sender. No network or real IDs.
const script = readFileSync(new URL('./heilongjiang_bind_query.js', import.meta.url), 'utf8');
const hash = value => createHash('sha256').update(value).digest('hex');

async function run(scenario) {
  const menu = 'fixture second directory';
  const previous = 'fixture first directory';
  const body = '{"native":"fixture ciphertext"}';
  const origin = 'https://fixture.invalid';
  const path = '/fixture/target';
  const root = {isConnected: true, getClientRects: () => [1], closest: () => null};
  const button = {...root, innerText: '查 询'};
  const pager = { $options: {name: 'ElPagination'}, pageSize: 20, $el: {...root, matches: () => true} };
  const events = [];
  const model = { get menuId() { return current; } };
  let current = previous, loading = true, settled = false, applied = true, watched;
  const owner = {$el: root, $options: {name: 'FixtureDirectory'}, $props: {viewId: menu},
    $children: [pager], $data: {queryParam: {data: model}}, $watch(read, fn) { watched = read; this.watch = fn; return () => {}; }};
  root.contains = child => child === button || child === pager.$el;
  button.__vue__ = owner;
  const mount = {id: 'fixture-mount', root, button};
  const document = { [Symbol.for('pmos.heilongjiang.readyMounts')]: new Map([[owner, mount]]), querySelectorAll(selector) {
    if (selector === '*') return [button];
    if (selector === '.el-loading-mask') return loading ? [root] : [];
    return [button];
  }};
  const url = new URL('/fixture/#/view', origin);
  let clock = 0;
  const args = {dataset: 'HL082', documentPath: '/fixture/', route: '/view', component: 'FixtureDirectory',
    menuIdentitySha256: hash(menu), queryText: '查 询', periodKind: 'snapshot', preparePeriod: null,
    preparePageSize: 20, dateLabels: [], directoryOwnership: {adapter: 'fixtureDirectory', modelFields: ['menuId'], targetPath: path},
    pmosQueryAudit: {binding: 'record', token: 'token', mount: mount.id, ownership: {generation: 'generation', configurationPath: '/fixture/config'}}};
  const context = {crypto: webcrypto, URL, TextEncoder, Uint8Array, document, location: url,
    getComputedStyle: () => ({visibility: 'visible'}), performance: {now: () => clock},
    setTimeout(callback, ms) {
      if (ms > 100) return setTimeout(callback, ms);
      clock += ms;
      if (scenario !== 'stale' && clock >= 1800) current = menu;
      if (clock >= 1900) loading = false;
      if (settled && clock >= 2300) applied = scenario !== 'config never applied';
      queueMicrotask(callback);
    }, clearTimeout,
    window: {async record(token, action, proof) {
      assert.equal(token, 'token');
      assert.equal(proof.mount, mount.id);
      assert.equal(proof.generation, 'generation');
      assert.equal(proof.model_sha256, hash(JSON.stringify({menuId: menu})));
      events.push(action);
      if (action === 'ownership_begin') {
        assert.ok(clock >= 2300 && settled && applied);
        return scenario !== 'begin rejected';
      }
      assert.equal(proof.body_sha256, hash(body));
      assert.equal(proof.configuration_body_sha256, hash('fixture configuration bytes'));
      assert.equal(proof.url_sha256, hash(origin + path));
      if (scenario === 'navigation after ack') owner.$props.viewId = previous;
      if (scenario === 'model after ack') current = previous;
      if (scenario === 'config after ack') applied = false;
      if (scenario === 'temporary model change') {
        assert.equal(watched(), menu);
        current = previous;
        owner.watch();
        current = menu;
      }
      return scenario !== 'wire rejected';
    }}
  };
  if (scenario !== 'missing sender') owner.fixtureDirectory = {
    readQueryModel: () => model,
    async prepareConfiguration({page, size}) {
      assert.equal(page, 1);
      assert.equal(size, 20);
      assert.equal(current, menu);
      assert.equal(loading, false);
      events.push('configuration');
      if (scenario === 'wrong config mount') return {settled: true, mount: 'another-mount', isCurrent: () => true};
      settled = true;
      applied = false;
      return {url: '/fixture/config', body: 'fixture configuration bytes', settled, mount: mount.id, isCurrent: () => applied};
    },
    invoke({sendTarget}) {
      events.push('native');
      if (scenario === 'navigation before wire') owner.$props.viewId = previous;
      return sendTarget({url: path, body, queryModel: scenario === 'old send model' ? {menuId: previous} : model,
        send: (url, payload) => events.push(['wire', url, payload])});
    }
  };
  const bind = runInNewContext(script, context);
  if (scenario === 'missing sender') {
    await assert.rejects(bind(args), /heilongjiang_query_hook_unavailable/);
    assert.deepEqual(events, []);
    return;
  }
  await bind(args);
  const done = owner.__pmosHeilongjiangQuery(null, 1, 20);
  if (scenario === 'success') {
    await done;
    assert.deepEqual(events, ['configuration', 'ownership_begin', 'native', 'ownership_request', ['wire', origin + path, body]]);
    return;
  }
  await assert.rejects(done, /heilongjiang_query_(?:view_changed|hook_unavailable)/);
  assert.ok(!events.some(Array.isArray));
  if (scenario === 'stale') assert.deepEqual(events, []);
  if (scenario === 'config never applied' || scenario === 'wrong config mount') assert.deepEqual(events, ['configuration']);
  if (scenario === 'old send model' || scenario === 'navigation before wire') assert.ok(!events.includes('ownership_request'));
}

for (const scenario of ['success', 'stale', 'wrong config mount', 'config never applied', 'begin rejected', 'old send model',
  'navigation before wire', 'navigation after ack', 'model after ack', 'config after ack', 'temporary model change',
  'wire rejected', 'missing sender']) test(`directory send ownership: ${scenario}`, () => run(scenario));

test('native pagination preparation changes the model without a homepage query', async () => {
  const preparePageKey = Symbol.for('pmos.responsePinnedDirectory.preparePage');
  const menu = 'fixture paged directory';
  const root = {isConnected: true, getClientRects: () => [1], closest: () => null};
  const button = {...root, innerText: '查 询', click: () => events.push('query')};
  const pagerElement = {...root, matches: selector => selector === '.el-pagination'};
  const events = [];
  const pageInfo = {pageNum: 1, pageSize: 20};
  const pager = {$options: {name: 'ElPagination'}, $el: pagerElement, pageSize: 20, currentPage: 1,
    pageSizes: [20, 50], $emit: (event, page) => events.push([event, page])};
  const model = {menuId: menu};
  const owner = {$el: root, $options: {name: 'FixtureDirectory'}, $props: {viewId: menu}, $children: [pager],
    $data: {queryParam: {data: model, pageInfo}}, $nextTick: async () => {}};
  root.contains = child => child === button || child === pagerElement;
  button.__vue__ = owner;
  const mount = {id: 'fixture-mount', root, button};
  const location = new URL('https://fixture.invalid/fixture/#/view');
  const document = {[Symbol.for('pmos.heilongjiang.readyMounts')]: new Map([[owner, mount]]),
    querySelectorAll: selector => selector === '*' ? [button, pagerElement] : [button]};
  const adapter = {
    readQueryModel: () => model,
    prepareConfiguration: async () => ({settled: true, mount: mount.id, isCurrent: () => true}),
    invoke: async () => { throw new Error('homepage query must not run'); },
  };
  owner.fixtureDirectory = adapter;
  const context = {crypto: webcrypto, URL, TextEncoder, Uint8Array, document, location,
    getComputedStyle: () => ({visibility: 'visible'}), window: {record: async () => true}};
  const bind = runInNewContext(script, context);
  await bind({dataset: 'HL082', documentPath: '/fixture/', route: '/view', component: 'FixtureDirectory',
    menuIdentitySha256: hash(menu), queryText: '查 询', periodKind: 'snapshot', preparePeriod: null,
    preparePageSize: 20, dateLabels: [], directoryOwnership: {adapter: 'fixtureDirectory', modelFields: ['menuId'],
      targetPath: '/fixture/target'}, pmosQueryAudit: {binding: 'record', token: 'token', mount: mount.id,
      ownership: {generation: 'generation', configurationPath: '/fixture/config'}}});
  const query = owner.__pmosHeilongjiangQuery;
  const prepare = query[preparePageKey];
  assert.equal(typeof prepare, 'function');
  const prepared = await prepare(null, 2, 20);
  assert.equal(prepared.readPager().page, 2);
  assert.equal(prepared.readPager().size, 20);
  prepared.flip();
  assert.deepEqual(events, [['current-change', 2]]);
  assert.equal(prepared.readPager().page, 2);
  assert.equal(prepared.readPager().size, 20);
});
