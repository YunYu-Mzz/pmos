// Fully synthetic Vue/DOM objects: no browser, remote identifiers or HTTP.
import {test} from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';

const source=readFileSync(new URL('../scripts/jilin_bind_query.js',import.meta.url),'utf8');
const navigation=readFileSync(new URL('../../../pmos/browser/jilin_navigation.py',import.meta.url),'utf8')
  .match(/^VIEW_JS = r"""([\s\S]*?)"""/m)[1];
const visible=()=>({getClientRects:()=>[{}]});
const args={dataset:'JLfixture',title:'合成指标',component:'operationOrganizationQuery',periodKind:'snapshot',maxPageSize:1000};
function fixture() {
  const calls=[];
  const view={$options:{name:args.component},$el:visible(),viewId:'synthetic-menu',infoCode:'synthetic-info',
    queryParam:{data:{menuId:'synthetic-menu'},pageInfo:{pageNum:1,pageSize:20}},queryData(){calls.push([this.queryParam.pageInfo.pageNum,this.queryParam.pageInfo.pageSize]);}};
  const aside={$options:{name:'chAside'},viewName:args.component,viewCode:'synthetic-info'};
  const root={$options:{name:'Root'},$children:[aside,view]};
  const selected={label:args.title,guid:'synthetic-menu',infoCode:'synthetic-info'};
  const tree={getCurrentNode:()=>selected};
  const context={location:{origin:'https://pmos.jl.sgcc.com.cn',hash:'#/synthetic'},
    document:{querySelector:()=>({__vue__:root}),querySelectorAll:s=>s==='.el-tree'?[{__vue__:tree}]:[]}};
  const bind=vm.runInNewContext('('+source+')',context);
  return {calls,view,aside,root,selected,context,bind};
}

test('preparation sends nothing; own query receives explicit page and native IDs stay native',async()=>{
  const f=fixture();await f.bind(args);assert.deepEqual(f.calls,[]);
  await f.root.__pmosJilinQuery('2026-11-20',2,1000);
  assert.deepEqual(f.calls,[[2,1000]]);assert.equal(f.view.queryParam.data.menuId,'synthetic-menu');
});
test('changed menu, scope, duplicate view, origin or excessive page capacity refuses dispatch',async()=>{
  for (const change of [f=>f.selected.label='different',f=>f.aside.viewCode='different',
    f=>f.view.queryParam.data.menuId='different',f=>f.root.$children.push({...f.view})]) {
    const f=fixture();await f.bind(args);change(f);
    await assert.rejects(()=>f.root.__pmosJilinQuery('2026-11-20',1,20),/changed/);assert.deepEqual(f.calls,[]);
  }
  const f=fixture();await f.bind(args);
  await assert.rejects(()=>f.root.__pmosJilinQuery('2026-11-20',1,1001),/changed/);
  f.context.location.origin='https://example.invalid';await assert.rejects(()=>f.bind(args),/origin_changed/);
});
test('an unresolved candidate cannot be prepared',async()=>{
  const f=fixture();await assert.rejects(()=>f.bind({...args,pending:true}),/binding_pending/);assert.deepEqual(f.calls,[]);
});
test('microapp uses the exact loaded route and a single native query click',async()=>{
  const f=fixture();f.root.$children=[];let clicks=0;
  const button={...visible(),innerText:'查询',click:()=>clicks++};
  f.context.document.querySelectorAll=s=>s==='button'?[button]:[];
  const config={dataset:'JLfixture',route:'/synthetic',periodKind:'snapshot',maxPageSize:20};
  await f.bind(config);assert.equal(clicks,0);await f.root.__pmosJilinQuery('2026-11-20',1,20);assert.equal(clicks,1);
  f.context.location.hash='#/different';await assert.rejects(()=>f.root.__pmosJilinQuery('2026-11-20',1,20),/route_changed/);assert.equal(clicks,1);
});

const vue3Args = {
  dataset: 'JLfixture-vue3', route: '/synthetic', periodKind: 'day', maxPageSize: 200,
  dateLabels: ['选择日期'], dateInputCount: 1
};

function vue3Fixture() {
  const actions = [];
  let clock = 0;
  const ticks = [];
  const input = {...visible(), placeholder: '选择日期', value: '2026-02-01'};
  const activePages = [];
  const number = (text, classes = '', click = () => actions.push(['click-page', text])) => ({
    ...visible(), innerText: String(text), click,
    matches(selector) {
      return classes.split(' ').filter(Boolean).some(name => selector.includes('.' + name));
    }
  });
  const pageLinks = [number(1, 'is-active'), number(2), number(106)];
  const pagerElement = {...visible(), querySelectorAll: selector => selector === '.el-pager li.number' ? pageLinks : activePages};
  const button = {...visible(), innerText: '查询', click: () => actions.push(['query'])};
  const elements = {'input': [input], '.el-pagination': [pagerElement], 'button': [button]};
  const node = (name, props, listeners, events, children, el) => ({
    el, props: listeners,
    component: {
      type: {name}, props, subTree: {children},
      emit(event, value) {
        assert.equal(typeof listeners[events[event]], 'function');
        actions.push([event, value]);
        listeners[events[event]](value);
      }
    }
  });
  const date = node('ElDatePicker', {valueFormat: 'YYYY-MM-DD', modelValue: input.value}, {'onUpdate:modelValue': () => {}},
    {'update:modelValue': 'onUpdate:modelValue'}, [{el: input}]);
  const page = node('ElPaginationPager', {currentPage: 1}, {onChange: () => {}}, {change: 'onChange'});
  const pager = node('ElPagination', {pageSize: 10, pageSizes: [10, 50, 100, 200]},
    {onSizeChange: () => {}, onCurrentChange: () => {}}, {'size-change': 'onSizeChange'}, [page], pagerElement);
  const app = {__vue_app__: {}, _vnode: node('App', {}, {}, {}, [date, pager]),
    querySelectorAll: selector => elements[selector] || []};
  let marker;
  const context = {
    location: {origin: 'https://pmos.jl.sgcc.com.cn', pathname: '/pxf-newSpottrade-out/', hash: '#/synthetic',
      get href() {return this.origin + this.pathname + this.hash;}},
    Date: {now: () => clock},
    setTimeout(resolve, delay) {
      clock += delay;
      ticks.shift()?.();
      resolve();
    },
    getComputedStyle: element => ({visibility: element.visibility || 'visible'}),
    document: {
      readyState: 'complete',
      querySelector: selector => selector === '#app' ? app : null,
      getElementById: id => marker?.id === id ? marker : null,
      createElement: () => ({remove() {this.isConnected = false; marker = undefined;}}),
      body: {appendChild(element) {marker = element; element.isConnected = true;}}
    }
  };
  const bind = vm.runInNewContext('(' + source + ')', context);
  return {actions, activePages, app, button, context, elements, date, input, page, pager, pageLinks, number, bind, ticks,
    marker: () => marker};
}

test('Vue 3 binds without querying and consumes only the PMOS handle on dispatch', async () => {
  const f = vue3Fixture();
  await f.bind(vue3Args);
  assert.deepEqual(f.actions, []);
  assert.equal(f.app.__vue__, undefined);
  assert.equal(f.marker().hidden, true);
  const binding = f.marker().__vue__;
  assert.equal(binding.__pmosJilinDataset, vue3Args.dataset);
  await binding.__pmosJilinQuery(f.input.value, 1, 10);
  assert.equal(f.marker(), undefined);
  await assert.rejects(() => binding.__pmosJilinQuery(f.input.value, 1, 10), /identity_changed/);
  assert.deepEqual(f.actions, [['query']]);
});

test('Vue 3 only performs one native action for date, size or another page', async () => {
  for (const [period, page, size, action] of [
    ['2026-02-02', 1, 10, ['update:modelValue', '2026-02-02']],
    ['2026-02-01', 1, 200, ['size-change', 200]],
    ['2026-02-01', 2, 10, ['click-page', 2]]
  ]) {
    const f = vue3Fixture();
    await f.bind(vue3Args);
    await f.marker().__vue__.__pmosJilinQuery(period, page, size);
    assert.deepEqual(f.actions, [action]);
  }
});

test('Vue 3 number click takes the parent query path instead of the inner-only pagination event', async () => {
  const f = vue3Fixture();
  let reported = 1;
  f.pager.component.subTree.children[0].component.emit = () => f.actions.push(['would-query', reported]);
  f.pageLinks[2].click = () => { reported = 106; f.actions.push(['would-query', reported]); };
  await f.bind(vue3Args);
  await f.marker().__vue__.__pmosJilinQuery(f.input.value, 106, 10);
  assert.deepEqual(f.actions, [['would-query', 106]]);
});

test('Vue 3 rejects absent, duplicated or disabled numeric targets without a query fallback', async () => {
  for (const change of [
    f => f.pageLinks.pop(),
    f => f.pageLinks.push(f.number(106)),
    f => f.pageLinks[2] = f.number(106, 'is-disabled'),
    f => f.pager.component.props.disabled = true,
  ]) {
    const f = vue3Fixture(); change(f);
    await f.bind(vue3Args);
    await assert.rejects(() => f.marker().__vue__.__pmosJilinQuery(f.input.value, 106, 10), /page_target_unavailable/);
    assert.deepEqual(f.actions, []);
  }
});

test('Vue 3 refuses stale parent date or pager state before clicking a numbered page', async () => {
  for (const [change, error] of [
    [f => f.date.component.props.modelValue = '2026-01-31', /new_period_starts_on_first_page/],
    [f => f.date.component.subTree.children = [{el: visible()}], /date_picker_missing/],
    [f => f.pager.component.props.currentPage = 9, /pager_state_changed/],
    [f => f.pageLinks[0].innerText = '9', /pager_state_changed/],
  ]) {
    const f = vue3Fixture(); change(f);
    await f.bind(vue3Args);
    await assert.rejects(() => f.marker().__vue__.__pmosJilinQuery(f.input.value, 2, 10), error);
    assert.deepEqual(f.actions, []);
  }
});

test('Vue 3 never clicks the query button on an already selected nonfirst page', async () => {
  const f = vue3Fixture();
  f.pager.component.subTree.children[0].component.props.currentPage = 2;
  f.pager.component.props.currentPage = 2;
  await f.bind(vue3Args);
  await assert.rejects(() => f.marker().__vue__.__pmosJilinQuery(f.input.value, 2, 10), /pager_state_changed/);
  assert.deepEqual(f.actions, []);
});

test('Vue 3 refuses route drift, ambiguous pager and a missing date event before native action', async () => {
  for (const [change, error] of [
    [f => f.context.location.hash = '#/different', /route_changed/],
    [f => f.elements['.el-pagination'].push(visible()), /unique_pager/],
    [f => delete f.date.props['onUpdate:modelValue'], /event_unbound/]
  ]) {
    const f = vue3Fixture();
    await f.bind(vue3Args);
    change(f);
    await assert.rejects(() => f.marker().__vue__.__pmosJilinQuery('2026-02-02', 1, 10), error);
    assert.deepEqual(f.actions, []);
  }
  const f = vue3Fixture();
  await f.bind(vue3Args);
  await assert.rejects(() => f.marker().__vue__.__pmosJilinQuery('2026-02-02', 1, 200), /size_requires_preselection/);
  assert.deepEqual(f.actions, []);
});

const dayControls = {...vue3Args, dataset: 'JL232', targetSize: 200};
const monthControls = {...vue3Args, dataset: 'JL263', periodKind: 'month', dateLabels: ['选择月份'], targetSize: 200};
const inspect = (f, controls, extra = {}) => f.bind({...controls, ...extra, inspectNativeView: true});

function singlePageFixture() {
  const f = vue3Fixture();
  f.pager.component.subTree.children = [];
  Object.assign(f.pager.component.props, {currentPage: 1, pageSize: 200});
  f.activePages.push({...visible(), innerText: '1'});
  f.date.component.props.modelValue = f.input.value;
  return f;
}

test('JL232 reads the first page without an inner pager and dispatches only an explicit query', async () => {
  const f = singlePageFixture();
  const view = await inspect(f, dayControls);
  assert.deepEqual({...view}, {period: '2026-02-01', page: 1, page_size: 200, size_listed: true});
  assert.equal(f.marker(), undefined);
  await f.bind(dayControls);
  assert.deepEqual(f.actions, []);
  await f.marker().__vue__.__pmosJilinQuery(f.input.value, 1, 200);
  assert.deepEqual(f.actions, [['query']]);
  await f.bind(dayControls);
  await assert.rejects(() => f.marker().__vue__.__pmosJilinQuery(f.input.value, 2, 200), /page_control_missing/);
  assert.deepEqual(f.actions, [['query']]);
});

test('JL232 rejects ambiguous or contradictory page and query controls', async () => {
  for (const change of [
    f => f.activePages[0].innerText = '2',
    f => f.activePages.push(f.activePages[0]),
    f => {f.activePages.length = 0; delete f.pager.component.props.currentPage;},
    f => f.elements.button.push({...f.button}),
    f => f.button.disabled = true,
    f => f.button.getAttribute = key => key === 'aria-disabled' ? 'true' : null
  ]) {
    const f = singlePageFixture();
    change(f);
    assert.equal(await inspect(f, dayControls), null);
    assert.equal(f.marker(), undefined);
    assert.deepEqual(f.actions, []);
  }
});

function monthFixture() {
  const f = vue3Fixture();
  Object.assign(f.input, {placeholder: '选择月份', value: '2026-02'});
  Object.assign(f.date.component.props, {valueFormat: 'YYYYMM', modelValue: '202602'});
  f.pager.component.props.pageSize = 200;
  return f;
}

test('JL263 verifies both forms of the selected month and date selection emits one native event', async () => {
  const f = monthFixture();
  const unrelatedDate = {...f.date, component: {...f.date.component, subTree: {children: [{el: visible()}]}}};
  f.app._vnode.component.subTree.children.unshift(unrelatedDate);
  const approvedPeriod = '2026-03';
  const dateAction = action => inspect(f, monthControls, {dateAction: action, approvedPeriod});

  assert.equal((await dateAction('check')).date_model_verified, false);
  assert.deepEqual(f.actions, []);
  assert.equal(f.marker(), undefined);
  assert.equal((await dateAction('select')).date_event_emitted, true);
  assert.deepEqual(f.actions, [['update:modelValue', '202603']]);
  assert.equal(await dateAction('verify'), null);
  f.date.component.props.modelValue = '202603';
  assert.equal(await dateAction('verify'), null);
  f.input.value = approvedPeriod;
  assert.equal((await dateAction('verify')).date_model_verified, true);
  assert.equal((await dateAction('select')).date_event_emitted, false);
  assert.deepEqual(f.actions, [['update:modelValue', '202603']]);
  assert.equal(f.marker(), undefined);
  await f.bind(monthControls);
  assert.deepEqual(f.actions, [['update:modelValue', '202603']]);
  await f.marker().__vue__.__pmosJilinQuery(approvedPeriod, 1, 200);
  assert.deepEqual(f.actions, [['update:modelValue', '202603'], ['query']]);
});

test('JL263 date preparation refuses the wrong page, missing listener and unsupported month model', async () => {
  for (const change of [
    f => f.context.location.hash = '#/synthetic-other',
    f => f.context.location.pathname = '/other/pxf-newSpottrade-out/',
    f => f.date.component.props.valueFormat = 'MM/YYYY',
    f => delete f.date.props['onUpdate:modelValue'],
    f => f.app._vnode.component.subTree.children.push({...f.date}),
    f => f.pager.component.props.pageSize = 100
  ]) {
    const f = monthFixture();
    change(f);
    for (const dateAction of ['check', 'select']) {
      assert.equal(await inspect(f, monthControls, {dateAction, approvedPeriod: '2026-03'}), null);
    }
    assert.equal(f.marker(), undefined);
    assert.deepEqual(f.actions, []);
  }
  const f = monthFixture();
  f.context.location.origin = 'https://example.invalid';
  await assert.rejects(() => inspect(f, monthControls), /origin_changed/);
  assert.deepEqual(f.actions, []);
});

function selectPage(f, page) {
  f.page.component.props.currentPage = f.pager.component.props.currentPage = page;
  f.pageLinks.splice(0, f.pageLinks.length, ...[1, 2, 5].map(number =>
    f.number(number, number === page ? 'is-active' : '')));
}

function acceptDateOnNextRender(f, period, {resetPage = false} = {}) {
  f.date.props['onUpdate:modelValue'] = value => {
    assert.equal(f.marker(), undefined);
    f.ticks.push(
      () => {
        assert.equal(f.marker(), undefined);
        f.date.component.props.modelValue = value;
      },
      () => {
        assert.equal(f.marker(), undefined);
        f.input.value = period;
        if (resetPage) selectPage(f, 1);
      },
      () => assert.equal(f.marker(), undefined),
    );
  };
}

const preparedDay = (dataset, period = '2026-02-02') => ({...vue3Args, dataset,
  preparePeriod: period, preparePageSize: 200});

test('JL275 and JL299 prepare both date representations before one explicit page-one query', async () => {
  for (const dataset of ['JL275', 'JL299']) {
    const f = vue3Fixture();
    f.pager.component.props.pageSize = 200;
    const config = preparedDay(dataset);
    acceptDateOnNextRender(f, config.preparePeriod);
    await f.bind(config);
    assert.deepEqual(f.actions, [['update:modelValue', config.preparePeriod]]);
    assert.equal(f.ticks.length, 0);
    assert.equal(f.input.value, config.preparePeriod);
    const binding = f.marker().__vue__;
    await binding.__pmosJilinQuery(config.preparePeriod, 1, 200);
    await assert.rejects(() => binding.__pmosJilinQuery(config.preparePeriod, 1, 200), /identity_changed/);
    assert.deepEqual(f.actions, [['update:modelValue', config.preparePeriod], ['query']]);
  }
});

test('JL263 stages a compact month and can query when the single-page wrapper agrees', async () => {
  const f = monthFixture();
  f.pager.component.subTree.children = [];
  f.pager.component.props.currentPage = 1;
  f.activePages.push(f.number(1, 'is-active'));
  const config = {...monthControls, preparePeriod: '2026-03', preparePageSize: 200};
  acceptDateOnNextRender(f, config.preparePeriod);
  await f.bind(config);
  assert.deepEqual(f.actions, [['update:modelValue', '202603']]);
  assert.equal(f.date.component.props.modelValue, '202603');
  assert.equal(f.input.value, '2026-03');
  await f.marker().__vue__.__pmosJilinQuery('2026-03', 1, 200);
  assert.deepEqual(f.actions, [['update:modelValue', '202603'], ['query']]);
});

const lastMonthSpec = JSON.parse(readFileSync(new URL('../datasets/JL264.json', import.meta.url), 'utf8'));

test('JL264 stages the selected month in its compact Vue model before one query', async () => {
  const f = monthFixture();
  const config = {...lastMonthSpec.request.prepare[0].args, preparePeriod: '2026-01'};
  f.context.location.hash = '#' + config.route;
  acceptDateOnNextRender(f, config.preparePeriod);
  await f.bind(config);
  assert.deepEqual(f.actions, [['update:modelValue', '202601']]);
  assert.equal(f.date.component.props.modelValue, '202601');
  assert.equal(f.input.value, '2026-01');
  await f.marker().__vue__.__pmosJilinQuery('2026-01', 1, 200);
  assert.deepEqual(f.actions, [['update:modelValue', '202601'], ['query']]);
});

test('JL264 will not prepare an ambiguous, disabled or unsupported month picker', async () => {
  for (const [change, error] of [
    [f => f.app._vnode.component.subTree.children.push({...f.date}), /date_picker_missing/],
    [f => f.input.readOnly = true, /date_picker_readonly/],
    [f => f.date.component.props.disabled = true, /date_picker_disabled/],
    [f => f.date.component.props.valueFormat = 'MM/YYYY', /date_picker_missing/]
  ]) {
    const f = monthFixture();
    const config = {...lastMonthSpec.request.prepare[0].args, preparePeriod: '2026-01'};
    f.context.location.hash = '#' + config.route;
    change(f);
    await assert.rejects(() => f.bind(config), error);
    assert.equal(f.marker(), undefined);
    assert.deepEqual(f.actions, []);
  }
});

test('changing dates from page five takes the native page number unless the picker reset to page one', async () => {
  for (const resetPage of [false, true]) {
    const f = vue3Fixture();
    selectPage(f, 5);
    f.pager.component.props.pageSize = 200;
    const config = preparedDay('JL275');
    acceptDateOnNextRender(f, config.preparePeriod, {resetPage});
    await f.bind(config);
    assert.deepEqual(f.actions, [['update:modelValue', config.preparePeriod]]);
    await f.marker().__vue__.__pmosJilinQuery(config.preparePeriod, 1, 200);
    assert.deepEqual(f.actions, [['update:modelValue', config.preparePeriod], resetPage ? ['query'] : ['click-page', 1]]);
  }
});

test('already prepared date uses only a native numbered-page click', async () => {
  const f = vue3Fixture();
  f.pager.component.props.pageSize = 200;
  const config = preparedDay('JL299', f.input.value);
  await f.bind(config);
  assert.deepEqual(f.actions, []);
  await f.marker().__vue__.__pmosJilinQuery(config.preparePeriod, 2, 200);
  assert.deepEqual(f.actions, [['click-page', 2]]);
});

test('JL245 and JL299 restore a cold date through its native picker before clicking only the resumed page', async () => {
  for (const [dataset, period, target] of [['JL245', '2026-09-23', 6], ['JL299', '2026-10-01', 2]]) {
    const spec = JSON.parse(readFileSync(new URL(`../datasets/${dataset}.json`, import.meta.url), 'utf8'));
    const config = {...spec.request.prepare[0].args, preparePeriod: period,
      paginationSession: {token: 'synthetic-resume', period, page: target, size: 200}};
    const f = vue3Fixture();
    f.context.location.hash = '#' + config.route;
    f.pager.component.props.pageSize = config.preparePageSize;
    selectPage(f, 1);
    if (target === 6) f.pageLinks.push(f.number(6));
    f.input.readOnly = true;
    f.date.component.props.editable = false;
    acceptDateOnNextRender(f, period);
    await f.bind(config);
    assert.deepEqual(f.actions, [['update:modelValue', period]]);
    assert.equal(f.input.value, period);
    assert.equal(f.date.component.props.modelValue, period);
    assert.equal(f.input.readOnly, true);
    await f.marker().__vue__.__pmosJilinQuery(period, target, 200);
    assert.deepEqual(f.actions, [['update:modelValue', period], ['click-page', target]]);
  }
});

test('a cold continuation with no visible target number refuses before creating its binding', async () => {
  const f = vue3Fixture();
  const period = '2026-09-23';
  const config = {...preparedDay('JL245', period),
    paginationSession: {token: 'synthetic-resume', period, page: 6, size: 200}};
  f.pager.component.props.pageSize = config.preparePageSize;
  selectPage(f, 1);
  acceptDateOnNextRender(f, period);
  await assert.rejects(() => f.bind(config), /jilin_native_page_target_unavailable/);
  assert.equal(f.marker(), undefined);
  assert.deepEqual(f.actions, [['update:modelValue', period]]);
});

test('the formal call rechecks a cold continuation target after preparation', async () => {
  const f = vue3Fixture();
  const period = f.input.value;
  const config = {...preparedDay('JL299', period),
    paginationSession: {token: 'synthetic-resume', period, page: 2, size: 200}};
  f.pager.component.props.pageSize = config.preparePageSize;
  selectPage(f, 1);
  await f.bind(config);
  f.pageLinks.splice(f.pageLinks.findIndex(entry => entry.innerText === '2'), 1);
  await assert.rejects(() => f.marker().__vue__.__pmosJilinQuery(period, 2, 200), /jilin_native_page_target_unavailable/);
  assert.deepEqual(f.actions, []);
});

test('a disabled or readonly date picker cannot prepare a resumed page', async () => {
  for (const [change, error] of [
    [f => f.date.component.props.readonly = true, /date_picker_readonly/],
    [f => f.input.disabled = true, /date_picker_disabled/],
    [f => f.date.component.props.disabled = true, /date_picker_disabled/],
    [f => delete f.date.props['onUpdate:modelValue'], /control_event_unbound/],
  ]) {
    const f = vue3Fixture();
    f.pager.component.props.pageSize = 200;
    f.input.readOnly = true;
    f.date.component.props.editable = false;
    const config = preparedDay('JL299');
    change(f);
    await assert.rejects(() => f.bind(config), error);
    assert.equal(f.marker(), undefined);
    assert.deepEqual(f.actions, []);
  }
});

function maintenanceForm(dataset, period = '2026-02-02') {
  const f = vue3Fixture();
  const spec = JSON.parse(readFileSync(new URL(`../datasets/${dataset}.json`, import.meta.url), 'utf8'));
  const binding = {...spec.request.prepare[0].args, preparePeriod: period};
  f.context.location.hash = '#' + binding.route;
  f.context.performance = {timeOrigin: 1};
  const nativeView = vm.runInNewContext(`(${navigation})`, f.context);
  f.view = (action = 'read', config = binding) => nativeView({binding: config, paginated: true,
    desired: {period, size: 10}, action}, f.bind);
  const input = value => ({...visible(), placeholder: '选择日期', value});
  const fields = ['开始日期', '日期', '结束日期'].map((textContent, index) => {
    const element = index === 1 ? f.input : input('');
    element.id = `date-${index}`;
    const label = {...visible(), htmlFor: element.id, textContent};
    const item = {querySelectorAll: selector => selector.includes('.el-form-item__label') ? [label] : []};
    element.closest = selector => selector === '.el-form-item' ? item : null;
    if (index === 1) return {input: element, label, picker: f.date};
    const picker = {component: {type: {name: 'ElDatePicker'}, props: {modelValue: null},
      subTree: {children: [{el: element}]}, emit() { assert.fail('changed an auxiliary date field'); }}};
    f.app._vnode.component.subTree.children.push(picker);
    return {input: element, label, picker};
  });
  f.elements.input = fields.map(field => field.input);
  f.elements['.el-table tbody tr, table tbody tr'] = [{...visible(), innerText: 'synthetic row'}];
  return {...f, binding, fields};
}

test('reviewed maintenance forms bind only the labelled day at native size 10', async () => {
  for (const dataset of ['JL240', 'JL475', 'JL516']) {
    const f = maintenanceForm(dataset);
    const {dateFormFields, ...unscoped} = f.binding;
    assert.equal(await f.view('read', unscoped), null);
    assert.equal((await f.view()).period, f.input.value);
    assert.equal((await f.view()).pageSize, 10);
    assert.deepEqual(f.actions, []);
    acceptDateOnNextRender(f, f.binding.preparePeriod);
    await f.bind(f.binding);
    const query = f.marker().__vue__.__pmosJilinQuery;
    await query(f.binding.preparePeriod, 1, 10);
    assert.deepEqual(f.actions, [['update:modelValue', f.binding.preparePeriod], ['query']]);
    assert.equal(f.fields[0].input.value, '');
    assert.equal(f.fields[2].input.value, '');
  }
});

test('maintenance date selection and prepared numbered-page query share the same native control', async () => {
  const f = maintenanceForm('JL240');
  f.elements.input.reverse();
  f.date.props['onUpdate:modelValue'] = value => {
    f.input.value = f.date.component.props.modelValue = value;
  };
  assert.equal(await f.view('date'), true);
  assert.equal((await f.view()).period, f.binding.preparePeriod);
  await f.bind(f.binding);
  await f.marker().__vue__.__pmosJilinQuery(f.binding.preparePeriod, 2, 10);
  assert.deepEqual(f.actions, [['update:modelValue', f.binding.preparePeriod], ['click-page', 2]]);
});

test('maintenance preparation refuses ambiguous fields, nonblank range, and unready models', async () => {
  for (const change of [
    f => f.fields[0].label.textContent = '日期',
    f => f.fields[1].label.htmlFor = f.fields[0].input.id,
    f => f.fields[0].input.value = '2026-01-02',
    f => f.fields[2].picker.component.props.modelValue = '2026-01-03',
    f => f.date.component.props.valueFormat = 'YYYYMMDD',
    f => f.date.component.subTree.children = [],
    f => f.app._vnode.component.subTree.children.push(f.date = {...f.date}),
    f => f.context.document.readyState = 'loading'
  ]) {
    const f = maintenanceForm('JL240');
    change(f);
    assert.equal(await f.view(), null);
    assert.equal(await f.view('date'), false);
    await assert.rejects(() => f.bind(f.binding), /jilin_(?:date_form|native_date)_/);
    assert.deepEqual(f.actions, []);
    assert.equal(f.marker(), undefined);
  }
});

test('maintenance readiness still requires a settled result and an unambiguous pager', async () => {
  for (const change of [
    f => f.elements['.el-table tbody tr, table tbody tr'] = [],
    f => f.elements['.el-loading-mask,[aria-busy=true]'] = [visible()],
    f => f.elements['.el-pagination'].push(visible())
  ]) {
    const f = maintenanceForm('JL240');
    change(f);
    assert.equal(await f.view(), null);
    assert.deepEqual(f.actions, []);
  }
  const f = maintenanceForm('JL240');
  await f.bind({...f.binding, preparePeriod: f.input.value});
  f.fields[2].picker.component.props.modelValue = '2026-01-03';
  await assert.rejects(() => f.marker().__vue__.__pmosJilinQuery(f.input.value, 1, 10), /range_not_blank/);
  assert.deepEqual(f.actions, []);
});

test('partial or unconfirmed date changes never bind a formal query', async () => {
  for (const change of [
    () => {},
    (f, value) => f.input.value = value,
    (f, value) => f.date.component.props.modelValue = value,
    (f, value) => f.ticks.push(
      () => f.date.component.props.modelValue = f.input.value = value,
      () => f.date.component.props.modelValue = '2026-02-01'),
  ]) {
    const f = vue3Fixture();
    f.pager.component.props.pageSize = 200;
    f.date.props['onUpdate:modelValue'] = value => change(f, value);
    const config = preparedDay('JL275');
    await assert.rejects(() => f.bind(config), /date_model_not_stable/);
    assert.equal(f.marker(), undefined);
    assert.deepEqual(f.actions, [['update:modelValue', config.preparePeriod]]);
  }
});

test('unready, ambiguous, hidden or differently sized controls prevent even date selection', async () => {
  for (const [change, error] of [
    [f => f.context.document.readyState = 'loading', /date_view_not_ready/],
    [f => f.elements['.el-loading-mask,[aria-busy="true"]'] = [visible()], /date_view_not_ready/],
    [f => f.button.visibility = 'hidden', /unique_query_button_required/],
    [f => f.elements.input.push({...f.input}), /date_input_changed/],
    [f => f.pager.component.props.pageSize = 100, /size_requires_preselection/],
    [f => f.pager.component.props.currentPage = 5, /page_info_missing/],
  ]) {
    const f = vue3Fixture();
    f.pager.component.props.pageSize = 200;
    change(f);
    await assert.rejects(() => f.bind(preparedDay('JL275')), error);
    assert.equal(f.marker(), undefined);
    assert.deepEqual(f.actions, []);
  }
});

test('the formal query refuses date, route or size drift and consumes the marker without a click', async () => {
  for (const [change, error] of [
    [f => f.context.location.hash = '#/other', /route_changed/],
    [f => f.date.component.props.modelValue = '2026-02-02', /date_model_changed/],
    [f => f.pager.component.props.pageSize = 100, /size_requires_preselection/],
  ]) {
    const f = vue3Fixture();
    f.pager.component.props.pageSize = 200;
    const config = preparedDay('JL275', f.input.value);
    await f.bind(config);
    change(f);
    await assert.rejects(() => f.marker().__vue__.__pmosJilinQuery(config.preparePeriod, 1, 200), error);
    assert.equal(f.marker(), undefined);
    assert.deepEqual(f.actions, []);
  }
});

test('an unavailable numbered page one never falls back to querying from page five', async () => {
  for (const target of [undefined, 'is-disabled']) {
    const f = vue3Fixture();
    selectPage(f, 5);
    f.pager.component.props.pageSize = 200;
    const config = preparedDay('JL275', f.input.value);
    if (target === undefined) f.pageLinks.shift();
    else f.pageLinks[0] = f.number(1, target);
    await f.bind(config);
    await assert.rejects(() => f.marker().__vue__.__pmosJilinQuery(config.preparePeriod, 1, 200), /page_target_unavailable/);
    assert.equal(f.marker(), undefined);
    assert.deepEqual(f.actions, []);
  }
});

async function continuedVue3Page({month = false, withoutInnerPager = false} = {}) {
  const f = month ? monthFixture() : vue3Fixture();
  const binding = month
    ? {...monthControls, dataset: 'JL264', preparePeriod: f.input.value, preparePageSize: 200}
    : preparedDay('JL275', f.input.value);
  const session = {token: 'synthetic-session', period: f.input.value, page: 1, size: 200};
  f.pager.component.props.pageSize = session.size;
  f.pager.component.props.currentPage = 1;
  if (withoutInnerPager) f.pager.component.subTree.children = [];
  await f.bind({...binding, paginationSession: session});
  await f.marker().__vue__.__pmosJilinQuery(session.period, session.page, session.size);
  if (withoutInnerPager) f.pager.component.subTree.children = [f.page];
  f.select = page => {
    f.page.component.props.currentPage = f.pager.component.props.currentPage = page;
    f.pageLinks.splice(0, f.pageLinks.length, ...[1, 2, 3].map(number =>
      f.number(number, number === page ? 'is-active' : '')));
  };
  f.advance = (page, identity = {}, otherBinding = {}) => f.bind({...binding, ...otherBinding,
    paginationNext: {...session, page, ...identity}});
  f.select(1);
  return f;
}

test('a prepared day or compact month turns consecutive native pages without binding query controls again', async () => {
  for (const settings of [{}, {month: true}, {withoutInnerPager: true}]) {
    const f = await continuedVue3Page(settings);
    f.ticks.push(() => assert.fail('continuation waited for date setup'));
    f.elements.button = [];
    assert.equal(await f.advance(3), false);
    assert.equal(await f.advance(2), true);
    assert.equal(await f.advance(2), false);
    f.select(2);
    assert.equal(await f.advance(3), true);
    assert.equal(f.marker(), undefined);
    assert.deepEqual(f.actions, [['query'], ['click-page', 2], ['click-page', 3]]);
  }
});

test('continuation reports a miss before invoking the native pager when the view or query changes', async () => {
  for (const change of [
    f => f.input.value = '2026-02-02',
    f => f.date.component.props.modelValue = '2026-02-02',
    f => f.pager.component.props.pageSize = 100,
    f => f.select(3),
    f => f.context.location.hash += '?changed-query',
    f => f.elements['.el-loading-mask,[aria-busy="true"]'] = [visible()],
    f => f.elements['.el-pagination'].push(visible()),
    f => f.app._vnode.component = {...f.app._vnode.component},
    f => f.pager.component = {...f.pager.component},
    f => f.date.component = {...f.date.component},
    f => f.page.component = {...f.page.component},
    f => f.pageLinks[1] = f.number(2, 'is-disabled'),
  ]) {
    const f = await continuedVue3Page();
    const oldActions = f.actions.length;
    change(f);
    assert.equal(await f.advance(2), false);
    assert.equal(f.actions.length, oldActions);
  }
  const f = await continuedVue3Page();
  assert.equal(await f.advance(2, {token: 'another-token'}), false);
  assert.equal(await f.advance(2, {period: '2026-02-02'}), false);
  assert.equal(await f.advance(2, {size: 100}), false);
  assert.equal(await f.advance(2, {}, {dataset: 'JL299'}), false);
  assert.deepEqual(f.actions, [['query']]);
});

test('an error after invoking a numbered page does not look like a context miss', async () => {
  const f = await continuedVue3Page();
  f.pageLinks[1].click = () => {
    f.actions.push(['click-page', 2]);
    throw Error('jilin_synthetic_click_error');
  };
  await assert.rejects(() => f.advance(2), /synthetic_click_error/);
  assert.equal(await f.advance(2), false);
  assert.deepEqual(f.actions, [['query'], ['click-page', 2]]);
});
