async args => {
  const datasetKey = '__pmosHeilongjiangDataset';
  const queryKey = '__pmosHeilongjiangQuery';
  const preparePageKey = Symbol.for('pmos.responsePinnedDirectory.preparePage');
  const listKey = Symbol.for('pmos.heilongjiang.datedOptionList');
  const bindingDocument = document;
  const previousList = bindingDocument[listKey];
  const fail = reason => { throw new Error(`heilongjiang_${reason}`); };
  const visible = element => element?.isConnected && element.getClientRects().length &&
    getComputedStyle(element).visibility !== 'hidden';
  const text = value => String(value ?? '').trim().replace(/\s+/g, ' ');
  const unique = (items, reason) => items.length === 1 ? items[0] : fail(reason);
  const sameRoute = () => location.pathname === args.documentPath &&
    location.hash.split('?')[0] === '#' + args.route;
  const walk = (vm, seen) => {
    if (!vm || seen.has(vm)) return;
    seen.add(vm);
    for (const child of vm.$children || []) walk(child, seen);
  };
  const components = new Set();
  for (const element of document.querySelectorAll('*')) {
    if (element.__vue__) walk(element.__vue__.$root || element.__vue__, components);
  }
  for (const vm of components) {
    if (Object.hasOwn(vm, datasetKey)) delete vm[datasetKey];
    if (Object.hasOwn(vm, queryKey)) delete vm[queryKey];
  }
  const whole = args.prepareWholeDay;
  const wholeAlias = /^HL(024|025|062|063|022|030)W(E)?$/;
  const refreshableList = args.dataset === 'HL051' || args.dataset === 'HL052';
  if (previousList && (!sameRoute() || previousList.dataset !== args.dataset ||
      previousList.menu !== args.menuIdentitySha256 || previousList.epoch !== args.datedOptionEpoch || !args.dateOptionListPath ||
      (!refreshableList && !Object.hasOwn(args, 'prepareOptionValue')))) previousList.invalidate();
  if (!sameRoute() || (whole ? !wholeAlias.test(args.dataset) : !/^HL\d{3}$/.test(args.dataset))) {
    fail('query_route_changed');
  }
  const formButton = () => unique([...document.querySelectorAll('button,a,[role=button]')]
    .filter(element => visible(element) && !element.disabled &&
      !element.closest('.el-table,table,.el-pagination') && text(element.innerText || element.textContent) === text(args.queryText)),
  'query_button_not_unique');
  const button = formButton();
  let owner;
  if (args.component) {
    owner = unique([...components].filter(vm => vm.$options?.name === args.component &&
      visible(vm.$el) && vm.$el.contains(button)), 'query_view_not_unique');
    if (typeof owner.viewId === 'string' && owner.viewId) {
      const hash = new Uint8Array(await crypto.subtle.digest('SHA-256', new TextEncoder().encode(owner.viewId)));
      if ([...hash].map(byte => byte.toString(16).padStart(2, '0')).join('') !== args.menuIdentitySha256) {
        fail('query_menu_changed');
      }
    }
  } else {
    for (let element = button; element && !owner; element = element.parentElement) {
      owner = element.__vue__;
    }
    if (!owner) fail('query_component_missing');
  }
  const dateRoot = args.component ? owner.$el : document;
  // Follow the same precedence as the inspection that recorded dateLabels.
  const dateLabel = input => text(input.closest('.el-form-item')?.querySelector('.el-form-item__label')?.textContent ||
    input.getAttribute('aria-label') || input.getAttribute('placeholder') || input.name);
  const pager = () => unique([...components].filter(vm => vm.$options?.name === 'ElPagination' &&
    visible(vm.$el) && vm.$el.matches('.el-pagination') && (!args.component || owner.$el.contains(vm.$el))),
  'query_pager_not_unique');
  const periodPattern = {day: /^\d{4}-\d{2}-\d{2}$/, month: /^\d{4}-(?:0[1-9]|1[0-2])$/}[args.periodKind];
  const dateLabels = args.dateLabels.map(text);
  const dates = periodPattern ? [...dateRoot.querySelectorAll('input:not([type=password]):not([type=hidden])')].filter(input =>
    visible(input) && !input.closest('.el-select,.el-pagination,.el-table,table') && dateLabels.includes(dateLabel(input))) : [];
  if (periodPattern && (!periodPattern.test(args.preparePeriod) || dates.length !== dateLabels.length || !dates.length ||
      !dates.every((input, index) => !input.disabled && !input.readOnly && dateLabel(input) === dateLabels[index]))) {
    fail('query_date_control_changed');
  }
  const datePickers = args.dateOptionListPath ? [] : dates.map(input => {
    const matches = [...components].filter(vm => vm.$options?.name === 'ElDatePicker' && vm.$el?.contains(input));
    if (matches.length > 1) fail('query_date_control_changed');
    const picker = matches[0];
    if (args.periodKind === 'month') {
      // Prefer Element's own parser when it is present. Filling the visible
      // month input uses this path and keeps the request model in the same
      // representation as the page's native query. Older page bundles expose
      // only the Vue value and input event, so retain that fallback too.
      if (!picker || typeof picker.$emit !== 'function' || typeof picker.$nextTick !== 'function' ||
          !picker.$listeners?.input) fail('query_date_control_changed');
      return picker;
    }
    if (!picker || picker.valueFormat !== 'yyyy-MM-dd') return null;
    if (typeof picker.$emit !== 'function' || typeof picker.$nextTick !== 'function' || !picker.$listeners?.input) {
      fail('query_date_control_changed');
    }
    return picker;
  });
  const monthMatches = (value, period) => {
    const [year, month] = period.split('-').map(Number);
    if (value instanceof Date) return value.getFullYear() === year && value.getMonth() + 1 === month;
    return value === period || value === `${period}-01`;
  };
  const dateApplied = (input, index, period) => args.periodKind === 'month'
    ? monthMatches(datePickers[index].parsedValue ?? datePickers[index].value, period) && input.value === period
    : (datePickers[index]?.value ?? input.value) === period;
  if (args.preparePageSize !== null) {
    const pagination = pager();
    const choices = pagination.pageSizes || pagination.$props?.pageSizes;
    if (!Number.isInteger(args.preparePageSize) || args.preparePageSize < 1 ||
        (Number(pagination.pageSize) !== args.preparePageSize &&
         (!Array.isArray(choices) || !choices.map(Number).includes(args.preparePageSize)))) {
      fail('query_page_size_unavailable');
    }
  }
  const viewId = owner.viewId;
  const checkIdentity = () => {
    if (!sameRoute() || !visible(owner.$el) || owner.viewId !== viewId || formButton() !== button) {
      fail('query_view_changed');
    }
  };
  const explicitOption = Object.hasOwn(args, 'prepareOptionValue');
  const channelScope = args.prepareChannelScope;
  const channel = /^HL(022|030)W/.test(args.dataset);
  if (whole && (explicitOption || args.periodKind !== 'day' || args.preparePeriod !== '2026-10-31' ||
      args.preparePageSize !== null || (channel
        ? typeof whole.retainedDataType !== 'string' || !whole.retainedDataType.trim()
        : Object.hasOwn(whole, 'retainedDataType')))) fail('query_whole_day_binding_changed');
  if (explicitOption && (typeof args.prepareOptionValue !== 'string' || !args.prepareOptionValue.trim() ||
      args.periodKind !== 'day' || args.preparePageSize !== null)) fail('query_option_control_changed');
  const formSelects = (views = components) => [...views].filter(vm => vm.$options?.name === 'ElSelect' &&
    visible(vm.$el) && !vm.$el.closest('.el-pagination,.el-table,table') &&
    (!args.component || owner.$el.contains(vm.$el)));
  const reportSelect = () => unique(formSelects(), 'query_option_control_changed');
  const clearWholeDay = async (dateStillApplied) => {
    const valid = select => visible(select.$el) && !select.disabled && !select.selectDisabled &&
      !select.loading && !select.multiple && Array.isArray(select.options);
    const selects = formSelects();
    if (selects.length !== (channel ? 2 : 1) || !selects.every(valid)) fail('query_whole_day_control_changed');
    // The retained channel receipts have two options for the type and more
    // than two for the channel. Refuse an ambiguous or stale layout.
    const type = channel ? unique(selects.filter(vm => vm.options.length === 2), 'query_whole_day_control_changed') : null;
    const select = unique(selects.filter(vm => vm !== type), 'query_whole_day_control_changed');
    const typeMatches = () => !channel || (valid(type) && type.value === whole.retainedDataType &&
      type.options.filter(option => option.value === whole.retainedDataType && !option.disabled && !option.groupDisabled).length === 1);
    if (!dateStillApplied() || !typeMatches() || typeof select.value !== 'string' || !select.value.trim() ||
        (channel && select.options.length <= 2) || select.clearable !== true) fail('query_whole_day_control_changed');
    const clear = unique([...select.$el.querySelectorAll('.el-select__caret.el-icon-circle-close')].filter(visible),
      'query_whole_day_clear_unavailable');
    clear.click();
    await select.$nextTick();
    await owner.$nextTick();
    const verify = () => {
      checkIdentity();
      const after = formSelects();
      if (!dateStillApplied() || !typeMatches() || after.length !== selects.length ||
          !selects.every(vm => after.includes(vm) && valid(vm)) || (select.value !== null && select.value !== '')) {
        fail('query_whole_day_clear_not_applied');
      }
    };
    verify();
    return verify;
  };
  const exactOption = select => {
    if (!visible(select.$el) || select.disabled || select.selectDisabled || select.loading || select.multiple ||
        !Array.isArray(select.options)) fail('query_option_control_changed');
    const matches = select.options.filter(option => option.value === args.prepareOptionValue);
    if (!matches.length && args.dateOptionListPath) fail('query_option_not_listed');
    const option = unique(matches, 'query_option_control_changed');
    if (option.disabled || option.groupDisabled) fail('query_option_control_changed');
    return option;
  };
  const selectOption = async (select, option) => {
    if (select.value !== option.value) {
      if (typeof option.selectOptionClick !== 'function') fail('query_option_control_changed');
      option.selectOptionClick();
      await select.$nextTick();
    }
  };
  const commitDateEditor = async (input, period) => {
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
    input.focus();
    await owner.$nextTick();
    checkIdentity();
    setter.call(input, period);
    input.dispatchEvent(new Event('input', {bubbles: true}));
    // Element commits the editor's text before the control loses focus.
    input.dispatchEvent(new KeyboardEvent('keydown', {
      key: 'Tab', code: 'Tab', keyCode: 9, which: 9, bubbles: true, cancelable: true,
    }));
    input.blur();
    await owner.$nextTick();
  };
  // Observe the native calls without sending any requests or changing their bodies.
  const observeListPosts = (urls, start) => {
    const open = XMLHttpRequest.prototype.open;
    const send = XMLHttpRequest.prototype.send;
    const fetch = window.fetch;
    const pending = new WeakMap();
    const match = (method, address) => {
      if (String(method).toUpperCase() !== 'POST') return null;
      try { return urls.get(new URL(address, location.href).href) ?? null; } catch { return null; }
    };
    const observedOpen = function(method, url, ...rest) {
      const value = open.call(this, method, url, ...rest);
      const key = match(method, url);
      if (key === null) pending.delete(this);
      else pending.set(this, key);
      return value;
    };
    const observedSend = function(body) {
      if (pending.has(this)) {
        const done = start(pending.get(this));
        pending.delete(this);
        this.addEventListener('loadend', () => {
          let result;
          try { result = typeof this.response === 'string' ? JSON.parse(this.response) : this.response; } catch {}
          done(this.status, result, body);
        }, {once: true});
        try { return send.call(this, body); } catch (error) { done(0); throw error; }
      }
      return send.call(this, body);
    };
    const observedFetch = function(resource, init) {
      const key = match(init?.method ?? resource?.method, resource?.url ?? resource);
      if (key === null) return fetch.call(this, resource, init);
      const done = start(key);
      let body;
      try {
        body = init?.body ?? (typeof Request === 'function' && resource instanceof Request ? resource.clone().text() : null);
      } catch {}
      let promise;
      try { promise = fetch.call(this, resource, init); } catch (error) { done(0); throw error; }
      const reply = promise.then(async response => [response.status, await response.clone().json()]);
      Promise.all([reply, body])
        .then(([[status, result], requestBody]) => done(status, result, requestBody))
        .catch(() => done(0));
      return promise;
    };
    XMLHttpRequest.prototype.open = observedOpen;
    XMLHttpRequest.prototype.send = observedSend;
    window.fetch = observedFetch;
    return () => {
      if (XMLHttpRequest.prototype.open === observedOpen) XMLHttpRequest.prototype.open = open;
      if (XMLHttpRequest.prototype.send === observedSend) XMLHttpRequest.prototype.send = send;
      if (window.fetch === observedFetch) window.fetch = fetch;
    };
  };
  if (channelScope && (!/^HL(022|030)$/.test(args.dataset) || explicitOption || whole || args.dateOptionListPath ||
      args.periodKind !== 'day' || args.preparePageSize !== null || !Array.isArray(args.channelTypeValues) ||
      args.channelTypeValues.length !== 2 || new Set(args.channelTypeValues).size !== 2 ||
      !args.channelTypeValues.every(value => typeof value === 'string' && value.trim()) ||
      !args.channelTypeValues.includes(channelScope.dataType) || typeof channelScope.corridor !== 'string' ||
      !channelScope.corridor.trim())) fail('query_option_control_changed');
  if (args.dateOptionListPath) {
    // This form loads its options when the visible date editor commits a
    // change. Do that in the awaited preparation step, before arming the
    // target matcher. If the page tries to query here, the gate refuses it.
    const [input] = dates;
    const valueField = args.dateOptionValueField;
    if (args.periodKind !== 'day' || dates.length !== 1 || args.preparePageSize !== null) {
      fail('query_date_control_changed');
    }
    const datedFieldApplied = () => visible(input) && !input.readOnly && !input.disabled &&
      input.value === args.preparePeriod;
    const select = reportSelect();
    if (typeof valueField !== 'string' || !/^[a-zA-Z][a-zA-Z0-9_]*$/.test(valueField)) {
      fail('query_option_control_changed');
    }
    const listURL = new URL(args.dateOptionListPath, location.origin).href;
    const listMatchesControl = names => Array.isArray(names) && names.length > 0 &&
      visible(select.$el) && !select.disabled && !select.selectDisabled && !select.loading && !select.multiple &&
      Array.isArray(select.options) && select.options.length === names.length &&
      select.options.every((option, i) => option.value === names[i]);
    const menu = args.menuIdentitySha256;
    const canReuse = (explicitOption || refreshableList) && /^[a-f0-9]{64}$/.test(menu ?? '') &&
      /^[a-f0-9]{32}$/.test(args.datedOptionEpoch ?? '');
    const href = location.href;
    const ownerRoot = owner.$el;
    const selectRoot = select.$el;
    const matchesListInstance = record => record === bindingDocument[listKey] &&
      record.dataset === args.dataset && record.menu === menu && record.href === location.href &&
      record.owner === owner && record.ownerRoot === owner.$el && record.viewId === owner.viewId &&
      record.select === select && record.selectRoot === select.$el && record.input === input && record.button === button &&
      record.day === args.preparePeriod && record.listURL === listURL && record.valueField === valueField &&
      datedFieldApplied() && listMatchesControl(record.names);
    const reused = canReuse && previousList && matchesListInstance(previousList);
    if (!reused) previousList?.invalidate();

    // Keep native option values in this document only. Both the mounted Vue
    // controls and the ordered list must still match when the next scope runs.
    const rememberList = names => {
      const cleanup = [];
      const record = {dataset: args.dataset, menu, epoch: args.datedOptionEpoch, href, owner, ownerRoot, viewId, select, selectRoot, input, button,
        day: args.preparePeriod, listURL, valueField, names: Object.freeze([...names]),
        invalidate() {
          if (bindingDocument[listKey] === record) delete bindingDocument[listKey];
          for (const stop of cleanup.splice(0)) stop();
        }};
      const watchEvent = (target, event) => {
        target.addEventListener(event, record.invalidate, true);
        cleanup.push(() => target.removeEventListener(event, record.invalidate, true));
      };
      Object.defineProperty(bindingDocument, listKey, {value: record, configurable: true});
      for (const event of ['hashchange', 'popstate', 'pagehide']) watchEvent(window, event);
      for (const event of ['input', 'change']) watchEvent(input, event);
      for (const vm of [owner, select]) {
        if (typeof vm.$on !== 'function' || typeof vm.$off !== 'function') continue;
        for (const event of ['hook:deactivated', 'hook:beforeDestroy']) {
          vm.$on(event, record.invalidate);
          cleanup.push(() => vm.$off(event, record.invalidate));
        }
      }
      const watch = (vm, read, changed) => {
        if (typeof vm.$watch === 'function') cleanup.push(vm.$watch(read, changed));
      };
      watch(owner, () => owner.$route?.fullPath, record.invalidate);
      const picker = [...components].find(vm => vm.$options?.name === 'ElDatePicker' && vm.$el?.contains(input));
      if (picker) watch(picker, () => picker.value, record.invalidate);
      watch(select, () => listMatchesControl(record.names), valid => { if (!valid) record.invalidate(); });
    };
    const responses = [];
    const restore = observeListPosts(new Map([[listURL, 'names']]), () => {
      previousList?.invalidate();
      const result = {done: false, names: null};
      responses.push(result);
      return (status, body, requestBody) => {
        result.done = true;
        if (status !== 200 || body?.status !== 0 || !Array.isArray(body.data)) return;
        try {
          if (typeof requestBody !== 'string' || JSON.parse(requestBody)?.date !== args.preparePeriod) return;
        } catch { return; }
        const names = body.data.map(option => option && Object.hasOwn(option, valueField) ? option[valueField] : null);
        if (names.every(name => typeof name === 'string' && name !== '')) result.names = names;
      };
    });
    try {
      const sameNames = (left, right) => left.length === right.length && left.every((name, i) => name === right[i]);
      const confirmedNames = async fallback => {
        const deadline = performance.now() + 8000;
        do {
          await select.$nextTick();
          await owner.$nextTick();
          checkIdentity();
          if (!datedFieldApplied()) fail('query_date_control_changed');
          if (!responses.length && fallback && matchesListInstance(previousList)) return fallback;
          if (responses.length > (refreshableList ? 2 : 1) || responses.some(reply => reply.done && !reply.names)) {
            fail('query_option_list_not_confirmed');
          }
          if (responses.length && responses.every(reply => reply.done)) {
            const {names} = responses[0];
            if (!responses.every(reply => sameNames(names, reply.names))) fail('query_option_list_not_confirmed');
            if (!names.length) fail('query_option_list_empty');
            if (listMatchesControl(names)) return names;
          }
          await new Promise(resolve => setTimeout(resolve, 50));
        } while (performance.now() < deadline);
        fail('query_option_list_not_confirmed');
      };
      if (!reused) {
        await commitDateEditor(input, args.preparePeriod);
        if (!datedFieldApplied()) fail('query_date_control_changed');
      }
      const fallback = reused ? previousList.names : null;
      const names = await confirmedNames(fallback);
      let option = explicitOption ? exactOption(select) : select.options[0];
      if (option.disabled || option.groupDisabled) fail('query_option_control_changed');
      const selectedValue = option.value;
      const preparedCount = responses.length;
      await selectOption(select, option);
      const currentNames = await confirmedNames(fallback);
      if (responses.length !== preparedCount) {
        if (!refreshableList || !sameNames(names, currentNames)) fail('query_option_list_not_confirmed');
        // The matching refresh can replace the mounted option objects.
        option = explicitOption ? exactOption(select) : select.options[0];
      }
      const checkedCount = responses.length;
      const listIsCurrent = () => datedFieldApplied() && listMatchesControl(currentNames) &&
        responses.length === checkedCount && (checkedCount > 0 || matchesListInstance(previousList));
      const selected = () => listIsCurrent() &&
        (explicitOption
          ? reportSelect() === select && exactOption(select) === option
          : select.options[0] === option) && !option.disabled && !option.groupDisabled &&
        option.value === selectedValue && select.value === selectedValue;
      if (!selected()) fail('query_option_control_changed');
      const verifyWholeDay = whole ? await clearWholeDay(datedFieldApplied) : null;
      if (canReuse && checkedCount > 0) rememberList(currentNames);
      let clicked = false;
      Object.defineProperty(owner, datasetKey, {value: args.dataset, configurable: true});
      Object.defineProperty(owner, queryKey, {configurable: true, value: (period, page, size) => {
        checkIdentity();
        if (period !== args.preparePeriod || page !== 1 || size !== null || (!whole && !selected()) || clicked) {
          fail('query_argument_changed');
        }
        clicked = true;
        if (verifyWholeDay) verifyWholeDay();
        button.click();
      }});
      return true;
    } catch (error) {
      if (reused) previousList.invalidate();
      throw error;
    } finally {
      restore();
    }
  }
  const applyDates = async period => {
    if (periodPattern) {
      for (const [index, input] of dates.entries()) {
        if (!visible(input) || input.disabled || input.readOnly) fail('query_date_control_changed');
        const picker = datePickers[index];
        if (picker) {
          if (!picker.$el?.contains(input)) fail('query_date_control_changed');
          if (args.periodKind === 'month') {
            const [year, month] = period.split('-').map(Number);
            if (typeof picker.parseString === 'function' && typeof picker.emitInput === 'function') {
              const selected = picker.parseString(period);
              if (!monthMatches(selected, period)) fail('query_date_control_changed');
              if (!monthMatches(picker.parsedValue ?? picker.value, period)) picker.emitInput(selected);
            } else {
              const selected = picker.value instanceof Date ? new Date(year, month - 1, 1)
                : picker.value === `${period}-01` ? `${period}-01` : period;
              if (!monthMatches(selected, period)) fail('query_date_control_changed');
              if (!monthMatches(picker.value, period)) picker.$emit('input', selected);
            }
            await picker.$nextTick();
            if (!dateApplied(input, index, period)) fail('query_date_not_applied');
            continue;
          }
          // ElDatePicker owns the query model. Typing in its inner ElInput can
          // change the displayed value without updating the parent's v-model.
          if (picker.value !== period) picker.$emit('input', period);
          await picker.$nextTick();
          if (picker.value !== period) fail('query_date_not_applied');
          continue;
        }
        if (input.value === period) continue;
        const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
        input.focus();
        setter.call(input, period);
        input.dispatchEvent(new Event('input', {bubbles: true}));
        input.dispatchEvent(new Event('change', {bubbles: true}));
        input.blur();
      }
      await owner.$nextTick();
      checkIdentity();
      if (!dates.every((input, index) => dateApplied(input, index, period))) {
        fail('query_date_not_applied');
      }
    }
  };
  let verifyWholeDay = null;
  let verifyStaticOption = null;
  let verifyChannel = null;
  // Native input changes can produce their own requests. Complete them in
  // preparation, before the matcher is armed for the reviewed button click.
  if (whole || explicitOption) await applyDates(args.preparePeriod);
  if (whole) {
    verifyWholeDay = await clearWholeDay(() => dates.every((input, index) => dateApplied(input, index, args.preparePeriod)));
  }
  if (explicitOption) {
    const select = reportSelect();
    const option = exactOption(select);
    await selectOption(select, option);
    verifyStaticOption = () => {
      checkIdentity();
      if (reportSelect() !== select || exactOption(select) !== option || select.value !== option.value ||
          !dates.every((input, index) => dateApplied(input, index, args.preparePeriod))) fail('query_option_control_changed');
    };
    verifyStaticOption();
  }
  if (channelScope) {
    const controls = () => {
      const current = new Set();
      for (const element of document.querySelectorAll('*')) {
        if (element.__vue__) walk(element.__vue__.$root || element.__vue__, current);
      }
      const selects = formSelects(current);
      if (selects.length !== 2 || selects.some(vm => vm.disabled || vm.selectDisabled || vm.multiple ||
          !Array.isArray(vm.options))) fail('query_option_control_changed');
      const types = selects.filter(vm => vm.options.length > 0 && vm.options.length <= 2 &&
        vm.options.every(option => args.channelTypeValues.includes(option.value)));
      const type = types.length === 1 ? types[0] : null;
      return {selects, type, corridor: type && selects.find(vm => vm !== type), loading: selects.some(vm => vm.loading)};
    };
    const day = args.preparePeriod;
    const editorMatches = (input, index) => visible(input) && !input.disabled && !input.readOnly &&
      input.value === day && dateApplied(input, index, day);
    const datesStillApplied = () => dates.every(editorMatches);
    const dateMatchedBefore = datesStillApplied();
    const responses = [];
    const choice = (select, value) => {
      const options = select.options.filter(option => option.value === value);
      if (!options.length) fail('query_option_not_listed');
      const option = unique(options, 'query_option_control_changed');
      if (option.disabled || option.groupDisabled) fail('query_option_not_listed');
      return option;
    };
    const report = args.dataset === 'HL022' ? '023' : '031';
    const listBase = `/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport${report}`;
    const urls = new Map([['DataTypeList', 'type'], ['CorridorList', 'corridor']].map(([suffix, kind]) =>
      [new URL(listBase + suffix, location.origin).href, kind]));
    const deadline = performance.now() + 60_000;
    let inFlight = 0;
    const restore = observeListPosts(urls, kind => {
      const reply = {kind, options: null, dataType: null};
      responses.push(reply);
      inFlight++;
      let settled = false;
      return (status, result, body) => {
        if (settled) return;
        settled = true;
        try {
          const sent = typeof body === 'string' ? JSON.parse(body) : null;
          if (sent?.date !== day || sent.mdate !== day || sent.corridor !== null ||
              (sent.dataType !== null && (kind === 'type' || !args.channelTypeValues.includes(sent.dataType))) ||
              status !== 200 || result?.status !== 0 || !Array.isArray(result.data)) return;
          const names = result.data.map(row => row?.[kind === 'type' ? 'data_type' : 'corridor']);
          if (!names.every(name => typeof name === 'string' && name.trim()) || new Set(names).size !== names.length) return;
          reply.options = new Set(names);
          reply.dataType = sent.dataType;
        } catch {} finally { inFlight--; }
      };
    });
    const latest = (start, kind) => responses.slice(start).findLast(reply => reply.kind === kind);
    const mountedListMatches = (select, reply) => reply?.options && select.options.length === reply.options.size &&
      new Set(select.options.map(option => option.value)).size === reply.options.size &&
      select.options.every(option => reply.options.has(option.value));
    const waitForControls = async ({start = 0, requirePair = false, selectedType = null, typeChanged = false} = {}) => {
      // Give a native type-change watcher time to start before accepting a
      // still-visible corridor list. An observed refresh must fully settle.
      const earliest = performance.now() + (typeChanged ? 250 : 0);
      for (;;) {
        checkIdentity();
        const {selects, type, corridor, loading} = controls();
        if (!datesStillApplied() || (selectedType && (!selects.includes(selectedType) || (type && type !== selectedType)))) {
          fail('query_option_control_changed');
        }
        // Use send order, not response order: a newer pending or wrong-day
        // request supersedes that endpoint's earlier reply. Even superseded
        // requests must finish because the page can still apply their data.
        const typeReply = latest(start, 'type');
        const corridorReply = latest(start, 'corridor');
        const proved = (!requirePair || (typeReply && corridorReply)) && !inFlight &&
          (!typeReply || typeReply.options) && (!corridorReply || (corridorReply.options &&
            (!selectedType || corridorReply.dataType === null || corridorReply.dataType === channelScope.dataType)));
        const now = performance.now();
        if (!loading && proved && now >= earliest && now <= deadline) {
          if (typeReply?.options.size === 0) fail('query_option_list_empty');
          if (corridorReply?.options.size === 0 && (selectedType || type?.value === channelScope.dataType)) {
            fail('query_option_list_empty');
          }
          if (type && (!typeReply || mountedListMatches(type, typeReply)) &&
              (!corridorReply || mountedListMatches(corridor, corridorReply))) {
            if (corridor.options.length || (!selectedType && type.value !== channelScope.dataType)) return {type, corridor};
          }
        }
        const remaining = deadline - now;
        if (remaining <= 0) {
          if (proved && !loading && !typeReply && !corridorReply && selects.some(vm => vm.options.length === 0)) {
            fail('query_option_list_empty');
          }
          fail('query_option_control_changed');
        }
        await new Promise(resolve => setTimeout(resolve, Math.min(100, remaining)));
      }
    };
    let dateRefreshEnd = null;
    try {
      if (!dateMatchedBefore) {
        for (const [index, input] of dates.entries()) {
          if (!editorMatches(input, index)) await commitDateEditor(input, day);
        }
        if (!datesStillApplied()) fail('query_date_not_applied');
      }
      const {type, corridor: initialCorridor} = await waitForControls({requirePair: !dateMatchedBefore});
      dateRefreshEnd = responses.length;
      const typeChanged = type.value !== channelScope.dataType;
      const initialReply = latest(0, 'corridor');
      await selectOption(type, choice(type, channelScope.dataType));
      await owner.$nextTick();
      const {corridor} = await waitForControls({start: dateRefreshEnd, selectedType: type, typeChanged});
      if (!latest(dateRefreshEnd, 'corridor') && initialReply &&
          (initialReply.dataType !== null && initialReply.dataType !== channelScope.dataType ||
           corridor !== initialCorridor || !mountedListMatches(corridor, initialReply))) fail('query_option_control_changed');
      const finalTypeReply = latest(0, 'type');
      const finalCorridorReply = latest(0, 'corridor');
      const beforeCorridorSelect = responses.length;
      await selectOption(corridor, choice(corridor, channelScope.corridor));
      await owner.$nextTick();
      verifyChannel = () => {
        checkIdentity();
        const current = controls();
        if (inFlight || responses.length !== beforeCorridorSelect || current.loading || current.type !== type ||
            current.corridor !== corridor || !datesStillApplied() ||
            (finalTypeReply && !mountedListMatches(type, finalTypeReply)) ||
            (finalCorridorReply && !mountedListMatches(corridor, finalCorridorReply)) ||
            choice(type, channelScope.dataType).value !== type.value ||
            choice(corridor, channelScope.corridor).value !== corridor.value) fail('query_option_control_changed');
      };
      verifyChannel();
    } finally {
      restore();
      const diag = args.channelDateDiagnostic;
      const record = diag && window[diag.binding];
      if (typeof record === 'function') {
        await record(diag.token, dateMatchedBefore, !dateMatchedBefore && (dateRefreshEnd ?? responses.length) > 0);
      }
    }
  }

  const native = args.directoryOwnership;
  const directoryQuery = native ? (() => {
    const audit = args.pmosQueryAudit;
    const adapter = owner[native.adapter];
    const mounts = document[Symbol.for('pmos.heilongjiang.readyMounts')];
    const record = mounts?.get(owner);
    const binding = window[audit?.binding];
    if (args.periodKind !== 'snapshot' || !args.component || !audit?.ownership || typeof binding !== 'function' ||
        record?.id !== audit.mount || typeof adapter?.readQueryModel !== 'function' ||
        typeof adapter.invoke !== 'function') fail('query_hook_unavailable');
    const encoder = new TextEncoder();
    const sha = async bytes => [...new Uint8Array(await crypto.subtle.digest('SHA-256', bytes))]
      .map(byte => byte.toString(16).padStart(2, '0')).join('');
    const fields = [...native.modelFields].sort();
    const columnModel = fields.includes('menuId');
    const view = () => owner.$props?.viewId ?? owner.viewId;
    const liveModel = () => owner.$data?.queryParam?.data ?? owner.queryParam?.data;
    const column = view();
    if (columnModel && (typeof column !== 'string' || !column || typeof adapter.prepareConfiguration !== 'function')) {
      fail('query_hook_unavailable');
    }
    const modelJSON = model => {
      // Vue's reactive properties can be getters. Read only the reviewed own fields.
      const values = fields.map(key => {
        const value = model && Object.hasOwn(model, key) ? model[key] : undefined;
        if (!(typeof value === 'string' && value.length && [...value].every(char => char.length === 2 || !/[\uD800-\uDFFF]/.test(char)) ||
            Number.isSafeInteger(value))) fail('query_hook_unavailable');
        return `${JSON.stringify(key)}:${JSON.stringify(value)}`;
      });
      return `{${values.join(',')}}`;
    };
    const mounted = () => {
      checkIdentity();
      if (mounts.get(owner) !== record || record.root !== owner.$el || record.button !== button ||
          owner[native.adapter] !== adapter || (columnModel && view() !== column)) fail('query_view_changed');
    };
    const loading = () => owner.loading === true || owner.$data?.loading === true ||
      [...document.querySelectorAll('.el-loading-mask')].some(visible);
    const aligned = () => !columnModel || (liveModel()?.menuId === column && adapter.readQueryModel()?.menuId === column);
    const ready = async (test, deadline) => {
      for (;;) {
        mounted();
        const remaining = deadline - performance.now();
        if (remaining <= 0) fail('query_hook_unavailable');
        if (!loading() && aligned() && test()) return;
        await new Promise(resolve => setTimeout(resolve, Math.min(100, remaining)));
      }
    };
    const address = (url, path) => {
      const resolved = new URL(url, location.href);
      if (resolved.origin !== location.origin || resolved.pathname !== path || resolved.hash ||
          resolved.username || resolved.password) fail('query_hook_unavailable');
      return resolved.href;
    };
    const rawBytes = body => {
      if (typeof body === 'string') return encoder.encode(body);
      if (body instanceof Uint8Array) return body.slice();
      fail('query_hook_unavailable');
    };
    const preparePage = async (period, page, size) => {
      mounted();
      if (period !== args.preparePeriod || !Number.isInteger(page) || page < 2 ||
          !Number.isInteger(size) || size < 1 || size !== args.preparePageSize) {
        fail('query_pager_changed');
      }
      const pagination = pager();
      const choices = pagination.pageSizes || pagination.$props?.pageSizes;
      const availableSizes = Array.isArray(choices) ? choices.map(Number) : [];
      const currentSize = Number(pagination.internalPageSize ?? pagination.pageSize);
      if ((!Number.isInteger(currentSize) || currentSize < 1) ||
          (currentSize !== size && !availableSizes.includes(size))) {
        fail('query_page_size_unavailable');
      }
      const pageInfo = owner.queryParam?.pageInfo ?? owner.$data?.queryParam?.pageInfo;
      if (!pageInfo || typeof pageInfo !== 'object' ||
          !Number.isInteger(Number(pageInfo.pageNum)) || Number(pageInfo.pageNum) < 1 ||
          !Number.isInteger(Number(pageInfo.pageSize)) || Number(pageInfo.pageSize) < 1) {
        fail('query_pager_changed');
      }
      if (columnModel && (!aligned() || adapter.readQueryModel()?.menuId !== column)) {
        fail('query_view_changed');
      }
      if (Number(pageInfo.pageNum) !== 1 || Number(pageInfo.pageSize) !== size) {
        fail('query_pager_changed');
      }
      pageInfo.pageNum = page;
      pageInfo.pageSize = size;
      await owner.$nextTick?.();
      mounted();
      if (columnModel && (!aligned() || adapter.readQueryModel()?.menuId !== column)) {
        fail('query_view_changed');
      }
      let flipped = false;
      const readPager = () => {
        mounted();
        const current = pager();
        if (current !== pagination || !owner.$el.contains(current.$el)) fail('query_pager_changed');
        const model = owner.queryParam?.pageInfo ?? owner.$data?.queryParam?.pageInfo;
        const actualPage = Number(model?.pageNum);
        const actualSize = Number(model?.pageSize);
        if (!Number.isSafeInteger(actualPage) || actualPage < 1 ||
            !Number.isSafeInteger(actualSize) || actualSize < 1) fail('query_pager_changed');
        return {page: actualPage, size: actualSize};
      };
      const flip = () => {
        mounted();
        if (flipped) fail('query_pager_changed');
        const actual = readPager();
        if (actual.page !== page || actual.size !== size || typeof pagination.$emit !== 'function') {
          fail('query_pager_changed');
        }
        flipped = true;
        pagination.$emit('current-change', page);
      };
      return {readPager, flip};
    };
    const invoke = async (period, page, size) => {
      mounted();
      let active = true;
      let configuration;
      let targetStarted = false;
      let invalidated = false;
      const cleanup = [];
      try {
        const pageArgs = {period, page, size};
        let sameConfiguration = () => true;
        if (columnModel) {
          if (await sha(encoder.encode(column)) !== args.menuIdentitySha256) fail('query_menu_changed');
          const deadline = performance.now() + 10_000;
          await ready(() => true, deadline);
          // Only the native adapter can attest that this exact configuration was
          // applied; a visible button or a completed unrelated XHR cannot.
          let timer;
          let applied;
          try {
            applied = await Promise.race([
              adapter.prepareConfiguration(pageArgs),
              new Promise((_, reject) => {
                timer = setTimeout(() => reject(new Error('heilongjiang_query_hook_unavailable')),
                  Math.max(0, deadline - performance.now()));
              }),
            ]);
          } finally {
            if (timer !== undefined) clearTimeout(timer);
          }
          if (!applied || typeof applied.isCurrent !== 'function' || applied.settled !== true ||
              applied.mount !== record.id) fail('query_hook_unavailable');
          sameConfiguration = () => applied.isCurrent() === true;
          await ready(sameConfiguration, deadline);
          address(applied.url, audit.ownership.configurationPath);
          configuration = sha(applied.body == null ? new Uint8Array() : rawBytes(applied.body));
        }
        const modelJSONBefore = modelJSON(adapter.readQueryModel());
        const checked = () => {
          mounted();
          if (!active || invalidated || !aligned() || !sameConfiguration() ||
              modelJSON(adapter.readQueryModel()) !== modelJSONBefore) fail('query_hook_unavailable');
        };
        if (columnModel && typeof owner.$watch === 'function') {
          const invalidate = () => { invalidated = true; };
          cleanup.push(owner.$watch(view, invalidate, {sync: true}));
          cleanup.push(owner.$watch(() => liveModel()?.menuId, invalidate, {sync: true}));
        }
        const model_sha256 = await sha(encoder.encode(modelJSONBefore));
        const proof = {mount: audit.mount, generation: audit.ownership.generation, model_sha256};
        checked();
        if (await binding(audit.token, 'ownership_begin', proof) !== true) fail('query_hook_unavailable');
        checked();
        const result = await adapter.invoke({period, page, size,
          configurationApplied({url, body}) {
            checked();
            if (columnModel || configuration || targetStarted) fail('query_hook_unavailable');
            address(url, audit.ownership.configurationPath);
            configuration = sha(body == null ? new Uint8Array() : rawBytes(body));
          },
          async sendTarget({url, body, queryModel, send}) {
            checked();
            if (!configuration || targetStarted || typeof send !== 'function') fail('query_hook_unavailable');
            targetStarted = true;
            const target = address(url, native.targetPath);
            const bytes = rawBytes(body);
            const sendModel = modelJSON(queryModel);
            if (sendModel !== modelJSONBefore) fail('query_hook_unavailable');
            const [model, configuration_body_sha256, body_sha256, url_sha256] = await Promise.all([
              sha(encoder.encode(sendModel)), configuration, sha(bytes), sha(encoder.encode(target)),
            ]);
            checked();
            if (model !== model_sha256 || modelJSON(queryModel) !== sendModel ||
                await binding(audit.token, 'ownership_request', {...proof, configuration_body_sha256, body_sha256, url_sha256}) !== true) {
              fail('query_hook_unavailable');
            }
            // Last check and native send share one JS turn; never reserialize.
            checked();
            if (modelJSON(queryModel) !== sendModel) fail('query_hook_unavailable');
            return send(target, typeof body === 'string' ? body : bytes);
          },
        });
        if (!targetStarted) fail('query_hook_unavailable');
        return result;
      } finally {
        active = false;
        for (const stop of cleanup) stop();
      }
    };
    Object.defineProperty(invoke, preparePageKey, {value: preparePage, configurable: false});
    return invoke;
  })() : null;
  Object.defineProperty(owner, datasetKey, {value: args.dataset, configurable: true});
  let scopedClicked = false;
  const query = async (period, page, size) => {
    checkIdentity();
    if (period !== args.preparePeriod || size !== args.preparePageSize || !Number.isInteger(page) || page < 1 ||
        ((explicitOption || whole || channelScope) && (scopedClicked || page !== 1))) {
      fail('query_argument_changed');
    }
    if (directoryQuery) return directoryQuery(period, page, size);
    if (!whole && !explicitOption && !channelScope) await applyDates(period);
    if (size === null) {
      if (page !== 1) fail('query_not_paginated');
      if (verifyWholeDay) {
        scopedClicked = true;
        verifyWholeDay();
      }
      if (verifyStaticOption) {
        scopedClicked = true;
        verifyStaticOption();
      }
      if (verifyChannel) {
        scopedClicked = true;
        verifyChannel();
      }
      button.click();
      return;
    }
    const pagination = pager();
    const currentSize = Number(pagination.internalPageSize ?? pagination.pageSize);
    const currentPage = Number(pagination.internalCurrentPage ?? pagination.currentPage);
    // The encrypted disclosure receipts show an explicit query-button click
    // after the opening query. Keep that action when the pager is already on
    // page one at the requested size.
    if (args.periodKind === 'snapshot' && args.wirePageFields === null &&
        page === 1 && currentPage === 1 && currentSize === size) {
      button.click();
      return;
    }
    // Disclosure components may expose their own query model, as in Liaoning.
    // Reuse it only when it is the model backing the visible pager.
    const model = owner.queryParam?.pageInfo;
    if (typeof owner.queryData === 'function' && model?.pageSize === currentSize && model?.pageNum === currentPage) {
      model.pageSize = size;
      model.pageNum = page;
      return owner.queryData();
    }
    if (typeof pagination.$emit !== 'function') fail('query_pager_changed');
    if (currentSize !== size) {
      if (currentPage !== 1 || page !== 1) fail('query_page_size_requires_first_page');
      pagination.$emit('size-change', size);
    } else if (page !== 1 || currentPage !== page) {
      pagination.$emit('current-change', page);
    } else {
      button.click();
    }
  };
  if (directoryQuery) Object.defineProperty(query, preparePageKey, {
    value: directoryQuery[preparePageKey], configurable: false,
  });
  Object.defineProperty(owner, queryKey, {configurable: true, value: query});
  return true;
}
