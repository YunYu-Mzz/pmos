import assert from 'node:assert/strict';
import { webcrypto, createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import { runInNewContext } from 'node:vm';

const script = readFileSync(new URL('../provinces/heilongjiang/scripts/heilongjiang_bind_query.js', import.meta.url), 'utf8');

function fixture() {
  const events = [];
  const element = { isConnected: true, getClientRects: () => [1], closest: () => null };
  class Input extends EventTarget {
    constructor() { super(); Object.assign(this, element); this.value = '2030-01-01'; this.placeholder = 'Fixture date'; }
    get value() { return this.current; }
    set value(value) { this.current = value; }
    getAttribute(name) { return name === 'placeholder' ? this.placeholder : null; }

    focus() {}
    blur() {}
    dispatchEvent(event) { events.push(event.type); }
  }
  const field = new Input();
  const owner = { $el: element, $options: { name: 'FixtureView' }, $nextTick: async () => {} };
  const button = { ...element, __vue__: owner, innerText: '查 询', click: () => events.push('query') };
  owner.$el.contains = child => child === button || child === pagerElement;
  owner.$el.querySelectorAll = () => [field];
  const pagerElement = { ...element, matches: () => true };
  const pager = { $el: pagerElement, $options: { name: 'ElPagination' }, pageSize: 20, currentPage: 1,
    pageSizes: [20, 50], $emit: (...args) => events.push(args) };
  pagerElement.__vue__ = pager;
  const location = { pathname: '/fixture/', hash: '#/view' };
  const document = { readyState: 'complete', querySelectorAll(selector) {
    if (selector === '*') return [button, ...(pagerElement.isConnected ? [pagerElement] : [])];
    if (selector === '.el-loading-mask') return [];
    return selector.startsWith('input') ? [field] : button.isConnected ? [button] : [];
  } };
  const context = { location, document, HTMLInputElement: Input, Event, Date, performance, setTimeout,
    getComputedStyle: () => ({ visibility: 'visible' }) };
  const bind = runInNewContext(script, context);
  const args = { dataset: 'HL900', documentPath: '/fixture/', route: '/view', component: null,
    queryText: '查 询', periodKind: 'day', preparePeriod: '2030-02-03', preparePageSize: null,
    dateLabels: ['Fixture date'] };
  return { events, field, bind, args, owner, location, context, button, pagerElement };
}

test('preparation sends no query, then the native click sees the date', async () => {
  const { events, field, bind, args, owner, location } = fixture();
  await bind(args);
  assert.deepEqual(events, []);
  await owner.__pmosHeilongjiangQuery(args.preparePeriod, 1, null);
  assert.equal(field.value, '2030-02-03');
  assert.deepEqual(events, ['input', 'change', 'query']);
  location.hash = '#/different';
  await assert.rejects(owner.__pmosHeilongjiangQuery(args.preparePeriod, 1, null), /query_view_changed/);
  assert.equal(events.length, 3);
});

for (const outcome of ['cleared', 'late reselect', 'missing clear', 'reselected', 'changed date', 'changed type']) {
  test(`the whole-day experiment only queries a cleared native control (${outcome})`, async () => {
    const { args, field, owner, bind, button, events } = fixture();
    const channel = outcome === 'changed type';
    const type = { $options: { name: 'ElSelect' }, $el: { ...button },
      value: 'fixture type', options: [{ value: 'fixture type' }, { value: 'other type' }] };
    const clear = { ...button, click() {
      events.push('native clear');
      if (outcome !== 'reselected') select.value = '';
      if (outcome === 'changed date') field.value = '2026-10-30';
      if (channel) type.value = 'other type';
    } };
    const select = { $options: { name: 'ElSelect' },
      $el: { ...button, querySelectorAll: () => outcome === 'missing clear' ? [] : [clear] },
      value: 'fixture selection', options: ['fixture selection', 'second', 'third'].map(value => ({value})),
      clearable: true, $nextTick: async () => {} };
    owner.$children = channel ? [select, type] : [select];
    const day = '2026-10-31';
    const candidate = { ...args, dataset: channel ? 'HL022W' : 'HL024WE', preparePeriod: day,
      prepareWholeDay: channel ? {retainedDataType: 'fixture type'} : {node: true} };
    if (outcome === 'cleared') {
      await bind(candidate);
      assert.deepEqual(events, ['input', 'change', 'native clear']);
      await owner.__pmosHeilongjiangQuery(day, 1, null);
      await assert.rejects(owner.__pmosHeilongjiangQuery(day, 1, null), /query_argument_changed/);
      assert.deepEqual(events, ['input', 'change', 'native clear', 'query']);
    } else if (outcome === 'late reselect') {
      await bind(candidate);
      select.value = 'fixture selection';
      await assert.rejects(owner.__pmosHeilongjiangQuery(day, 1, null), /query_whole_day_clear_not_applied/);
    } else {
      await assert.rejects(bind(candidate), /query_whole_day_clear_/);
      assert.ok(!events.includes('query'));
    }
  });
}

test('a size change or a new page each invokes one native pager action', async () => {
  const { events, bind, args, owner } = fixture();
  await bind({ ...args, periodKind: 'snapshot', preparePeriod: null, preparePageSize: 50 });
  await owner.__pmosHeilongjiangQuery(null, 1, 50);
  assert.deepEqual(events, [['size-change', 50]]);
  await bind({ ...args, periodKind: 'snapshot', preparePeriod: null, preparePageSize: 20 });
  await owner.__pmosHeilongjiangQuery(null, 2, 20);
  assert.deepEqual(events, [['size-change', 50], ['current-change', 2]]);
});

test('encrypted directories use the query button on a ready first page', async () => {
  const { events, bind, args, owner } = fixture();
  owner.queryParam = { pageInfo: { pageSize: 20, pageNum: 1 } };
  owner.queryData = () => events.push('model');
  await bind({ ...args, periodKind: 'snapshot', preparePeriod: null, preparePageSize: 20, wirePageFields: null });
  assert.deepEqual(events, []);
  await owner.__pmosHeilongjiangQuery(null, 1, 20);
  assert.deepEqual(events, ['query']);
  await owner.__pmosHeilongjiangQuery(null, 2, 20);
  assert.deepEqual(events, ['query', 'model']);
  assert.equal(owner.queryParam.pageInfo.pageNum, 2);
});

test('binding prefers the recorded ARIA text over a separate HTML label', async () => {
  const { events, field, bind, args, owner } = fixture();
  field.labels = [{ textContent: 'Different HTML label' }];
  field.getAttribute = name => name === 'aria-label' ? 'Fixture date' : null;
  await bind({ ...args, queryText: '查  询' });
  await owner.__pmosHeilongjiangQuery(args.preparePeriod, 1, null);
  assert.deepEqual(events, ['input', 'change', 'query']);
});

test('the query waits for the native date picker model even if its inner input already displays the date', async () => {
  const { events, field, bind, args, owner } = fixture();
  const picker = {
    $options: { name: 'ElDatePicker' }, $el: { contains: child => child === field },
    value: '2030-01-01', valueFormat: 'yyyy-MM-dd', $listeners: { input: () => {} },
    $emit(event, value) { events.push(event); this.pendingValue = value; },
    async $nextTick() { this.value = this.pendingValue; },
  };
  owner.$children = [picker];
  field.value = args.preparePeriod;
  await bind(args);
  assert.deepEqual(events, []);

  const updateModel = picker.$nextTick;
  picker.$nextTick = async () => {};
  await assert.rejects(owner.__pmosHeilongjiangQuery(args.preparePeriod, 1, null), /query_date_not_applied/);
  assert.deepEqual(events, ['input']);

  picker.$nextTick = updateModel;
  await owner.__pmosHeilongjiangQuery(args.preparePeriod, 1, null);
  assert.equal(picker.value, args.preparePeriod);
  assert.deepEqual(events, ['input', 'input', 'query']);
});

test('a month query uses the native picker model before querying the selected month', async () => {
  const { events, field, bind, owner, button, args } = fixture();
  const period = '2030-10';
  const picker = {
    $options: { name: 'ElDatePicker' }, type: 'month', $el: { contains: child => child === field },
    $listeners: { input: () => {} },
    value: new Date(2030, 10, 1),
    $emit(event, value) { events.push(event); this.pendingValue = value; },
    async $nextTick() {},
  };
  owner.$children = [picker];
  // The text can already show the requested month while the query model still has November.
  field.value = period;
  button.click = () => events.push({ date: String(picker.value.getFullYear()) + '-' +
    String(picker.value.getMonth() + 1).padStart(2, '0') });
  await bind({ ...args, periodKind: 'month', preparePeriod: period });
  await assert.rejects(owner.__pmosHeilongjiangQuery(period, 1, null), /query_date_not_applied/);
  assert.deepEqual(events, ['input']);
  picker.$nextTick = async function () { this.value = this.pendingValue; };
  await owner.__pmosHeilongjiangQuery(period, 1, null);
  assert.deepEqual(events, ['input', 'input', { date: '2030-10' }]);
});

function datedOptionsFixture(names, { stale = false, duplicateList = false, useFetch = false,
  fieldName = 'dataName', replyField = fieldName, queryField = 'dataName', withPicker = true,
  listDate, refreshChoice, refreshedNames = names, secondNames = names, unfinishedSecond = false } = {}) {
  const { field, args, context, owner, button, events } = fixture();
  const path = `/fixture/report/${fieldName === 'NAME' ? 'NameList' : 'DataNameList'}`;
  args.dateOptionListPath = path;
  args.dateOptionValueField = fieldName;
  context.location.origin = 'https://fixture.invalid';
  context.location.href = `${context.location.origin}/fixture/#/view`;
  let now = 0;
  class KeyboardEvent extends Event {
    constructor(type, args) { super(type, args); Object.assign(this, { key: args.key, keyCode: args.keyCode }); }
  }
  Object.assign(context, { URL, KeyboardEvent, performance: { now: () => now }, setTimeout(resolve, ms) { now += ms; resolve(); } });
  const select = {
    $options: { name: 'ElSelect' }, $el: { ...button, __vue__: undefined },
    options: [], value: null, $nextTick: async () => {},
  };
  const option = value => ({ value, selectOptionClick() {
    select.value = value;
    if (value === refreshChoice) requestList(picker.value, refreshedNames);
  } });
  if (stale) {
    select.options = [option('old fixture value')];
    select.value = select.options[0].value;
  }
  const picker = {
    $options: { name: 'ElDatePicker' }, $el: { contains: child => child === field },
    value: field.value, valueFormat: 'yyyy-MM-dd', $listeners: { input() {} },
    $emit() { assert.fail('date changes must commit through the visible input'); }, $nextTick: async () => {},
  };
  owner.$children = withPicker ? [picker, select] : [select];
  const response = values => ({ status: 0, data: values.map(name => ({ [replyField]: name })) });
  const render = values => {
    if (!stale) select.options = values.map(option);
  };
  class Xhr {
    open(method, url) { this.method = method; this.url = url; }
    addEventListener(event, callback) {
      assert.equal(event, 'loadend');
      this.finish = callback;
    }
    send(body) {
      events.push(['list', this.method, this.url, JSON.parse(body).date]);
      if (this.unfinished) return;
      queueMicrotask(() => {
        this.status = 200;
        this.response = JSON.stringify(response(this.values));
        this.finish?.();
        render(this.values);
      });
    }
  }
  const fetch = async (url, { method, body, values, unfinished }) => {
    events.push(['list', method, url, JSON.parse(body).date]);
    if (unfinished) return new Promise(() => {});
    render(values);
    return { status: 200, clone: () => ({ json: async () => response(values) }) };
  };
  const open = Xhr.prototype.open;
  const send = Xhr.prototype.send;
  context.XMLHttpRequest = Xhr;
  context.window = Object.assign(new EventTarget(), { fetch });
  const requestList = (date, values, unfinished = false) => {
    const body = JSON.stringify({ date });
    if (useFetch) {
      void context.window.fetch(path, { method: 'POST', body, values, unfinished });
    } else {
      const xhr = new Xhr();
      xhr.values = values;
      xhr.unfinished = unfinished;
      xhr.open('POST', path);
      xhr.send(body);
    }
  };
  let changed = false;
  field.dispatchEvent = event => {
    EventTarget.prototype.dispatchEvent.call(field, event);
    const { type, key, keyCode } = event;
    if (type === 'input') {
      changed = field.value !== picker.value;
      return;
    }
    if (!changed || type !== 'keydown' || key !== 'Tab' || keyCode !== 9) return;
    changed = false;
    picker.value = field.value;
    requestList(listDate ?? picker.value, names);
    if (duplicateList) requestList(listDate ?? picker.value, secondNames, unfinishedSecond);
  };
  button.click = () => events.push(['query', { date: picker.value, [queryField]: select.value }]);
  return { args, owner, events, path, field, select, context, bind: runInNewContext(script, context),
    restored() {
      assert.equal(Xhr.prototype.open, open);
      assert.equal(Xhr.prototype.send, send);
      assert.equal(context.window.fetch, fetch);
    } };
}

for (const useFetch of [false, true]) {
  test(`a date change reloads options before the only target query (${useFetch ? 'fetch' : 'XHR'})`, async () => {
    const { args, owner, events, path, bind, restored } = datedOptionsFixture(['first fixture value'], { useFetch });
    await bind(args);
    restored();
    assert.deepEqual(events, [['list', 'POST', path, args.preparePeriod]]);
    owner.__pmosHeilongjiangQuery(args.preparePeriod, 1, null);
    assert.throws(() => owner.__pmosHeilongjiangQuery(args.preparePeriod, 1, null), /query_argument_changed/);
    assert.deepEqual(events, [['list', 'POST', path, args.preparePeriod],
      ['query', { date: args.preparePeriod, dataName: 'first fixture value' }]]);
  });
}

test('an empty list stops before query even when the old option is still selected', async () => {
  const { args, owner, events, path, bind, restored } = datedOptionsFixture([], { stale: true });
  await assert.rejects(bind(args), /query_option_list_empty/);
  restored();
  assert.deepEqual(events, [['list', 'POST', path, args.preparePeriod]]);
  assert.equal(owner.__pmosHeilongjiangQuery, undefined);
});

for (const dataset of ['HL014', 'HL063']) {
  test(`${dataset} reads uppercase NAME and queries only the native first option`, async () => {
    const options = ['first fixture name', 'second fixture name'];
    const { args, owner, events, path, bind, restored } = datedOptionsFixture(options,
      { fieldName: 'NAME', queryField: 'name' });
    await bind({ ...args, dataset });
    restored();
    assert.throws(() => owner.__pmosHeilongjiangQuery('2030-02-04', 1, null), /query_argument_changed/);
    owner.__pmosHeilongjiangQuery(args.preparePeriod, 1, null);
    assert.deepEqual(events, [['list', 'POST', path, args.preparePeriod],
      ['query', { date: args.preparePeriod, name: options[0] }]]);
  });
}

test('a scoped date-dependent query selects the requested wire value instead of the first option', async () => {
  const { args, owner, events, path, bind, restored } = datedOptionsFixture(['first', 'second']);
  await bind({ ...args, prepareOptionValue: 'second' });
  restored();
  owner.__pmosHeilongjiangQuery(args.preparePeriod, 1, null);
  assert.deepEqual(events, [['list', 'POST', path, args.preparePeriod],
    ['query', { date: args.preparePeriod, dataName: 'second' }]]);
});

const datedMenu = 'a'.repeat(64);
const datedEpoch = 'a'.repeat(32);

for (const useFetch of [false, true]) {
  test(`three same-day scopes use one observed list (${useFetch ? 'fetch' : 'XHR'})`, async () => {
    const names = ['first', 'second', 'third'];
    const { args, owner, events, path, bind, restored } = datedOptionsFixture(names, { useFetch });
    for (const name of names) {
      await bind({ ...args, menuIdentitySha256: datedMenu, datedOptionEpoch: datedEpoch, prepareOptionValue: name });
      restored();
      owner.__pmosHeilongjiangQuery(args.preparePeriod, 1, null);
    }
    assert.deepEqual(events, [['list', 'POST', path, args.preparePeriod],
      ...names.map(dataName => ['query', { date: args.preparePeriod, dataName }])]);
  });
}

test('changing the day loads new evidence including when returning to the old day', async () => {
  const { args, owner, events, path, bind, restored } = datedOptionsFixture(['first', 'second']);
  const days = [args.preparePeriod, '2030-02-04', args.preparePeriod];
  for (const preparePeriod of days) {
    const result = await bind({ ...args, preparePeriod, menuIdentitySha256: datedMenu,
      datedOptionEpoch: datedEpoch, prepareOptionValue: 'second' });
    assert.equal(result, true);
    owner.__pmosHeilongjiangQuery(preparePeriod, 1, null);
  }
  restored();
  assert.deepEqual(events.filter(([kind]) => kind === 'list'), days.map(day => ['list', 'POST', path, day]));
});

for (const change of ['document', 'route', 'mount', 'menu', 'portal visit', 'date editor', 'option value', 'option order', 'option count']) {
  test(`same-day reuse is revoked when the ${change} changes`, async () => {
    const { args, owner, events, path, field, select, context, bind, restored } =
      datedOptionsFixture(['first', 'second', 'third']);
    const scoped = { ...args, menuIdentitySha256: datedMenu, datedOptionEpoch: datedEpoch, prepareOptionValue: 'first' };
    await bind(scoped);
    owner.__pmosHeilongjiangQuery(args.preparePeriod, 1, null);
    const next = { ...scoped, prepareOptionValue: 'second' };
    if (change === 'document') context.document = { ...context.document };
    if (change === 'route') context.window.dispatchEvent(new Event('hashchange'));
    if (change === 'mount') owner.$el = { ...owner.$el };
    if (change === 'menu') next.menuIdentitySha256 = 'b'.repeat(64);
    if (change === 'portal visit') next.datedOptionEpoch = 'b'.repeat(32);
    if (change === 'date editor') field.dispatchEvent(new Event('input'));
    if (change === 'option value') select.options[0].value = 'changed';
    if (change === 'option order') select.options.reverse();
    if (change === 'option count') select.options.pop();
    await assert.rejects(bind(next), /query_option_list_not_confirmed/);
    assert.equal(owner.__pmosHeilongjiangQuery, undefined);
    restored();
    assert.deepEqual(events, [['list', 'POST', path, args.preparePeriod],
      ['query', { date: args.preparePeriod, dataName: 'first' }]]);
  });
}

test('reused options are checked again before the native target click', async () => {
  const { args, owner, events, select, bind } = datedOptionsFixture(['first', 'second']);
  const scoped = { ...args, menuIdentitySha256: datedMenu, datedOptionEpoch: datedEpoch, prepareOptionValue: 'first' };
  await bind(scoped);
  await bind({ ...scoped, prepareOptionValue: 'second' });
  select.options.reverse();
  assert.throws(() => owner.__pmosHeilongjiangQuery(args.preparePeriod, 1, null), /query_argument_changed/);
  assert.equal(events.length, 1);
});

test('a missing or repeated value in the date list cannot arm a scoped query', async () => {
  for (const names of [['first'], ['first', 'second', 'second']]) {
    const { args, owner, events, path, bind, restored } = datedOptionsFixture(names);
    await assert.rejects(bind({ ...args, prepareOptionValue: 'second' }),
      names.length === 1 ? /query_option_not_listed/ : /query_option_control_changed/);
    restored();
    assert.equal(owner.__pmosHeilongjiangQuery, undefined);
    assert.deepEqual(events, [['list', 'POST', path, args.preparePeriod]]);
  }
});

test('static select changes before the query is bound and revalidates the wire value before clicking', async () => {
  for (const disabled of [false, true]) {
    const { args, owner, events, bind, button, field } = fixture();
    const select = { $options: { name: 'ElSelect' }, $el: { ...button }, value: 'first',
      $nextTick: async () => {} };
    const option = { value: 'second', label: 'Fixture display label', selectOptionClick() {
      assert.equal(owner.__pmosHeilongjiangQuery, undefined);
      select.value = this.value;
      events.push('native select');
    } };
    select.options = [{ value: 'first' }, option];
    owner.$children = [select];
    button.click = () => events.push(['query', field.value, select.value]);
    await bind({ ...args, prepareOptionValue: 'second' });
    assert.deepEqual(events, ['input', 'change', 'native select']);
    option.disabled = disabled;
    const query = owner.__pmosHeilongjiangQuery;
    if (disabled) {
      await assert.rejects(query(args.preparePeriod, 1, null), /query_option_control_changed/);
      assert.equal(events.some(event => Array.isArray(event)), false);
    } else {
      await query(args.preparePeriod, 1, null);
      await assert.rejects(query(args.preparePeriod, 1, null), /query_argument_changed/);
      assert.deepEqual(events.filter(Array.isArray), [['query', args.preparePeriod, 'second']]);
    }
  }
});

test('HL006 leaves the target unarmed when its static option is absent', async () => {
  const { args, owner, events, bind, button } = fixture();
  owner.$children = [{ $options: { name: 'ElSelect' }, $el: { ...button }, value: null,
    options: [{ value: 'fixture other' }], $nextTick: async () => {} }];
  await assert.rejects(bind({ ...args, dataset: 'HL006', prepareOptionValue: 'fixture expected' }),
    /query_option_control_changed/);
  assert.equal(owner.__pmosHeilongjiangQuery, undefined);
  assert.deepEqual(events, ['input', 'change']);
});

test('a visible date editor without exposed Vue picker metadata still verifies the reloaded list', async () => {
  const { args, owner, events, path, bind, restored } = datedOptionsFixture(['fixture choice'], { withPicker: false });
  await bind(args);
  restored();
  owner.__pmosHeilongjiangQuery(args.preparePeriod, 1, null);
  assert.deepEqual(events, [['list', 'POST', path, args.preparePeriod],
    ['query', { date: args.preparePeriod, dataName: 'fixture choice' }]]);
});

test('matching options from a list for the wrong day cannot arm the query', async () => {
  const listDate = '2030-01-01';
  for (const useFetch of [false, true]) {
    const { args, owner, events, path, bind, restored } = datedOptionsFixture(['fixture choice'], { listDate, useFetch });
    await assert.rejects(bind(args), /query_option_list_not_confirmed/);
    restored();
    assert.deepEqual(events, [['list', 'POST', path, listDate]]);
    assert.equal(owner.__pmosHeilongjiangQuery, undefined);
  }
});

test('HL063 refuses a list when the configured field is absent', async () => {
  const { args, owner, events, path, bind, restored } = datedOptionsFixture(['first fixture name'],
    { fieldName: 'NAME', replyField: 'name', queryField: 'name' });
  await assert.rejects(bind({ ...args, dataset: 'HL063' }), /query_option_list_not_confirmed/);
  restored();
  assert.deepEqual(events, [['list', 'POST', path, args.preparePeriod]]);
  assert.equal(owner.__pmosHeilongjiangQuery, undefined);
});

test('a repeated list or a list that never reached the control prevents the target query', async () => {
  for (const [options, count] of [[{ duplicateList: true }, 2], [{ stale: true }, 1]]) {
    const { args, owner, events, path, bind, restored } = datedOptionsFixture(['first fixture value'], options);
    await assert.rejects(bind(args), /query_option_list_not_confirmed/);
    restored();
    assert.deepEqual(events, Array(count).fill(['list', 'POST', path, args.preparePeriod]));
    assert.equal(owner.__pmosHeilongjiangQuery, undefined);
  }
});

for (const [dataset, useFetch] of [['HL051', false], ['HL052', true]]) {
  test(`${dataset} confirms two identical replies and a native refresh across three same-day choices`, async () => {
    const names = ['fixture first', 'fixture second', 'fixture third'];
    const { args, owner, events, path, bind, restored } = datedOptionsFixture(names, {
      duplicateList: true, useFetch, refreshChoice: names[1],
    });
    const binding = { ...args, dataset, menuIdentitySha256: datedMenu, datedOptionEpoch: datedEpoch };
    for (const [index, value] of names.entries()) {
      await bind(index === 0 ? binding : { ...binding, prepareOptionValue: value });
      restored();
      owner.__pmosHeilongjiangQuery(args.preparePeriod, 1, null);
    }
    const list = ['list', 'POST', path, args.preparePeriod];
    const query = dataName => ['query', { date: args.preparePeriod, dataName }];
    assert.deepEqual(events, [list, list, query(names[0]), list, query(names[1]), query(names[2])]);
  });
}

test('HL052 refuses conflicting or unfinished native list requests', async () => {
  for (const config of [{ duplicateList: true, secondNames: [] }, { duplicateList: true, unfinishedSecond: true },
    { refreshChoice: 'fixture first', refreshedNames: ['different fixture'] }]) {
    const { args, owner, events, bind, restored } = datedOptionsFixture(['fixture first'], config);
    await assert.rejects(bind({ ...args, dataset: 'HL052' }), /query_option_list_not_confirmed/);
    restored();
    assert.equal(owner.__pmosHeilongjiangQuery, undefined);
    assert.deepEqual(events.map(event => event[0]), ['list', 'list']);
  }
});

test('portal readiness waits for the document, query button and date field', () => {
  const { events, context, field, button, args, owner } = fixture();
  const ready = runInNewContext(process.env.PMOS_REPORT_READY_JS, context);
  context.document.readyState = 'interactive';
  assert.equal(ready(args), false);
  context.document.readyState = 'complete';
  button.isConnected = false;
  assert.equal(ready(args), false);
  button.isConnected = true;
  field.readOnly = true;
  assert.equal(ready(args), false);
  field.readOnly = false;
  assert.equal(ready(args), true);
  assert.equal(owner.__pmosHeilongjiangQuery, undefined);
  assert.deepEqual(events, []);
});

test('portal readiness diagnostics report the actual predicate without touching filters', async () => {
  const { events, context, field, button, args } = fixture();
  const ready = runInNewContext(process.env.PMOS_REPORT_READY_JS, context);
  const selection = runInNewContext(process.env.PMOS_REPORT_SELECTION_DIAGNOSTIC_JS, context);
  const diagnostic = { ...args, diagnose: true };
  context.document.readyState = 'interactive';
  assert.equal(ready(diagnostic), 'document_loading');
  context.document.readyState = 'complete';
  button.isConnected = false;
  assert.equal(ready(diagnostic), 'query_button_missing');
  button.isConnected = true;
  field.readOnly = true;
  assert.equal(ready(diagnostic), 'date_controls_uneditable');
  const snapshot = await selection(args);
  assert.equal(snapshot.loading_mask_visible, false);
  assert.equal('visible_target_component_count' in snapshot, false);
  assert.equal((await selection({ ...args, component: 'DifferentView' })).visible_target_component_count, 0);
  assert.deepEqual(events, []);
});

test('disclosure readiness waits for a pager inside the selected view', () => {
  const { events, context, pagerElement, args, owner, button } = fixture();
  const ready = runInNewContext(process.env.PMOS_REPORT_READY_JS, context);
  const list = { ...args, component: 'FixtureView', periodKind: 'snapshot', dateLabels: [], preparePageSize: 20 };
  pagerElement.isConnected = false;
  assert.equal(ready(list), false);
  pagerElement.isConnected = true;
  owner.$el.contains = child => child === button;
  assert.equal(ready(list), false);
  owner.$el.contains = child => child === button || child === pagerElement;
  assert.equal(ready(list), true);
  assert.deepEqual(events, []);
});

test('disclosure selection finds a nested view and requires its exact menu identity', () => {
  const { context, owner, button, events } = fixture();
  const active = runInNewContext(process.env.PMOS_ACTIVE_JS, context);
  const params = { disclosure: true, component: 'FixtureView', menuId: 'fixture-menu' };
  const root = { $children: [owner] };
  button.__vue__ = { $root: root };
  owner.viewId = 'fixture-other';
  assert.equal(active(params), false);
  owner.viewId = params.menuId;
  assert.equal(active(params), true);
  root.$children.push({ ...owner });
  assert.equal(active(params), false);
  assert.deepEqual(events, []);
});

test('the HL236 snapshot calls the selected directory model with the bound page and size', async () => {
  const { events, context, args, owner, bind } = fixture();
  const spec = JSON.parse(readFileSync(new URL('../provinces/heilongjiang/datasets/HL236.json', import.meta.url), 'utf8'));
  const { component, preparePageSize, periodKind, wirePageFields } = spec.request.prepare[0].args;
  const ready = runInNewContext(process.env.PMOS_REPORT_READY_JS, context);
  const list = { ...args, component, periodKind, wirePageFields, dateLabels: [], preparePeriod: null, preparePageSize };
  owner.$options.name = list.component;
  owner.queryParam = { pageInfo: { pageNum: 1, pageSize: 20 } };
  owner.queryData = () => events.push({ ...owner.queryParam.pageInfo });
  assert.equal(ready(list), true);
  await bind(list);
  assert.deepEqual(events, []);
  await owner.__pmosHeilongjiangQuery(null, 3, list.preparePageSize);
  assert.deepEqual(events, [{ pageNum: 3, pageSize: 20 }]);
});

for (const situation of ['correct', 'old model', 'before configuration', 'configuration not recorded', 'remounted']) {
  test(`HL081 → HL082 authorizes only the mounted native sender (${situation})`, async () => {
    const { context, owner, args, events } = fixture();
    const ready = runInNewContext(process.env.PMOS_REPORT_READY_JS, context);
    const sha = value => createHash('sha256').update(value).digest('hex');
    const model = {columnId: 'fixture-HL082', unrelated: 'not part of the contract'};
    const previous = {columnId: 'fixture-HL081'};
    const expected = sha('{"columnId":"fixture-HL082"}');
    const binding = { ...args, dataset: 'HL082', component: 'FixtureView', periodKind: 'snapshot',
      dateLabels: [], preparePeriod: null, preparePageSize: 20, queryAudit: true,
      directoryOwnership: {adapter: 'fixtureNativeSender', modelFields: ['columnId'], targetPath: '/fixture/target'} };
    Object.assign(context, {crypto: webcrypto, URL, TextEncoder});
    context.location.href = 'https://fixture.invalid/fixture/#/view';
    context.location.origin = 'https://fixture.invalid';
    const mount = ready(binding).mount;
    const proof = {binding: 'fixtureBinding', token: 'token', mount,
      ownership: {generation: 'generation', configurationPath: '/fixture/config'}};
    const body = '{"native":"密文"}';
    context.window = { async fixtureBinding(token, action, value) {
      assert.equal(token, proof.token);
      assert.equal(value.mount, mount);
      assert.equal(value.generation, 'generation');
      assert.equal(value.model_sha256, expected);
      events.push(action);
      if (action === 'ownership_request') {
        assert.equal(value.configuration_body_sha256, sha('native config'));
        assert.equal(value.body_sha256, sha(body));
        assert.equal(value.url_sha256, sha('https://fixture.invalid/fixture/target?native=1'));
        return situation !== 'configuration not recorded';
      }
      return true;
    }};
    owner.fixtureNativeSender = {
      readQueryModel: () => model,
      async invoke({configurationApplied, sendTarget, page, size}) {
        assert.equal(page, 1);
        assert.equal(size, 20);
        if (situation !== 'before configuration') {
          events.push('native config applied');
          configurationApplied({url: '/fixture/config', body: 'native config'});
        }
        if (situation === 'remounted') owner.$el = {...owner.$el};
        return sendTarget({url: '/fixture/target?native=1', body,
          queryModel: situation === 'old model' ? previous : model,
          send: (url, bytes) => events.push(['wire', url, bytes])});
      }
    };
    await runInNewContext(script, context)({...binding, pmosQueryAudit: proof});
    const query = owner.__pmosHeilongjiangQuery(null, 1, 20);
    if (situation === 'correct') {
      await query;
      assert.deepEqual(events, ['ownership_begin', 'native config applied', 'ownership_request',
        ['wire', 'https://fixture.invalid/fixture/target?native=1', body]]);
    } else {
      await assert.rejects(query, /query_(hook_unavailable|view_changed)/);
      assert.equal(events.some(Array.isArray), false);
    }
  });
}

// Synthetic report controls and native list requests, with no browser or network.
function channelFixture({sameDay = false, refreshDate = true, refreshType = false, wrongDay = false,
  omitCorridor = false, empty = false, busy = false, requested = true, dataset = 'HL022',
  twoWaves = false, noFinalPair = false, responseDelays = [], applyDelay = 0, lateReplacement = false,
  changeBeforeQuery = false} = {}) {
  const {args, field, owner, events, context, button} = fixture();
  const secondDate = new field.constructor();
  const period = args.preparePeriod;
  const typeA = 'fixture type A', typeB = 'fixture type B', requestedCorridor = 'fixture corridor';
  const initial = sameDay ? period : '2030-02-04';
  const dateEdits = [], lists = [], queries = [], diagnostic = [], actions = [];
  const scheduled = [];
  let clock = 0;
  const later = (delay, fn) => scheduled.push({when: clock + delay, fn});
  const querySelectorAll = context.document.querySelectorAll;
  context.document.querySelectorAll = selector => selector.startsWith('input')
    ? [field, secondDate] : querySelectorAll.call(context.document, selector);
  Object.assign(context.location, {origin: 'https://fixture.invalid', href: 'https://fixture.invalid/fixture/#/view'});
  const makeSelect = () => ({$el: {...button}, $options: {name: 'ElSelect'}, $nextTick: async () => {}, options: []});
  const type = makeSelect(), corridor = makeSelect();
  type.value = refreshType ? typeA : typeB;
  corridor.value = 'retained corridor';
  const requestedValue = requested ? requestedCorridor : 'different corridor';
  const fill = (select, values, handler) => {
    select.options = values.map(value => ({value, selectOptionClick() {
      select.value = value;
      handler?.();
    }}));
  };
  const path = '/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport' + (dataset === 'HL022' ? '023' : '031');
  class XHR extends EventTarget {
    open(_method, url) { this.kind = url.endsWith('DataTypeList') ? 'type' : 'corridor'; }
    send(body) {
      const kind = this.kind;
      const days = JSON.parse(body);
      const sequence = lists.length;
      lists.push({kind, days, sent: clock});
      later(responseDelays[sequence] ?? (kind === 'type' ? 200 : 400), () => {
        this.status = 200;
        const values = empty ? [] : kind === 'type' ? [typeA, typeB] :
          [applyDelay && (days.date !== period || days.mdate !== period) ? 'stale corridor' : requestedValue];
        this.response = JSON.stringify({status: 0, data: kind === 'type' ? values.map(data_type => ({data_type}))
          : values.map(corridor => ({corridor}))});
        this.dispatchEvent(new Event('loadend'));
        actions.push(['response ' + kind, clock]);
        const apply = () => {
          if (kind === 'type') fill(type, values, changedType);
          else fill(corridor, values, () => actions.push(['choose corridor', clock]));
          actions.push(['mounted ' + kind, clock]);
        };
        if (applyDelay && kind === 'corridor' && days.date === period && days.mdate === period) later(applyDelay, apply);
        else apply();
      });
    }
  }
  function request(kind, date, mdate, dataType = null) {
    const xhr = new XHR();
    xhr.open('POST', path + (kind === 'type' ? 'DataTypeList' : 'CorridorList'));
    xhr.send(JSON.stringify({date, mdate, corridor: null, dataType}));
  }
  function changedType() {
    actions.push(['choose type', clock]);
    if (refreshType) later(150, () => request('corridor', period, period, typeB));
  }
  const pickers = [field, secondDate].map((input, index) => {
    input.value = initial;
    const picker = {$el: {contains: child => child === input}, $options: {name: 'ElDatePicker'},
      $listeners: {input: true}, valueFormat: 'yyyy-MM-dd', value: initial, $nextTick: async () => {},
      $emit() { assert.fail('date must use the native editor'); }};
    input.dispatchEvent = event => {
      events.push(event.type);
      if (event.type !== 'keydown') return;
      assert.equal(event.key, 'Tab');
      picker.value = input.value;
      dateEdits.push(index);
      if (refreshDate && (index === 1 || twoWaves) && !(noFinalPair && index === 1)) {
        const sendDay = wrongDay ? initial : field.value;
        const sendMday = wrongDay ? initial : secondDate.value;
        request('type', sendDay, sendMday);
        if (!omitCorridor) request('corridor', sendDay, sendMday);
        if (lateReplacement && index === 1) later(1000, () => request('corridor', period, initial));
      }
    };
    return picker;
  });
  fill(type, empty ? [] : [typeA, typeB], changedType);
  // A stale mounted corridor has the requested value. Selection must still
  // wait for the fresh response when dates or type caused a list request.
  fill(corridor, empty ? [] : [applyDelay ? 'stale corridor' : requestedCorridor], () => actions.push(['choose corridor', clock]));
  if (busy) corridor.loading = true;
  owner.$children = [type, corridor, ...pickers];
  Object.assign(context, {URL, XMLHttpRequest: XHR, KeyboardEvent: class {
    constructor(type, attrs) { this.type = type; Object.assign(this, attrs); }
  }, window: {recordFixture: async (...values) => diagnostic.push(values)}, performance: {now: () => clock},
    setTimeout(callback, delay) {
      clock += delay;
      for (const job of scheduled.filter(job => job.when <= clock)) {
        scheduled.splice(scheduled.indexOf(job), 1);
        job.fn();
      }
      queueMicrotask(callback);
    }});
  const scope = {dataType: typeB, corridor: requestedCorridor};
  button.click = () => queries.push({date: field.value, mdate: secondDate.value, corridor: corridor.value, dataType: type.value});
  const scoped = {...args, dataset, dateLabels: ['Fixture date', 'Fixture date'], channelTypeValues: [typeA, typeB],
    prepareChannelScope: scope, channelDateDiagnostic: {binding: 'recordFixture', token: 'fixture-token'}};
  return {owner, diagnostic, queries, lists, dateEdits, actions, period, scope, clock: () => clock,
    async prepare() {
      await runInNewContext(script, context)(scoped);
      if (changeBeforeQuery) fill(corridor, [requestedCorridor, 'unproved corridor']);
    }};
}

for (const cfg of [{}, {sameDay: true}, {sameDay: true, refreshType: true}, {refreshType: true, dataset: 'HL030'}]) {
  test(`channel date and type preparation reaches a proved selection (${JSON.stringify(cfg)})`, async () => {
    const f = channelFixture(cfg);
    await f.prepare();
    assert.deepEqual(f.queries, []);
    assert.deepEqual(f.dateEdits, cfg.sameDay ? [] : [0, 1]);
    assert.equal(f.lists.length, (cfg.sameDay ? 0 : 2) + (cfg.refreshType ? 1 : 0));
    for (const request of f.lists) assert.deepEqual([request.days.date, request.days.mdate], [f.period, f.period]);
    if (!cfg.sameDay || cfg.refreshType) {
      const last = f.actions.findLastIndex(([action]) => action.startsWith('response '));
      assert.ok(last < f.actions.findIndex(([action]) => action === 'choose corridor'));
    }
    assert.deepEqual(f.diagnostic, [['fixture-token', Boolean(cfg.sameDay), !cfg.sameDay]]);
    await f.owner.__pmosHeilongjiangQuery(f.period, 1, null);
    assert.deepEqual(f.queries, [{date: f.period, mdate: f.period, ...f.scope}]);
  });
}

for (const [cfg, code, sawLists] of [
  [{refreshDate: false}, 'control_changed', false],
  [{omitCorridor: true}, 'control_changed', true],
  [{wrongDay: true, empty: true}, 'control_changed', true],
  [{empty: true}, 'list_empty', true],
  [{sameDay: true, empty: true}, 'list_empty', false],
  [{sameDay: true, busy: true}, 'control_changed', false],
  [{requested: false}, 'not_listed', true],
]) {
  test(`channel preparation refuses an unproved selection (${JSON.stringify(cfg)})`, async () => {
    const f = channelFixture(cfg);
    await assert.rejects(f.prepare(), new RegExp(`heilongjiang_query_option_${code}`));
    assert.deepEqual(f.diagnostic, [['fixture-token', Boolean(cfg.sameDay), sawLists]]);
    assert.equal(f.owner.__pmosHeilongjiangQuery, undefined);
    assert.deepEqual(f.queries, []);
    if (code === 'control_changed') assert.equal(f.clock(), 60_000);
  });
}

for (const [responseDelays, expected] of [
  [[5_800, 12_600, 19_500, 26_400], 26_400],
  [[39_300, 34_100, 27_000, 35_500], 39_300],
]) {
  test(`channel waits for the latest dated pair and all requests to settle (${expected} ms)`, async () => {
    const f = channelFixture({twoWaves: true, responseDelays});
    await f.prepare();
    assert.deepEqual(f.lists.map(r => [r.days.date === f.period, r.days.mdate === f.period]),
      [[true, false], [true, false], [true, true], [true, true]]);
    assert.equal(f.clock(), expected);
    assert.deepEqual(f.actions.find(([action]) => action === 'choose corridor'), ['choose corridor', expected]);
    assert.deepEqual(f.queries, []);
    await f.owner.__pmosHeilongjiangQuery(f.period, 1, null);
    assert.deepEqual(f.queries, [{date: f.period, mdate: f.period, ...f.scope}]);
  });
}

test('channel waits until the returned corridor list is applied to the control', async () => {
  const f = channelFixture({twoWaves: true, responseDelays: [5_800, 12_600, 19_500, 26_400], applyDelay: 400,
    // A native type change can refresh the corridor again under the same deadline.
    refreshType: true});
  await f.prepare();
  assert.ok(f.clock() >= 26_800 && f.clock() < 29_000);
  const mounted = f.actions.findLastIndex(([action]) => action === 'mounted corridor');
  assert.ok(mounted < f.actions.findIndex(([action]) => action === 'choose corridor'));
  await f.owner.__pmosHeilongjiangQuery(f.period, 1, null);
  assert.deepEqual(f.queries, [{date: f.period, mdate: f.period, ...f.scope}]);
});

for (const [label, cfg] of [
  ['only transitional dates', {noFinalPair: true}],
  ['a newer request with a transitional date', {lateReplacement: true, responseDelays: [200, 400, 800, 2000]}],
  ['a current list that is still in flight', {responseDelays: [200, 400, 26_400, 60_200]}],
  ['a type refresh that would exceed the shared deadline', {refreshType: true, responseDelays: [200, 400, 26_400, 59_700, 500]}],
]) {
  test(`channel stops at 60 seconds without querying with ${label}`, async () => {
    const f = channelFixture({twoWaves: true, ...cfg});
    await assert.rejects(f.prepare(), /heilongjiang_query_option_control_changed/);
    assert.equal(f.clock(), 60_000);
    assert.equal(f.owner.__pmosHeilongjiangQuery, undefined);
    assert.deepEqual(f.queries, []);
  });
}

test('channel refuses to query if the mounted list changes after preparation', async () => {
  const f = channelFixture({changeBeforeQuery: true});
  await f.prepare();
  await assert.rejects(f.owner.__pmosHeilongjiangQuery(f.period, 1, null), /heilongjiang_query_option_control_changed/);
  assert.deepEqual(f.queries, []);
});
