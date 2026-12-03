import assert from 'node:assert/strict';
import {createHash, webcrypto} from 'node:crypto';
import {existsSync, readFileSync} from 'node:fs';
import {test} from 'node:test';
import {runInNewContext} from 'node:vm';

const script = readFileSync(new URL('../pmos/browser/response_pinned_directory.js', import.meta.url), 'utf8');
const provinceScript = new URL('../provinces/heilongjiang/scripts/heilongjiang_bind_query.js', import.meta.url);
const sha = text => createHash('sha256').update(text).digest('hex');
const preparePage = Symbol.for('pmos.responsePinnedDirectory.preparePage');

async function run(scenario, provinceBinder = false) {
  const menu = 'fixture current column', previous = 'fixture previous column';
  const location = new URL('https://fixture.invalid/report/#/directory');
  const events = [], requests = [];
  let clock = 0, model = previous, loading = true;
  let armed = false, target = null;
  const wire = (request, traced = false) => {
    const selected = armed && traced && target === null;
    if (selected) target = request;
    requests.push([request, selected]);
  };
  const visible = {isConnected: true, getClientRects: () => [1], closest: () => null};
  const button = {...visible, innerText: '查 询', click: () => { events.push('click'); }};
  const form = {...visible, contains: child => child === button || child === pager.$el};
  const pager = {$options: {name: 'ElPagination'}, currentPage: 1, pageSize: 20,
    $el: {...visible, matches: () => true}, $emit(event, number) {
      events.push(`${event}:${number}`);
      pageInfo.pageNum = 1;
      owner.queryData('previous page');
      pageInfo.pageNum = number;
      owner.queryData(`pager page ${number}`);
    }};
  const pageInfo = {pageNum: 1, pageSize: 20};
  const owner = {viewId: menu, $props: {viewId: menu}, $options: {name: 'FixtureDirectory'}, $children: [pager],
    $el: form, $data: {queryParam: {data: {get menuId() { return model; }}, pageInfo}}, queryData(request) {
      wire(request, new Error().stack?.includes(`pmosPinnedPage_${audit.token}`));
    }};
  const realQuery = owner.queryData;
  if (scenario === 'no pager action') delete pager.$emit;
  if (scenario === 'no native query') delete owner.queryData;
  const call = '__pmosHeilongjiangQuery', key = '__pmosHeilongjiangDataset';
  if (!provinceBinder) {
    owner[key] = 'HL082';
    owner[call] = (_, page) => {
      assert.equal(page, 1);  // The generic binder must never handle a continuation.
      button.click();
    };
    if (scenario !== 'no pager action') owner[call][preparePage] = async (_, page, size) => {
      wire('homepage refresh');
      pageInfo.pageNum = scenario === 'wrong model page' ? 1 : page;
      pageInfo.pageSize = scenario === 'wrong model size' ? 10 : size;
      return {readPager: () => ({page: pageInfo.pageNum, size: pageInfo.pageSize}),
        flip: () => pager.$emit('current-change', page)};
    };
  }
  button.__vue__ = owner;
  const mount = {id: 'fixture-mount', root: form, button};
  const mounts = new WeakMap([[owner, mount]]);
  const document = {[Symbol.for('pmos.heilongjiang.readyMounts')]: mounts,
    querySelectorAll(selector) { return selector === '.el-loading-mask' ? (loading ? [form] : []) : [button]; }};
  const audit = {binding: 'record', token: 'fixture-token', mount: mount.id,
    ownership: {mode: 'response_pinned', generation: 'fixture-generation'}};
  const ctx = {document, location, window: {async record(token, action, proof) {
    assert.equal(token, audit.token);
    assert.equal(proof.mount, mount.id);
    assert.equal(proof.generation, audit.ownership.generation);
    if (action === 'ownership_configuration') return clock >= 2200 && scenario !== 'no configuration' ? 9 : null;
    assert.equal(action, 'ownership_begin');
    assert.equal(proof.model_sha256, sha(JSON.stringify({menuId: menu})));
    assert.equal(proof.configuration_sequence, 9);
    assert.ok(clock >= 2200);
    if (proof.pager) {
      assert.deepEqual({...proof.pager}, {page: 2, size: 20});
      assert.equal(pageInfo.pageNum, 2);
      assert.equal(pageInfo.pageSize, 20);
    }
    events.push(action);
    if (scenario === 'model changes after begin') model = previous;
    if (scenario === 'mount changes after begin') mounts.set(owner, {...mount, id: 'other-mount'});
    if (scenario === 'page changes after begin') pageInfo.pageNum = 1;
    if (scenario === 'begin bridge throws') throw new Error('fixture private bridge error');
    return armed = scenario !== 'begin denied';
  }}, crypto: webcrypto, TextEncoder, getComputedStyle: () => ({visibility: 'visible'}),
  performance: {now: () => clock}, setTimeout(callback, ms) {
    clock += ms;
    if (scenario !== 'stale model' && clock >= 1800) model = menu;
    if (clock >= 1900) loading = false;
    queueMicrotask(callback);
  }};
  const prepare = {dataset: 'HL082', documentPath: '/report/', route: '/directory', component: 'FixtureDirectory',
    periodKind: 'snapshot', preparePeriod: null, preparePageSize: 20, dateLabels: [], wirePageFields: null,
    menuIdentitySha256: sha(menu), queryText: '查 询'};
  if (provinceBinder) await runInNewContext(readFileSync(provinceScript, 'utf8'), ctx)(prepare);
  const arm = page => runInNewContext(script, ctx)({...prepare, audit, reportComponent: prepare.component, call,
    component: '*', match: {[key]: 'HL082'},
    ...(page > 1 ? {pinnedPager: {page, size: 20}} : {}),
    modelSha256: sha(JSON.stringify({menuId: scenario === 'wrong digest' ? previous : menu}))});
  const page = ['second page', 'wrong model page', 'wrong model size', 'no pager action', 'no native query', 'page changes after begin'].
    includes(scenario) ? 2 : 1;
  await arm(page);
  if (scenario === 'mount not ready') button.disabled = true;

  const invoked = owner[call](null, page, 20);
  if (scenario === 'same mount across pages') {
    await invoked;
    audit.token = 'second-page-token';
    armed = false;
    await arm(2);
    await owner[call](null, 2, 20);
    assert.deepEqual(events, ['ownership_begin', 'click', 'ownership_begin', 'current-change:2']);
  } else if (scenario === 'success' || scenario === 'second page') {
    await invoked;
    assert.deepEqual(events, ['ownership_begin', page === 1 ? 'click' : 'current-change:2']);
    await assert.rejects(owner[call](null, page, 20), /production_query_hook_unavailable/);
  } else {
    await assert.rejects(invoked, error => {
      assert.equal(error.message, 'production_query_hook_unavailable');
      const facts = error.pmosPinnedPreparation;
      assert.ok(facts.component_elapsed_ms >= 0);
      if (scenario === 'stale model') {
        assert.equal(facts.mount_ready, true);
        assert.equal(facts.model_checked, true);
        assert.equal(facts.menu_matches_view, false);
        assert.equal(facts.configuration_bridge_returned, false);
        assert.equal(facts.ownership_begin_called, false);
        assert.ok(facts.component_elapsed_ms >= 10_000);
      }
      if (scenario === 'begin denied' || scenario === 'begin bridge throws') {
        assert.equal(facts.mount_ready, true);
        assert.equal(facts.menu_matches_view, true);
        assert.equal(facts.configuration_bridge_returned, true);
        assert.equal(facts.ownership_begin_called, true);
        assert.equal(facts.ownership_begin_accepted, false);
        assert.equal(facts.ownership_begin_rejection, scenario === 'begin denied' ? 'bridge_denied' : 'bridge_error');
      }
      if (scenario === 'mount not ready' || scenario === 'mount changes after begin') {
        assert.equal(facts.mount_ready, false);
        assert.equal(facts.ownership_begin_accepted, scenario === 'mount changes after begin');
      }
      if (['wrong model page', 'wrong model size', 'page changes after begin'].includes(scenario)) {
        assert.equal(facts.pager_action_ready, true);
        assert.equal(facts.page_model_matches, false);
        assert.equal(facts.ownership_begin_called, scenario === 'page changes after begin');
      }
      if (scenario === 'no pager action') {
        assert.equal(facts.pager_action_ready, false);
        assert.equal(facts.ownership_begin_called, false);
      }
      for (const privateValue of [menu, previous, mount.id, audit.token, 'fixture private bridge error'])
        assert.ok(!JSON.stringify(facts).includes(privateValue));
      return true;
    });
    assert.ok(!events.includes('click'));
    if (['stale model', 'wrong digest', 'no configuration'].includes(scenario)) assert.deepEqual(events, []);
  }
  if (['second page', 'same mount across pages'].includes(scenario)) {
    assert.deepEqual(requests, [['homepage refresh', false], ['previous page', false], ['pager page 2', true]]);
    assert.equal(target, 'pager page 2');
    assert.equal(owner.queryData, realQuery);
  }
  if (['wrong model page', 'wrong model size', 'page changes after begin'].includes(scenario))
    assert.deepEqual(requests, [['homepage refresh', false]]);
  if (scenario === 'no pager action') assert.deepEqual(requests, []);
}

for (const scenario of ['success', 'stale model', 'wrong digest', 'no configuration', 'model changes after begin',
  'mount changes after begin', 'mount not ready', 'begin denied', 'begin bridge throws', 'second page', 'same mount across pages',
  'wrong model page', 'wrong model size', 'no pager action', 'no native query', 'page changes after begin']) {
  test(`response pin pre-click: ${scenario}`, () => run(scenario));
}

test("response pin homepage with Heilongjiang's binder", {skip: !existsSync(provinceScript)}, () => run('success', true));
