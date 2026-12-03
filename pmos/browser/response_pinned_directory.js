// Arm one already reviewed native query without wrapping the sender.
async args => {
  const fail = facts => {
    const error = new Error('production_query_hook_unavailable');
    if (facts) error.pmosPinnedPreparation = facts;
    throw error;
  };
  const {audit, pinnedPager} = args;
  const mounts = document[Symbol.for('pmos.heilongjiang.readyMounts')];
  const binding = window[audit?.binding];
  if (args.periodKind !== 'snapshot' || audit?.ownership?.mode !== 'response_pinned' ||
      typeof binding !== 'function' || !args.match || !args.call) fail();

  const views = roots => {
    const seen = new Set();
    const visit = vm => {
      if (!vm || seen.has(vm)) return;
      seen.add(vm);
      for (const child of vm.$children || []) visit(child);
    };
    for (const root of roots) visit(root);
    return [...seen];
  };
  const matches = vm => vm.$options && vm.$options.name === args.reportComponent && (args.component === '*' ||
    String(vm.$options.name || '').toLowerCase() === args.component.toLowerCase()) &&
    Object.entries(args.match).every(([key, value]) => vm[key] === value);
  const owners = views([...document.querySelectorAll('*')].map(element => element.__vue__?.$root || element.__vue__)).filter(matches);
  if (owners.length !== 1) fail();
  const [owner] = owners;
  const original = Symbol.for('pmos.responsePinnedDirectory.original');
  const current = owner[args.call];
  const native = current?.[original] ?? current;
  const preparePage = native?.[Symbol.for('pmos.responsePinnedDirectory.preparePage')];
  const mount = mounts?.get(owner);
  if (typeof native !== 'function' || !mount || mount.id !== audit.mount) fail();

  const visible = element => element?.isConnected && element.getClientRects().length &&
    getComputedStyle(element).visibility !== 'hidden';
  const route = location.href;
  const menu = owner.$props?.viewId ?? owner.viewId;
  const readModel = () => owner.$data?.queryParam?.data?.menuId ?? owner.queryParam?.data?.menuId;
  const sha = async text => [...new Uint8Array(await crypto.subtle.digest('SHA-256', new TextEncoder().encode(text)))].
    map(byte => byte.toString(16).padStart(2, '0')).join('');
  let invoked = false;
  const call = async function (...parameters) {
    if (this !== owner || invoked) fail();
    invoked = true;
    const start = performance.now();
    const facts = {mount_ready: false, model_checked: false, menu_matches_view: false,
      configuration_bridge_returned: false, ownership_begin_called: false, ownership_begin_accepted: false};
    const refused = () => fail({...facts, component_elapsed_ms: Math.floor(performance.now() - start)});
    const checkMount = () => {
      facts.mount_ready = Boolean(location.href === route && location.pathname === args.documentPath &&
        location.hash.split('?')[0] === '#' + args.route && mounts.get(owner) === mount && mount.root === owner.$el &&
        matches(owner) && visible(owner.$el) && visible(mount.button) && !mount.button.disabled &&
        owner.$el.contains(mount.button) && typeof menu === 'string' && menu && (owner.$props?.viewId ?? owner.viewId) === menu);
      if (!facts.mount_ready) refused();
    };
    const readReady = () => {
      const currentMenu = readModel();
      facts.model_checked = true;
      facts.menu_matches_view = currentMenu === menu;
      facts.loading_mask_visible = [...document.querySelectorAll('.el-loading-mask')].some(visible);
      return {currentMenu, busy: owner.loading === true || owner.$data?.loading === true || facts.loading_mask_visible};
    };
    const checkModel = () => {
      checkMount();
      if (readReady().busy || !facts.menu_matches_view) refused();
    };
    const checkPager = (prepared, expected) => {
      let page, size;
      try { ({page, size} = prepared.readPager()); } catch {}
      facts.page_model_matches = Number.isSafeInteger(page) && expected.includes(page) && size === pinnedPager.size;
      if (!facts.page_model_matches) refused();
      return {page, size};
    };
    const prepareMountedPage = (_, page, size) => {
      // The response-pinned binder is the ordinary query binder. The old
      // sender adapter is not installed, so prepare the visible native pager here.
      const findPager = () => views([owner]).filter(vm => vm.$options?.name === 'ElPagination' &&
        visible(vm.$el) && vm.$el.matches('.el-pagination') && owner.$el.contains(vm.$el));
      const pageInfo = () => owner.$data?.queryParam?.pageInfo ?? owner.queryParam?.pageInfo;
      const [pager, extra] = findPager();
      if (!pager || extra || typeof pager.$emit !== 'function') refused();
      const readPager = () => {
        const current = findPager();
        if (current.length !== 1 || current[0] !== pager ||
            Number(pager.internalPageSize ?? pager.pageSize) !== size) refused();
        const model = pageInfo();
        return {page: Number(model?.pageNum), size: Number(model?.pageSize)};
      };
      return {readPager, flip: () => pager.$emit('current-change', page)};
    };
    const traceQuery = prepared => {
      const key = Symbol.for('pmos.responsePinnedDirectory.pageTrace');
      document[key]?.restore();
      const descriptor = Object.getOwnPropertyDescriptor(owner, 'queryData');
      const query = descriptor?.value;
      if (typeof query !== 'function' || !descriptor.writable) refused();
      const marker = 'pmosPinnedPage_' + audit.token;
      const marked = {[marker](...parameters) { return query.apply(this, parameters); }}[marker];
      const restore = () => {
        if (owner.queryData === wrapped) Object.defineProperty(owner, 'queryData', descriptor);
        if (document[key]?.restore === restore) delete document[key];
      };
      const wrapped = function (...parameters) {
        let matchesPage = false;
        try {
          checkMount();
          const {page, size} = prepared.readPager();
          matchesPage = this === owner && document[key]?.restore === restore && readModel() === menu &&
            page === pinnedPager.page && size === pinnedPager.size;
        } catch {}  // An unmarked native request still goes through the gate.
        if (!matchesPage) return query.apply(this, parameters);
        restore();
        return marked.apply(this, parameters);
      };
      Object.defineProperty(owner, 'queryData', {...descriptor, value: wrapped});
      document[key] = {token: audit.token, restore};
      return restore;
    };
    checkMount();
    if (await sha(menu) !== args.menuIdentitySha256) refused();
    const [period, page, size] = parameters;
    if (pinnedPager) {
      facts.pager_action_ready = false;
      if (period !== args.preparePeriod || page !== pinnedPager.page || page < 2 ||
          size !== pinnedPager.size || size !== args.preparePageSize) refused();
    } else if (page > 1) {
      refused();  // The generic query call is never the continuation action.
    }

    const deadline = performance.now() + 10_000;
    const proof = {mount: audit.mount, generation: audit.ownership.generation};
    for (;;) {
      checkMount();
      if (performance.now() >= deadline) refused();
      const {currentMenu, busy} = readReady();
      if (!busy && facts.menu_matches_view) {
        // The gate binds the sequence to a successful request on this mount.
        // Query-model snapshots must agree before and after the bridge call.
        const configuration_sequence = await binding(audit.token, 'ownership_configuration', proof);
        if (Number.isSafeInteger(configuration_sequence) && configuration_sequence > 0) {
          facts.configuration_bridge_returned = true;
          const model_sha256 = await sha(JSON.stringify({menuId: currentMenu}));
          checkModel();
          if (model_sha256 !== args.modelSha256) refused();
          let prepared, before;
          if (pinnedPager) {
            const prepare = preparePage ?? prepareMountedPage;
            try { prepared = await prepare.call(owner, period, page, size); } catch { refused(); }
            if (typeof prepared?.readPager !== 'function' || typeof prepared.flip !== 'function') refused();
            facts.pager_action_ready = true;
            checkModel();
            if (performance.now() >= deadline) refused();
            before = checkPager(prepared, preparePage ? [page] : [1, page - 1]);
          }
          facts.ownership_begin_called = true;
          try {
            facts.ownership_begin_accepted = await binding(audit.token, 'ownership_begin',
              {...proof, model_sha256, configuration_sequence, ...(pinnedPager && {pager: pinnedPager})}) === true;
          } catch {
            facts.ownership_begin_rejection = 'bridge_error';
            refused();
          }
          if (!facts.ownership_begin_accepted) {
            facts.ownership_begin_rejection = 'bridge_denied';
            refused();
          }
          checkModel();
          if (prepared) {
            checkPager(prepared, [before.page]);
            // Mark only the native query that sees the requested model. The
            // browser carries this caller in its request initiator stack.
            const restore = traceQuery(prepared);
            try {
              const result = prepared.flip();
              if (result && typeof result.catch === 'function') result.catch(restore);
            } catch (error) {
              restore();
              throw error;
            }
          } else {
            const result = native.apply(owner, parameters);
            if (result && typeof result.catch === 'function') result.catch(() => {});
          }
          return true;
        }
      }
      await new Promise(resolve => setTimeout(resolve, Math.max(0, Math.min(100, deadline - performance.now()))));
    }
  };
  // A following page can prepare on the same Vue instance. Keep the old
  // wrapper one-shot and arm the underlying binder afresh for the new token.
  Object.defineProperty(call, original, {value: native});
  Object.defineProperty(owner, args.call, {configurable: true, value: call});
  return true;
}
