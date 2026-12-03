// Bind only an already selected page. Preparation never clicks a query control.
// Calls use the site's own input events, page controls and query method.
// The common component transport owns the actual request gate.
async args => {
  if (location.origin !== 'https://pmos.jl.sgcc.com.cn') throw Error('jilin_origin_changed');
  if (args.pending) throw Error('jilin_candidate_binding_pending');
  const paginationKey = Symbol.for('pmos.jilin.native-pagination');
  if (args.paginationNext !== undefined) {
    const continuation = globalThis[paginationKey];
    return typeof continuation?.advance === 'function' ? continuation.advance(args) : false;
  }
  if (args.paginationRetry !== undefined) {
    const continuation = globalThis[paginationKey];
    return typeof continuation?.retry === 'function' ? continuation.retry(args) : false;
  }
  const app = document.querySelector('#app');
  const root = app?.__vue__;
  const monthQuery = ['JL304', 'JL318'].includes(args.dataset);
  const noteDispatch = kind => {
    if (monthQuery && Number.isSafeInteger(args.diagnosticAttempt))
      globalThis[Symbol.for('pmos.jilin.dispatch-diagnostic')] = {attempt: args.diagnosticAttempt, kind};
  };
  const settlementDay = args.dataset === 'JL558';
  const route = () => location.hash.split('?')[0].replace(/^#/, '');
  const validPage = (page, size) => Number.isInteger(page) && page >= 1 &&
    Number.isInteger(size) && size >= 1 && size <= args.maxPageSize;
  const reviewedView = ['JL232', 'JL263'].includes(args.dataset);
  const preparesDate = args.preparePeriod !== undefined || args.preparePageSize !== undefined;
  const verifiesView = reviewedView || preparesDate;
  const formDate = args.dateFormFields;
  const visible = e => !!e?.getClientRects().length && (!preparesDate || getComputedStyle(e).visibility !== 'hidden');
  const verifySettlementDay = (period, page, size) => {
    const inputs = [...app.querySelectorAll('input')].filter(input => visible(input) &&
      args.dateLabels.includes(input.placeholder || input.getAttribute('aria-label')));
    if (size !== 20 || !validPage(page, size) || !/^\d{4}-\d{2}-\d{2}$/.test(period) || inputs.length !== 2 ||
        new Set(inputs.map(input => input.placeholder || input.getAttribute('aria-label'))).size !== 2 ||
        inputs.some(input => input.value !== period)) throw Error('jilin_native_date_model_changed');
    const pagers = [...app.querySelectorAll('.el-pagination')].filter(visible);
    if (pagers.length || page !== 1) return false;
    const buttons = [...app.querySelectorAll('button')].filter(button => visible(button) &&
      /^\s*查\s*询\s*$/.test(button.innerText || button.textContent || ''));
    if (buttons.length !== 1 || buttons[0].disabled || buttons[0].getAttribute?.('aria-disabled') === 'true')
      throw Error('jilin_unique_query_button_required');
    buttons[0].click();
    return true;
  };
  if (preparesDate && (root || !app?.__vue_app__ || !app._vnode || args.component ||
      typeof args.preparePeriod !== 'string' || !['day', 'month'].includes(args.periodKind)))
    throw Error('jilin_native_date_view_not_ready');
  if (formDate !== undefined && (!preparesDate || !formDate || typeof formDate.period !== 'string' ||
      !formDate.period || !Array.isArray(formDate.blank) || !formDate.blank.length ||
      formDate.blank.some(label => typeof label !== 'string' || !label) ||
      new Set([formDate.period, ...formDate.blank]).size !== 1 + formDate.blank.length))
    throw Error('jilin_date_form_contract_invalid');

  if (!root && app?.__vue_app__ && app._vnode && !args.component) {
    const vueApp = app.__vue_app__;
    const active = () => {
      if ((verifiesView && location.pathname !== '/pxf-newSpottrade-out/') ||
          !args.route || route() !== args.route || document.querySelector('#app') !== app ||
          app.__vue_app__ !== vueApp || !app._vnode) throw Error('jilin_frame_route_changed');
    };
    const findNodes = (start, predicate) => {
      const found = [], visited = new Set();
      const visit = vnode => {
        if (!vnode || typeof vnode !== 'object' || visited.has(vnode)) return;
        visited.add(vnode);
        if (predicate(vnode)) found.push(vnode);
        visit(vnode.component?.subTree);
        if (Array.isArray(vnode.children)) vnode.children.forEach(visit);
      };
      visit(start);
      return found;
    };
    const components = (start, name) => findNodes(start, vnode => vnode.component?.type?.name === name);
    const shown = selector => [...app.querySelectorAll(selector)].filter(visible);
    const canEmit = (vnode, listener) => typeof vnode?.props?.[listener] === 'function' &&
      typeof vnode.component?.emit === 'function';
    const emit = (vnode, listener, event, value) => {
      if (!canEmit(vnode, listener)) throw Error('jilin_native_control_event_unbound');
      vnode.component.emit(event, value);
      return true;
    };
    const pagerBinding = () => {
      const pagerElements = shown('.el-pagination');
      const pagers = components(app._vnode, 'ElPagination').filter(vnode => vnode.el === pagerElements[0]);
      if (pagerElements.length !== 1 || pagers.length !== 1) throw Error('jilin_unique_pager_required');
      const pager = pagers[0];
      const currentSize = pager.component.props?.pageSize;
      const pageControls = components(pager.component.subTree, 'ElPaginationPager');
      let currentPage = pageControls[0]?.component.props?.currentPage;
      if ((verifiesView || monthQuery) && pageControls.length < 2) {
        // With a single result page the wrapper can stay visible without its inner pager.
        const outerPage = pager.component.props?.currentPage;
        const activePages = [...pager.el.querySelectorAll('.el-pager .number.is-active,.el-pager .number.active,[aria-current="page"]')]
          .filter(visible).map(element => {
            const value = (element.innerText || element.textContent || '').trim();
            return /^\d+$/.test(value) ? Number(value) : null;
          });
        const observed = [currentPage, outerPage].filter(page => page != null).concat(activePages);
        const agreed = observed[0];
        currentPage = activePages.length <= 1 && observed.every(page => page === agreed) &&
          (pageControls.length === 1 || agreed === 1) ? agreed : null;
      }
      if ((!verifiesView && !monthQuery && pageControls.length !== 1) || pageControls.length > 1 || !validPage(currentPage, currentSize))
        throw Error('jilin_native_page_info_missing');
      return {pager, pageControl: pageControls[0], currentPage, currentSize};
    };
    const pickersFor = input => components(app._vnode, 'ElDatePicker').filter(vnode =>
      findNodes(vnode, node => node.el === input || node.el?.contains?.(input)).length > 0);
    const formLabel = input => {
      const item = input.closest?.('.el-form-item');
      const selector = ':scope > .el-form-item__label, :scope > .el-form-item__label-wrap > .el-form-item__label';
      const labels = item ? [...item.querySelectorAll(selector)].filter(visible) : [];
      const label = labels[0];
      return labels.length === 1 && (!label.htmlFor || label.htmlFor === input.id) ? label.textContent.trim() : null;
    };
    const dateInputs = () => {
      const inputs = shown('input').filter(input => args.dateLabels.includes(
        input.placeholder || input.getAttribute('aria-label') || ''));
      if (!formDate) return inputs;

      // The maintenance form has a day field and optional range fields with
      // identical placeholders. Require the native form labels and an empty range.
      const byLabel = new Map(inputs.map(input => [formLabel(input), input]));
      if (inputs.length !== 1 + formDate.blank.length || byLabel.size !== inputs.length ||
          !byLabel.has(formDate.period) || formDate.blank.some(label => !byLabel.has(label)))
        throw Error('jilin_date_form_changed');
      for (const label of formDate.blank) {
        const input = byLabel.get(label);
        const owners = pickersFor(input);
        const model = owners[0]?.component.props?.modelValue;
        if (input.value !== '' || owners.length !== 1 || (model != null && model !== ''))
          throw Error('jilin_date_form_range_not_blank');
      }
      return [byLabel.get(formDate.period)];
    };
    const periodFormat = {
      day: ['YYYY-MM-DD', /^\d{4}-\d{2}-\d{2}$/],
      month: ['YYYY-MM', /^\d{4}-\d{2}$/],
      year: ['YYYY', /^\d{4}$/]
    }[args.periodKind];
    const dateBinding = (input, period, requireOwner = reviewedView) => {
      const pickers = requireOwner ? pickersFor(input) : components(app._vnode, 'ElDatePicker');
      const picker = pickers[0];
      const props = picker?.component.props;
      const compactMonth = (reviewedView || ['JL264', 'JL295'].includes(args.dataset)) &&
        args.periodKind === 'month' && props?.valueFormat === 'YYYYMM';
      if (pickers.length !== 1 || !periodFormat || !periodFormat[1].test(period) ||
          (!compactMonth && props?.valueFormat !== periodFormat[0]))
        throw Error('jilin_native_date_picker_missing');
      if (input.disabled || props.disabled) throw Error('jilin_native_date_picker_disabled');
      // Element can disable typing while keeping the calendar selectable.
      // Accept that case only with a uniquely bound picker and its native model event.
      const keyboardLocked = preparesDate && requireOwner && props.editable === false;
      if (props.readonly || (input.readOnly && !keyboardLocked)) throw Error('jilin_native_date_picker_readonly');
      const nativePeriod = compactMonth ? period.replace('-', '') : period;
      return {picker, nativePeriod, modelMatches: input.value === period && props.modelValue === nativePeriod};
    };
    const queryButton = () => {
      const buttons = shown('button').filter(button =>
        /^\s*查\s*询\s*$/.test(button.innerText || button.textContent || ''));
      if (buttons.length !== 1 || buttons[0].disabled ||
          ((verifiesView || monthQuery) && buttons[0].getAttribute?.('aria-disabled') === 'true'))
        throw Error('jilin_unique_query_button_required');
      return buttons[0];
    };
    const nativePageTarget = (pager, pageControl, currentPage, page) => {
      // Use the displayed pager once. Assigning Vue props or emitting an inner
      // event on its own does not prove that the containing page has updated.
      if (!pageControl) throw Error('jilin_native_page_control_missing');
      const outerPage = pager.component.props?.currentPage;
      if ((outerPage != null && outerPage !== currentPage) || page === currentPage)
        throw Error('jilin_native_pager_state_changed');
      const entries = [...pager.el.querySelectorAll('.el-pager li.number')].filter(visible);
      const activePages = entries.filter(e => e.matches('.is-active, .active, [aria-current="page"]'));
      const text = e => (e.innerText || e.textContent || '').trim();
      if (activePages.length !== 1 || text(activePages[0]) !== String(currentPage))
        throw Error('jilin_native_pager_state_changed');
      const target = entries.filter(e => text(e) === String(page));
      if (target.length !== 1 || target[0].matches('.is-disabled, [disabled], [aria-disabled="true"]') ||
          pager.component.props?.disabled || typeof target[0].click !== 'function')
        throw Error('jilin_native_page_target_unavailable');
      return target[0];
    };
    const clickNativePage = (pager, pageControl, currentPage, page) => {
      nativePageTarget(pager, pageControl, currentPage, page).click();
      return true;
    };
    const inspect = () => {
      active();
      queryButton();
      const {pager, currentPage, currentSize} = pagerBinding();
      const inputs = dateInputs();
      if (inputs.length !== 1 || args.dateInputCount !== 1 || !periodFormat?.[1].test(inputs[0].value))
        throw Error('jilin_date_input_changed');
      const period = inputs[0].value;
      const listed = pager.component.props?.pageSizes;
      const view = {period, page: currentPage, page_size: currentSize,
        size_listed: Array.isArray(listed) && listed.includes(args.targetSize)};
      if (args.dateAction === undefined) return view;
      if (!['check', 'select', 'verify'].includes(args.dateAction) || currentPage !== 1 || currentSize !== args.targetSize)
        throw Error('jilin_native_date_view_not_ready');
      const {picker, nativePeriod, modelMatches} = dateBinding(inputs[0], args.approvedPeriod);
      if (!canEmit(picker, 'onUpdate:modelValue')) throw Error('jilin_native_control_event_unbound');
      if (args.dateAction === 'verify' && !modelMatches) throw Error('jilin_native_date_model_changed');
      const emitted = args.dateAction === 'select' && !modelMatches;
      if (emitted) emit(picker, 'onUpdate:modelValue', 'update:modelValue', nativePeriod);
      return {...view, date_model_verified: modelMatches, date_event_emitted: emitted};
    };
    if (args.inspectNativeView === true) {
      if (!reviewedView) return null;
      try {
        return inspect();
      } catch (error) {
        if (error instanceof Error && /^jilin_/.test(error.message)) return null;
        throw error;
      }
    }
    const dateViewReady = () => document.readyState === 'complete' && !shown('.el-loading-mask,[aria-busy="true"]').length;
    if (args.navigationFormDate !== undefined) {
      if (!formDate || !['read', 'select'].includes(args.navigationFormDate)) return null;
      try {
        active();
        if (!dateViewReady()) return null;
        queryButton();
        const [input] = dateInputs();
        const period = input.value;
        const current = dateBinding(input, period, true);
        if (!current.modelMatches || !canEmit(current.picker, 'onUpdate:modelValue')) return null;
        if (args.navigationFormDate === 'select') {
          const target = dateBinding(input, args.navigationPeriod, true);
          if (!target.modelMatches) emit(target.picker, 'onUpdate:modelValue', 'update:modelValue', target.nativePeriod);
        }
        return {period};
      } catch (error) {
        if (error instanceof Error && /^jilin_/.test(error.message)) return null;
        throw error;
      }
    }
    const dateView = (period, size, checkQueryControls = true) => {
      active();
      if (!dateViewReady()) throw Error('jilin_native_date_view_not_ready');
      const button = checkQueryControls ? queryButton() : null;
      const inputs = dateInputs();
      if (inputs.length !== 1 || args.dateInputCount !== 1) throw Error('jilin_date_input_changed');
      const page = pagerBinding();
      if (!validPage(1, size) || page.currentSize !== size) throw Error('jilin_page_size_requires_preselection');
      const date = dateBinding(inputs[0], period, true);
      if (checkQueryControls && !canEmit(date.picker, 'onUpdate:modelValue'))
        throw Error('jilin_native_control_event_unbound');
      return {...page, ...date, button, input: inputs[0]};
    };
    const rememberPagination = (period, page, size, view) => {
      const session = args.paginationSession;
      if (!session || typeof session.token !== 'string' || !session.token ||
          ![10, 50, 100, 200].includes(size) ||
          session.period !== period || session.page !== page || session.size !== size) return;
      const documentURL = location.href;
      const rootComponent = app._vnode.component;
      const dataset = args.dataset;
      const route = args.route;
      const input = view.input;
      const pickerComponent = view.picker.component;
      const pagerComponent = view.pager.component;
      const pagerElement = view.pager.el;
      let pageComponent = view.pageControl?.component;
      let previousPage = page;
      let retriedPage = null;
      globalThis[paginationKey] = {
        retry({dataset: currentDataset, route: currentRoute, paginationRetry: wanted}) {
          if (!wanted || wanted.token !== session.token || currentDataset !== dataset || currentRoute !== route ||
              wanted.period !== period || wanted.size !== size || wanted.page !== previousPage ||
              retriedPage === previousPage || location.href !== documentURL) return false;
          let current, action;
          try {
            current = dateView(period, size, false);
            if (app._vnode.component !== rootComponent || current.input !== input ||
                current.picker.component !== pickerComponent || current.pager.component !== pagerComponent ||
                current.pager.el !== pagerElement || (pageComponent && current.pageControl?.component !== pageComponent) ||
                !current.modelMatches) return false;
            if (current.currentPage === wanted.page) {
              if (wanted.page === 1) {
                const button = queryButton();
                action = () => button.click();
              } else {
                if (current.pager.component.props?.disabled || !canEmit(current.pager, 'onCurrentChange')) return false;
                action = () => emit(current.pager, 'onCurrentChange', 'current-change', wanted.page);
              }
            } else {
              if (current.currentPage !== wanted.page - 1) return false;
              const target = nativePageTarget(current.pager, current.pageControl, current.currentPage, wanted.page);
              action = () => target.click();
            }
          } catch (error) {
            if (error instanceof Error && /^jilin_/.test(error.message)) return false;
            throw error;
          }
          retriedPage = wanted.page;
          if (current.pageControl) pageComponent = current.pageControl.component;
          action();
          return true;
        },
        advance({dataset: currentDataset, route: currentRoute, paginationNext: next}) {
          if (!next || next.token !== session.token || currentDataset !== dataset || currentRoute !== route ||
              next.period !== period || next.size !== size || next.page !== previousPage + 1 ||
              !validPage(next.page, next.size) || location.href !== documentURL) return false;
          let target, current;
          try {
            current = dateView(period, size, false);
            if (app._vnode.component !== rootComponent || current.input !== input ||
                current.picker.component !== pickerComponent || current.pager.component !== pagerComponent ||
                current.pager.el !== pagerElement || (pageComponent && current.pageControl?.component !== pageComponent) ||
                current.currentPage !== previousPage || !current.modelMatches) return false;
            target = nativePageTarget(current.pager, current.pageControl, current.currentPage, next.page);
          } catch (error) {
            if (error instanceof Error && /^jilin_/.test(error.message)) return false;
            throw error;
          }
          // Once invoked, this page belongs to the gate's existing settlement
          // path. A click exception must not start another preparation or click.
          // The inner numeric pager can be mounted after the first query
          // when the controls previously showed an empty or single-page view.
          pageComponent = current.pageControl.component;
          previousPage = next.page;
          target.click();
          return true;
        }
      };
    };
    const prepareDate = async () => {
      const {preparePeriod: period, preparePageSize: size} = args;
      const initial = dateView(period, size);
      if (initial.modelMatches) return;
      // The common transport calls prepare before binding its formal request.
      // A native date edit alone is silent on the reviewed pages; a surprise
      // dataset request before the formal call is refused by the existing gate.
      emit(initial.picker, 'onUpdate:modelValue', 'update:modelValue', initial.nativePeriod);
      let previous = null;
      const deadline = Date.now() + 2000;
      while (Date.now() < deadline) {
        await new Promise(resolve => setTimeout(resolve, 100));
        active();
        if (!dateViewReady()) {
          previous = null;
          continue;
        }
        const state = dateView(period, size);
        if (state.modelMatches && previous && state.input === previous.input &&
            state.picker.component === previous.picker.component && state.currentPage === previous.currentPage) return;
        previous = state.modelMatches ? state : null;
      }
      throw Error('jilin_native_date_model_not_stable');
    };
    const preparedTarget = (period, page, size) => {
      if (!validPage(page, size) || period !== args.preparePeriod || size !== args.preparePageSize)
        throw Error('jilin_query_identity_changed');
      const view = dateView(period, size);
      const {button, modelMatches, pager, pageControl, currentPage} = view;
      if (!modelMatches) throw Error('jilin_native_date_model_changed');
      const target = page > 1 || currentPage !== page ? nativePageTarget(pager, pageControl, currentPage, page) : button;
      return {view, target};
    };
    const query = (period, page, size) => {
      active();
      if (preparesDate) {
        const {view, target} = preparedTarget(period, page, size);
        rememberPagination(period, page, size, view);
        noteDispatch(page === 1 ? 'query_click' : 'page_click');
        target.click();
        return true;
      }
      if (!validPage(page, size)) throw Error('jilin_query_identity_changed');
      if (settlementDay && verifySettlementDay(period, page, size)) return true;
      const {pager, pageControl, currentPage, currentSize} = pagerBinding();

      if (args.periodKind !== 'snapshot') {
        const inputs = dateInputs();
        if (inputs.length !== args.dateInputCount) throw Error('jilin_date_input_changed');
        if (page > 1 && inputs.length !== 1 && !settlementDay) throw Error('jilin_native_date_picker_missing');
        const date = (reviewedView || page > 1) && inputs.length === 1 ? dateBinding(inputs[0], period, true) : null;
        if (inputs.some(e => e.value !== period) || (date && !date.modelMatches)) {
          if (monthQuery) throw Error('jilin_native_date_model_changed');
          if (inputs.length !== 1) throw Error('jilin_date_range_requires_preselected_bounds');
          if (page !== 1) throw Error('jilin_new_period_starts_on_first_page');
          if (currentSize !== size) throw Error('jilin_page_size_requires_preselection');
          const {picker, nativePeriod} = date || dateBinding(inputs[0], period);
          noteDispatch('month_update');
          return emit(picker, 'onUpdate:modelValue', 'update:modelValue', nativePeriod);
        }
      }
      if (currentSize !== size) {
        const sizes = pager.component.props?.pageSizes;
        if (page !== 1 || !Array.isArray(sizes) || !sizes.includes(size))
          throw Error('jilin_native_page_size_unlisted');
        return emit(pager, 'onSizeChange', 'size-change', size);
      }
      if (page > 1 || currentPage !== page) return clickNativePage(pager, pageControl, currentPage, page);
      const button = queryButton();
      noteDispatch('query_click');
      button.click();
      return true;
    };

    active();
    delete globalThis[paginationKey];
    // The transport can find this PMOS-owned handle through its Vue 2 lookup.
    // Keep it separate from the site's own components and use it only once.
    const id = 'pmos-jilin-query-binding';
    const name = 'PmosJilinQueryBinding';
    const old = document.getElementById(id);
    if (old) {
      if (old.__vue__?.$options?.name !== name) throw Error('jilin_query_binding_collision');
      old.remove();
    }
    if (preparesDate) {
      await prepareDate();
      const session = args.paginationSession;
      // A cold continuation must see its exact button before binding the formal query.
      if (session?.page > 1) preparedTarget(session.period, session.page, session.size);
      if (document.getElementById(id)) throw Error('jilin_query_binding_collision');
    }
    const marker = document.createElement('span');
    marker.id = id;
    marker.hidden = true;
    marker.__vue__ = {
      $options: {name},
      __pmosJilinDataset: args.dataset,
      async __pmosJilinQuery(period, page, size) {
        if (!marker.isConnected || document.getElementById(id) !== marker)
          throw Error('jilin_query_identity_changed');
        marker.remove();
        return query(period, page, size);
      }
    };
    document.body.appendChild(marker);
    return true;
  }

  if (args.inspectNativeView === true) return null;
  if (!root) {
    if (args.navigationMember) return false;
    throw Error('jilin_loaded_root_missing');
  }
  const all = () => {
    const found = [], seen = new Set();
    const walk = v => { if (!v || seen.has(v)) return; seen.add(v); found.push(v);
      for (const child of v.$children || []) walk(child); };
    walk(root); return found;
  };
  const memberScopeKey = Symbol.for('pmos.jilin.member-scope');
  const licence = args.dataset === 'JL593' && args.component === 'electricityLicence' && args.periodKind === 'snapshot';
  const active = () => {
    if (args.component) {
      if (licence && (location.pathname !== '/pxf-settlement-outnetpub/' ||
          route() !== '/pxf-settlement-outnetpub/columnHomeLeftMenuNew')) throw Error('jilin_frame_route_changed');
      const views = all().filter(v => v.$options?.name === args.component && visible(v.$el));
      const asides = all().filter(v => v.$options?.name === 'chAside');
      if (views.length !== 1 || asides.length !== 1 || asides[0].viewName !== args.component ||
          asides[0].viewCode !== views[0].infoCode) throw Error('jilin_selected_component_changed');
      const view = views[0], aside = asides[0];
      const memberList = args.component === 'marketShowQueryZHC';
      const scopedTree = memberList || licence;
      const trees = [...document.querySelectorAll('.el-tree')].filter(e => !scopedTree ||
        visible(e) && getComputedStyle(e).visibility !== 'hidden').map(e => e.__vue__).filter(Boolean);
      const nodes = trees.flatMap(t => t.getCurrentNode ? [t.getCurrentNode()] : []);
      const selected = nodes.filter(row => {
        const node = scopedTree ? row?.currentNode || row : row;
        return node && (node.label || node.name) === args.title &&
          (view.viewId ? node.guid === view.viewId : node.infoCode === view.infoCode) &&
          (!memberList || node.infoCode === view.infoCode);
      });
      if (selected.length !== 1 || typeof view[licence ? 'getLicenceInfo' : 'queryData'] !== 'function')
        throw Error('jilin_selected_menu_changed');
      if (view.queryParam?.data?.menuId && view.viewId !== view.queryParam.data.menuId)
        throw Error('jilin_query_menu_binding_changed');
      if (licence && (!view.viewId || view.queryParam?.data?.menuId !== view.viewId || !Array.isArray(view.tableData)))
        throw Error('jilin_query_menu_binding_changed');
      if (memberList) {
        const memberType = view.queryParam?.data?.memberType;
        if (!memberType || String(view.fatherCode) !== String(memberType) || !view.pageObj)
          throw Error('jilin_native_member_scope_missing');
        const matchesScope = proof => proof?.dataset === args.dataset && proof.node === selected[0] &&
          proof.infoCode === view.infoCode && proof.view === view && proof.memberType === memberType;
        if (args.navigationMember && args.memberInitializing) {
          if (args.memberType !== String(memberType)) throw Error('jilin_native_member_scope_missing');
          if (!matchesScope(root[memberScopeKey])) {
            root[memberScopeKey] = {dataset: args.dataset, node: selected[0], infoCode: view.infoCode,
              view, memberType, rowsAtSelection: view.resultValue};
          }
        }
        if (!matchesScope(root[memberScopeKey])) throw Error('jilin_native_member_scope_missing');
      }
      return view;
    }
    if (!args.route || route() !== args.route) throw Error('jilin_frame_route_changed');
    return root;
  };
  const memberPager = view => {
    const native = all().filter(vm => vm.$options?.name === 'ElPagination' &&
      view.$el?.contains?.(vm.$el) && visible(vm.$el));
    if (native.length > 1) return null;
    const pager = native[0];
    const model = view.pageObj;
    const sizes = model?.pageSizes;
    if (!Array.isArray(sizes) || !sizes.length || sizes.some(size => !Number.isSafeInteger(size) || size < 1 || size > 1000) ||
        typeof view.handleSize !== 'function' || (pager && (!Array.isArray(pager.pageSizes) ||
          sizes.length !== pager.pageSizes.length || sizes.some(size => !pager.pageSizes.includes(size))))) return null;
    const rows = view.resultValue;
    const hasFreshRows = Array.isArray(rows) && rows.length > 0 && rows !== root[memberScopeKey]?.rowsAtSelection;
    return {sizes: [...new Set(sizes)].sort((left, right) => left - right),
      total: hasFreshRows && Number.isSafeInteger(view.total) && view.total > 0 ? view.total : null};
  };
  if (args.navigationMember) {
    try {
      const view = active();
      return args.memberReadPager ? {pager: memberPager(view)} : true;
    } catch (error) {
      if (error instanceof Error && /^jilin_/.test(error.message)) return false;
      throw error;
    }
  }
  if (licence) {
    const view = active();
    root.__pmosJilinDataset = args.dataset;
    root.__pmosJilinQuery = () => {
      if (location.origin !== 'https://pmos.jl.sgcc.com.cn' || document.querySelector('#app')?.__vue__ !== root ||
          root.__pmosJilinDataset !== args.dataset || active() !== view) throw Error('jilin_query_identity_changed');
      return view.getLicenceInfo();
    };
    return true;
  }
  active();
  const tick = async () => { if (root.$nextTick) await root.$nextTick(); };
  const ownInput = element => {
    let vm = element.__vue__;
    for (let node = element; !vm && node; node = node.parentElement) vm = node.__vue__;
    for (let node = vm; node; node = node.$parent)
      if (node.$options?.name === 'ElDatePicker') return node;
    return null;
  };
  root.__pmosJilinDataset = args.dataset;
  root.__pmosJilinQuery = async function(period, page, size) {
    const vm = active();
    if (root.__pmosJilinDataset !== args.dataset || !validPage(page, size))
      throw Error('jilin_query_identity_changed');
    if (args.component) {
      if (!vm.queryParam?.pageInfo) throw Error('jilin_native_page_info_missing');
      const pagination = args.component === 'marketShowQueryZHC' ? vm.pageObj : vm.queryParam.pageInfo;
      if (args.memberProofPageSize !== undefined) {
        if (args.dataset !== 'JL594' || args.component !== 'marketShowQueryZHC' || page !== 1 ||
            size !== args.memberProofPageSize || !memberPager(vm)?.sizes.includes(size))
          throw Error('jilin_native_page_size_unlisted');
        pagination.pageNum = 1;
        return vm.handleSize(size);
      }
      if (args.memberOnePage !== undefined) {
        const current = memberPager(vm);
        const {size: chosen, total} = args.memberOnePage;
        if (args.component !== 'marketShowQueryZHC' || page !== 1 || !current ||
            current.sizes.find(option => option >= (current.total ?? total)) !== chosen)
          throw Error('jilin_native_page_size_unlisted');
        pagination.pageNum = 1;
        return vm.handleSize(chosen);
      }
      pagination.pageNum = page;
      pagination.pageSize = size;
      // Real menu/market/member identifiers stay on the native component.
      return vm.queryData();
    }
    if (settlementDay && verifySettlementDay(period, page, size)) return true;
    if (args.periodKind !== 'snapshot') {
      const inputs = [...document.querySelectorAll('input')].filter(e => visible(e) &&
        args.dateLabels.includes(e.placeholder || e.getAttribute('aria-label') || ''));
      if (inputs.length !== args.dateInputCount) throw Error('jilin_date_input_changed');
      if (inputs.some(e => e.value !== period)) {
        if (monthQuery) throw Error('jilin_native_date_model_changed');
        // Native date change can itself query. Its Vue event is the one
        // action here; no second query click follows it.
        if (inputs.length !== 1) throw Error('jilin_date_range_requires_preselected_bounds');
        const picker = ownInput(inputs[0]);
        if (!picker || typeof picker.$emit !== 'function') throw Error('jilin_native_date_picker_missing');
        if (page !== 1) throw Error('jilin_new_period_starts_on_first_page');
        picker.$emit('input', period);
        await tick();
        noteDispatch('month_change');
        picker.$emit('change', period);
        return true;
      }
    }
    const pagers = all().filter(v => v.$options?.name === 'ElPagination' && visible(v.$el));
    if (pagers.length === 1) {
      const pager = pagers[0];
      const current = Number(pager.currentPage || pager.internalCurrentPage);
      const currentSize = Number(pager.pageSize || pager.internalPageSize);
      if (currentSize !== size) {
        if (page !== 1 || !Array.isArray(pager.pageSizes) || !pager.pageSizes.includes(size))
          throw Error('jilin_native_page_size_unlisted');
        pager.$emit('size-change', size); return true;
      }
      if (current !== page) { pager.$emit('current-change', page); return true; }
    } else if (page !== 1) throw Error('jilin_unique_pager_required');
    const buttons = [...document.querySelectorAll('button')].filter(e => visible(e) &&
      /^\s*查\s*询\s*$/.test(e.innerText || e.textContent || ''));
    if (buttons.length !== 1 || (monthQuery && (buttons[0].disabled ||
        buttons[0].getAttribute?.('aria-disabled') === 'true' || getComputedStyle(buttons[0]).visibility === 'hidden')))
      throw Error('jilin_unique_query_button_required');
    noteDispatch('query_click');
    buttons[0].click(); return true;
  };
  return true;
}
