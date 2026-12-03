({origin, documentPath, route, menuSha256}) => {
  const encoder = new TextEncoder();
  const digest = async value => Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256', encoder.encode(value))),
    byte => byte.toString(16).padStart(2, '0')).join('');
  const visible = element => element?.nodeType === 1 && element.isConnected && element.getClientRects().length > 0 &&
    !element.closest('[hidden],[aria-hidden="true"]') && getComputedStyle(element).visibility !== 'hidden';
  const sameRoute = () => location.origin === origin && location.pathname === documentPath &&
    location.hash.split('?')[0] === '#' + route;
  const visibleViews = () => {
    const visited = new Set();
    const visit = vm => {
      if (!vm || visited.has(vm)) return;
      visited.add(vm);
      for (const child of vm.$children ?? []) visit(child);
    };
    for (const element of document.querySelectorAll('*')) visit(element.__vue__?.$root || element.__vue__);
    return [...visited].filter(vm => visible(vm.$el));
  };
  const resolve = () => {
    if (!sameRoute() || document.visibilityState === 'hidden') return null;
    const views = visibleViews();
    const candidates = views.filter(vm => vm.$options?.name === 'operationOrganizationQuery');
    if (candidates.length !== 1) return null;
    const [owner] = candidates;
    const view = owner.$data?.viewId ?? owner.$props?.viewId;
    if (typeof view === 'string' && view) return {owner, menu: view, source: 'viewId'};
    const selected = views.filter(vm => vm.$options?.name === 'ElTree')
      .map(vm => vm.store?.currentNode?.data?.guid).filter(guid => typeof guid === 'string' && guid);
    return selected.length === 1 ? {owner, menu: selected[0], source: 'tree'} : null;
  };
  const paths = [
    ['viewId'], ['menuId'], ['menuCode'], ['columnId'], ['columnCode'], ['infoCode'],
    ['publishType'], ['informationTypeId'],
  ];
  const containers = [[], ['queryParam'], ['queryParam', 'data'], ['queryParams'], ['queryParams', 'data'],
    ['queryModel'], ['queryModel', 'data'], ['searchForm'], ['form']];
  const readPath = (model, path) => {
    for (const key of path) {
      if (model === null || typeof model !== 'object' || !Object.hasOwn(model, key)) return undefined;
      model = model[key];
    }
    return model;
  };
  const fields = owner => {
    const output = [];
    for (const root of ['$data', '$props']) {
      for (const container of containers) {
        for (const leaf of paths) {
          const path = [...container, ...leaf];
          const item = readPath(owner[root], path);
          if (item === undefined) continue;
          const type = item === null ? 'null' : Array.isArray(item) ? 'array' : typeof item;
          const scalar = item === null || typeof item === 'boolean' || Number.isSafeInteger(item) ||
            (typeof item === 'string' && [...item].every(char => char.length === 2 || !/[\uD800-\uDFFF]/.test(char)));
          const field = {path: [root, ...path].join('.'), type};
          output.push(scalar ? digest(JSON.stringify(item)).then(sha256 => ({...field, sha256})) : {...field, sha256: null});
        }
      }
    }
    return Promise.all(output);
  };
  const generation = crypto.randomUUID().replaceAll('-', '');
  let mounted = null;
  let root = null;
  return async stable => {
    const previous = resolve();
    if (!previous || await digest(previous.menu) !== menuSha256) return null;
    const {owner} = previous;
    const element = owner.$el;
    if (stable && (owner !== mounted || element !== root || document.readyState !== 'complete' ||
      [...document.querySelectorAll('.el-loading-mask')].some(visible))) return null;
    const result = await fields(owner);
    const current = resolve();
    if (current?.owner !== owner || current.menu !== previous.menu || current.source !== previous.source ||
      owner.$el !== element) return null;
    if (!stable) {
      mounted = owner;
      root = element;
    }
    return {generation, fields: result, menu_matches: previous.source === 'viewId'};
  };
}
