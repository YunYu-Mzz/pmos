// Inspect only the selected native component. The two native actions (tree
// selection and this form's query button) never construct an HTTP request.
async ({phase, plan, marker, expected}) => {
  const formalMember = plan.formalMember === true;
  const key = Symbol.for('pmos.directoryEvidence.' + (formalMember ? 'formalMember' : plan.run));
  const retained = () => document[key]?.run === plan.run ? document[key] : null;
  if (phase === 'cleanup') {
    if (retained()) delete document[key];
    return true;
  }
  const memberBound = typeof plan.memberAnchorSha256 === 'string';
  const visible = el => el?.nodeType === 1 && el.isConnected && el.getClientRects().length > 0 &&
    !el.closest('[hidden],[inert],[aria-hidden="true"]') && getComputedStyle(el).visibility === 'visible';
  const route = () => location.origin === plan.origin && location.pathname === plan.documentPath &&
    location.hash.slice(1).split('?')[0] === plan.route;
  const label = value => (value || '').trim().replace(/\s+/g, ' ');
  const scalar = value => typeof value === 'string' && value.trim().length > 0 && value.length <= 256 &&
    [...value].every(char => char.length === 2 || !/[\uD800-\uDFFF]/.test(char));
  const sha = async value => [...new Uint8Array(await crypto.subtle.digest('SHA-256', new TextEncoder().encode(value)))].
    map(byte => byte.toString(16).padStart(2, '0')).join('');
  const views = (onlyVisible = true) => {
    const seen = new Set();
    const visit = vm => {
      if (!vm || seen.has(vm) || seen.size >= 4000) return;
      seen.add(vm);
      for (const child of vm.$children || []) visit(child);
    };
    for (const el of document.querySelectorAll('*')) visit(el.__vue__?.$root || el.__vue__);
    return seen.size < 4000 ? [...seen].filter(vm => !vm._isDestroyed && vm.$el?.isConnected &&
      (!onlyVisible || visible(vm.$el))) : [];
  };
  const locate = () => {
    const settled = phase !== 'configuration' && phase !== 'wire';
    if (!route() || document.readyState !== 'complete' || document.visibilityState === 'hidden' ||
        (settled && [...document.querySelectorAll('.el-loading-mask')].some(visible))) return null;
    const mounted = views();
    const owners = mounted.filter(vm => vm.$options?.name === plan.component);
    if (owners.length !== 1) return null;
    const [owner] = owners;
    const root = owner.$el;
    let view = owner.viewId ?? owner.$props?.viewId ?? owner.$data?.viewId;
    let tree = null;
    // For ordinary directories, only consult the tree when viewId is absent.
    // Reviewed member leaves instead prove the live selector post-config.
    if (!memberBound && (view == null || view === '')) {
      const trees = mounted.filter(vm => vm.$options?.name === 'chAside').map(vm => vm.$refs?.tree)
        .filter(tree => typeof tree?.getCurrentNode === 'function');
      if (trees.length !== 1) return null;
      [tree] = trees;
      view = tree.getCurrentNode()?.guid;
    }
    if (memberBound && (view == null || view === '')) view = null;
    if ((!scalar(view) && !(memberBound && view === null)) ||
        (settled && (owner.loading === true || owner.$data?.loading === true))) return null;
    if (phase === 'configuration') return {owner, root, tree, view};
    const pagers = views(false).filter(vm => vm.$options?.name === 'ElPagination' && root.contains(vm.$el));
    if (pagers.length !== 1) return null;
    const [pager] = pagers;
    const page = pager.internalCurrentPage ?? pager.currentPage;
    const size = pager.internalPageSize ?? pager.pageSize;
    const model = owner.$data?.queryParam ?? owner.queryParam;
    const memberType = plan.member ? model?.data?.memberType : null;
    const modelMenu = model?.data?.menuId ?? null;
    const expectedPage = formalMember ? plan.page : 1;
    const beforeAction = phase === 'ready' || phase === 'click';
    const pageMatches = formalMember && beforeAction ? page === 1 || page === expectedPage - 1 : page === expectedPage;
    if ((!visible(pager.$el) && (expectedPage !== 1 || (pager.total ?? pager.$props?.total) !== 0)) ||
        !pageMatches || !plan.sizes.includes(size) || model?.pageInfo?.pageNum !== page || model.pageInfo.pageSize !== size ||
        (plan.member ? !scalar(memberType) || (modelMenu !== null &&
            (memberBound ? !scalar(modelMenu) : modelMenu !== view)) : modelMenu !== view)) return null;
    // Do not dump the model or infer column identity from a weak display
    // field. The member endpoint separately echoes its selector on the wire.
    return {owner, root, tree, view, pager, page, size, memberType, modelMenu};
  };
  const sameMount = (a, b) => b && a.owner === b.owner && a.root === b.root && a.tree === b.tree && a.view === b.view;
  const same = (a, b) => sameMount(a, b) && a.pager === b.pager && a.page === b.page && a.size === b.size &&
    a.memberType === b.memberType && a.modelMenu === b.modelMenu;
  const menuMatches = async view => (memberBound && view === null) || await sha(view) === plan.menuSha256;

  if (phase === 'configuration') {
    const current = locate();
    if (!current || !await menuMatches(current.view) || !sameMount(current, locate()) || retained()) return null;
    const mount = crypto.randomUUID().replaceAll('-', '');
    Object.defineProperty(document, key, {configurable: true, value: {...current, mount, run: plan.run, clicked: false}});
    return mount;
  }

  const click = (saved, current, control) => {
    saved.clicked = true;
    saved.action = marker;
    // Carry the native initiator across Vue's nextTick and promise callbacks.
    ({[marker]() { HTMLElement.prototype.click.call(control); }})[marker]();
    return true;
  };
  const queryButton = root => {
    const buttons = [...root.querySelectorAll('button')].filter(el => visible(el) && !el.matches(':disabled') &&
      !el.closest('.el-table,table,.el-pagination,[aria-disabled="true"],.is-disabled,.is-loading') &&
      getComputedStyle(el).pointerEvents !== 'none' && label(el.innerText || el.textContent) === label(plan.queryText));
    return buttons.length === 1 && buttons[0].type === 'button' ? buttons[0] : null;
  };

  if (phase === 'click' && !formalMember) {
    const saved = retained();
    const current = locate();
    if (!saved || saved.clicked || saved.mount !== expected || !same(saved, current) ||
        !/^pmosDirectoryQuery_[0-9a-f]{32}$/.test(marker)) return false;
    const button = queryButton(current.root);
    return button ? click(saved, current, button) : false;
  }

  // A finished network response can precede Vue's rendering, especially
  // when the native handler shows a loading mask while the query runs.
  if (plan.formalEmpty && phase === 'after') {
    await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
  }
  const current = locate();
  if (!current || !await menuMatches(current.view)) return null;
  const {root, view, page, size, memberType, pager, modelMenu} = current;
  const member_type_sha256 = plan.member ? await sha(JSON.stringify(memberType)) : null;
  if (memberBound && (member_type_sha256 !== plan.memberAnchorSha256 ||
      (modelMenu !== null && !await menuMatches(modelMenu)))) return null;
  const model_sha256 = memberBound ? member_type_sha256 : await sha(JSON.stringify({menuId: view}));
  if (!same(current, locate())) return null;
  const saved = retained();
  if (!saved || saved.mount !== expected || !sameMount(saved, current)) return null;
  if (formalMember) {
    if (phase === 'ready' && !saved.pager) saved.pager = pager;
    if (saved.pager !== pager) return null;
    const way = `${plan.page}/${size}`;
    if (phase === 'ready') {
      if (saved.lastPage >= plan.page) return null;
      saved.ready = {way, page};
    } else if (phase === 'click') {
      if (saved.lastPage >= plan.page || saved.ready?.way !== way || saved.ready.page !== page ||
          !/^pmosDirectoryQuery_[0-9a-f]{32}$/.test(marker)) return false;
      const usable = el => visible(el) && !el.matches(':disabled,.disabled,.is-disabled,.active,.is-active') &&
        !el.closest('[aria-disabled="true"]') && getComputedStyle(el).pointerEvents !== 'none';
      const options = [...pager.$el.querySelectorAll('.el-pager li.number')].filter(el =>
        usable(el) && label(el.innerText || el.textContent) === String(plan.page));
      // A warm continuation normally clicks Next. A cold mount can only
      // resume at an exact page that its native pager actually offers.
      const next = page + 1 === plan.page ? [...pager.$el.querySelectorAll('button.btn-next')].filter(usable) : [];
      const control = plan.page === 1 ? queryButton(root) :
        options.length === 1 ? options[0] : options.length === 0 && next.length === 1 ? next[0] : null;
      if (!control) return false;
      saved.lastPage = plan.page;
      return click(saved, current, control);
    } else if (saved.lastPage !== plan.page || saved.action !== marker) {
      return null;
    }
  } else {
    if (phase === 'ready' && !saved.pager) Object.assign(saved, {pager, page, size, memberType, modelMenu});
    if (!same(saved, current)) return null;
  }
  const result = {mount: saved.mount, model_sha256, member_type_sha256, page, size};
  if (phase !== 'after') return result;

  const tables = views().filter(vm => vm.$options?.name === 'ElTable' && root.contains(vm.$el));
  if (tables.length !== 1) return {...result, empty_ui: null};
  const [table] = tables;
  const fullRows = table.$props?.data ?? table.data;
  const rendered = table.store?.states?.data;
  const markers = [...table.$el.querySelectorAll('.el-table__empty-text')].filter(visible);
  const text = markers.length === 1 ? label(markers[0].innerText || markers[0].textContent) : '';
  const total = pager.total ?? pager.$props?.total;
  const acceptedMarker = plan.formalEmpty ? /^(?:暂无数据|无数据|No data)$/ : /^(?:暂无数据|无数据|No data)$/i;
  const empty_ui = Array.isArray(fullRows) && fullRows.length === 0 && Array.isArray(rendered) && rendered.length === 0 &&
    ![...table.$el.querySelectorAll('.el-table__row')].some(visible) && total === 0 &&
    acceptedMarker.test(text) ? {marker_sha256: await sha(text), total: 0} : null;
  if (retained() !== saved || !same(current, locate()) || (empty_ui &&
      (!visible(markers[0]) || label(markers[0].innerText || markers[0].textContent) !== text ||
       (pager.total ?? pager.$props?.total) !== 0 || (table.$props?.data ?? table.data)?.length !== 0 ||
       table.store?.states?.data?.length !== 0 || plan.formalEmpty && (
         !visible(table.$el) || [...table.$el.querySelectorAll('.el-table__row')].some(visible))))) return null;
  return {...result, empty_ui};
}
