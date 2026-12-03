// Inspect the rendered Vue listeners. The optional action rechecks the selected
// control against the wire row and reference before it can click.
async (owner, plan, visible, sameView, action, remember) => {
  const pathValue = (value, path) => path.split('.').reduce((item, key) => item?.[key], value);
  const digest = async value => Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256',
    new TextEncoder().encode(value))), byte => byte.toString(16).padStart(2, '0')).join('');
  const same = (left, right) => left.length === right.length && left.every((value, i) => value === right[i]);
  const scalar = value => typeof value === 'string' && value !== '' || Number.isSafeInteger(value);
  const tableViews = () => {
    const found = [];
    const stack = [...(owner.$children || [])];
    while (stack.length) {
      const vm = stack.pop();
      if (vm.$options?.name === 'ElTable' && visible(vm.$el) && owner.$el.contains(vm.$el)) found.push(vm);
      stack.push(...(vm.$children || []));
    }
    return found;
  };
  const tables = tableViews();
  if (tables.length !== 1) return 'table_unconfirmed';
  const [table] = tables;
  const tableBody = () => {
    const wrapper = table.$refs?.bodyWrapper;
    if (!wrapper || !table.$el.contains(wrapper)) return null;
    const bodies = wrapper.querySelectorAll(':scope > table > tbody');
    return bodies.length === 1 ? bodies[0] : null;
  };
  const body = tableBody();
  const rows = table.store?.states?.data;
  if (!Array.isArray(rows) || !rows.length) return 'rows_unavailable';
  if (!visible(body) || rows.length > 1000) return 'table_unconfirmed';
  const modelRows = rows.slice();
  const columns = modelRows.map(row => pathValue(row, plan.columnPath));
  if (!columns.every(scalar) ||
      !(await Promise.all(columns.map(value => digest(JSON.stringify(value))))).every(hash => hash === plan.columnSha256))
    return 'row_ownership_unconfirmed';
  if (!sameView()) return 'view_unconfirmed';
  if (!same(tables, tableViews()) || tableBody() !== body || !Array.isArray(table.store?.states?.data) ||
      !same(modelRows, table.store.states.data) || !same(columns, modelRows.map(row => pathValue(row, plan.columnPath))))
    return 'table_unconfirmed';
  // The primary body renders store.states.data in order. Fixed column copies
  // and expanded rows do not supply the row's controls.
  const domRows = [...body.querySelectorAll(':scope > tr.el-table__row')];
  if (domRows.length !== modelRows.length) return 'table_unconfirmed';

  const listeners = new Map();
  const seen = new Set();
  const vnode = table._vnode;
  const walk = [vnode];
  while (walk.length) {
    const node = walk.pop();
    if (!node || seen.has(node)) continue;
    seen.add(node);
    if (seen.size > 20000) return 'table_unconfirmed';
    if (node.elm?.nodeType === 1 && body.contains(node.elm)) {
      const events = [node.data?.on, node.data?.nativeOn, node.componentOptions?.listeners];
      const bindings = listeners.get(node.elm) || [];
      for (const handlers of events) {
        for (const [event, handler] of Object.entries(handlers || {})) {
          if (event.replace(/^[&!~]+/, '') === 'click') bindings.push([node.context, handler]);
        }
      }
      if (bindings.length) listeners.set(node.elm, bindings);
    }
    walk.push(...(node.children || []), node.componentInstance?._vnode);
  }
  const sourceOf = fn => typeof fn === 'function' ? Function.prototype.toString.call(fn).slice(0, 8192) : '';
  const resolveMethod = (context, fn) => {
    if (typeof fn !== 'function') return null;
    const methods = context?.$options?.methods || {};
    for (const [name, method] of Object.entries(methods)) {
      if (typeof method === 'function' && (fn === method || fn === context[name])) return [name, method];
    }
    // Vue's simple compiled inline-call form may pass the current row.
    const source = sourceOf(fn);
    const calls = [...Object.keys(methods)].filter(name => /^[A-Za-z_$][\w$]{0,79}$/.test(name) &&
      new RegExp('(?:^|[^\\w$.])(?:[\\w$]+\\.)?' + name.replaceAll('$', '\\$') + '\\s*\\(').test(source));
    // The render wrapper can contain modifiers, minified VM aliases and row
    // arguments. An ambiguous call site remains unresolved.
    return calls.length === 1 && typeof methods[calls[0]] === 'function' ? [calls[0], methods[calls[0]]] : null;
  };
  const handlerBehavior = sources => {
    const signals = [
      ['popup', /\b(?:window|globalThis)\.open\s*\(|\.(?:showModal|\$alert)\s*\(/],
      ['blob', /\b(?:URL|webkitURL)\.createObjectURL\s*\(/],
      ['detail_page', /\.\$router\.(?:push|replace)\s*\(/],
    ].filter(([, pattern]) => sources.some(source => pattern.test(source)));
    return signals.length === 1 ? signals[0][0] : 'handler_unresolved';
  };
  const safeNames = (names, ids) => names.length <= 32 && names.every(name => name.length > 0 && name.length <= 80 &&
    !/[\u0000-\u001f\u007f\ud800-\udfff]/u.test(name) && !ids.has(name));
  const decode = value => { try { return decodeURIComponent(value); } catch { return value; } };
  const pathPattern = (path, ids) => path.split('/').map(part => {
    const value = decode(part);
    const extension = /\.(pdf|docx?|xlsx?|zip)$/i.exec(value)?.[1];
    if (extension) return ':file.' + extension.toLowerCase();
    if (part && (!/^[A-Za-z][A-Za-z0-9_-]{0,79}$/.test(part) || /^[a-f\d-]{16,}$/i.test(part) ||
        [...ids].some(id => value === id || id.length >= 6 && value.includes(id)))) return ':part';
    return part;
  }).join('/');
  const handlerSignals = (names, sources, ids) => {
    const signals = [
      ['window_open', /\b(?:window|globalThis)\.open\s*\(|\bwindow\[['"]open['"]\]\s*\(/],
      ['location', /\blocation\s*(?:=|\.\s*(?:(?:href|hash)\s*=|(?:assign|replace)\s*\())/],
      ['create_object_url', /\bcreateObjectURL\s*\(/],
      ['anchor_download', /\.download\s*=|\.setAttribute\(\s*['"]download['"]/],
      ['router', /\.\$router\.(?:push|replace)\s*\(/],
    ].filter(([, pattern]) => sources.some(source => pattern.test(source))).map(([kind]) => kind);
    const paths = new Set();
    for (const source of sources) {
      for (const [, literal] of source.matchAll(/['"`](\/(?!\/)[^'"`\s\\]{1,512})['"`]/g)) {
        const path = literal.split(/[?#]/, 1)[0];
        // Ignore route fragments and parameter expressions masquerading as paths.
        if (/^\/[A-Za-z0-9_/.%-]*[A-Za-z][A-Za-z0-9_/.%-]*$/.test(path)) paths.add(pathPattern(path, ids));
      }
    }
    return {methods: [...names].filter(name => /^[A-Za-z_$][\w$]{0,79}$/.test(name) && !ids.has(name)).sort().slice(0, 16),
      paths: [...paths].sort().slice(0, 16), signals};
  };
  const inspect = (element, ids) => {
    const hasHref = element.localName === 'a' && element.hasAttribute('href');
    let parsed = null;
    if (hasHref) {
      try { parsed = new URL(element.getAttribute('href'), document.baseURI); } catch { /* No parseable href. */ }
    }
    const url = ['http:', 'https:'].includes(parsed?.protocol) ? parsed : null;
    const hrefKind = url ? 'http' : ['blob:', 'data:'].includes(parsed?.protocol) ? parsed.protocol.slice(0, -1)
      : hasHref ? 'other' : null;
    const sameOrigin = url || hrefKind === 'blob' ? parsed.origin === plan.origin : null;
    const attributes = element.getAttributeNames().filter(name => name.startsWith('data-')).sort();
    const query = url ? [...new Set(url.searchParams.keys())].sort() : [];
    if (!safeNames(attributes, ids) || !safeNames(query, ids)) return null;
    const rawParts = url?.pathname.split('/') || [];
    const parts = rawParts.map(decode);
    const containsId = part => ids.has(part) || part.split(/[^\p{L}\p{N}_-]+/u).some(value => ids.has(value));
    const path = parts.map((part, index) => {
      if (containsId(part) || /^(?:[0-9]+|[a-f\d-]{16,})$/i.test(part) || part.length > 80) return ':id';
      if (index === parts.length - 1 && /\.pdf$/i.test(part)) return ':file.pdf';
      return rawParts[index];
    }).join('/');
    const targetAttribute = element.getAttribute('target') ?? (hasHref ? document.querySelector('base[target]')?.getAttribute('target') : null);
    const keyword = targetAttribute?.toLowerCase() ?? null;
    const target = [null, '', '_self', '_blank', '_parent', '_top', '_unfencedtop'].includes(keyword) ? keyword : ':named';
    const download = element.hasAttribute('download');
    const handlers = listeners.get(element) || [];
    const inline = element.getAttribute('onclick');
    const onClick = element.onclick;
    const hasHandler = handlers.length > 0 || inline !== null || typeof onClick === 'function';
    const sources = [inline?.slice(0, 8192) || '', sourceOf(onClick)];
    const methods = new Set();
    for (const [context, handler] of handlers) {
      const functions = handler?.fns ?? handler;
      for (const fn of (Array.isArray(functions) ? functions : [functions])) {
        const method = resolveMethod(context, fn);
        if (method) methods.add(method[0]);
        if (sources.length < 32) sources.push(sourceOf(method?.[1] || fn));
        if (!method) continue;
        for (const [, name] of sourceOf(method[1]).matchAll(/\bthis\.([A-Za-z_$][\w$]{0,79})\s*\(/g)) {
          if (sources.length >= 32) break;
          const available = context.$options.methods;
          if (Object.hasOwn(available, name)) sources.push(sourceOf(available[name]));
        }
      }
    }
    let behavior = 'unknown';
    if (hasHandler) behavior = handlerBehavior(sources);
    else if (hrefKind === 'blob') behavior = 'blob';
    else if (hasHref && download && (sameOrigin || hrefKind === 'data')) behavior = 'direct_download';
    else if (url && target === '_blank') behavior = 'new_tab';
    else if (url && target === ':named') behavior = 'named_window';
    else if (url && /(?:^|[/#_-])(?:detail|details)(?:$|[/#?_-])/i.test(url.pathname + url.hash)) behavior = 'detail_page';
    else if (url) behavior = 'navigation';
    return {element_type: element.localName, anchor_has_href: hasHref, same_origin: sameOrigin,
      path: path && path.length <= 512 ? path : null, query_names: query, data_attributes: attributes,
      target, target_blank: target === '_blank', download, has_click_handler: hasHandler,
      vue_method: methods.size ? true : hasHandler ? null : false, href_kind: hrefKind,
      ...(hasHandler ? {handler: handlerSignals(methods, sources, ids)} : {}),
      pdf_path: url ? /\.pdf$/i.test(parts.at(-1)) : null, expected_behavior: behavior,
      query_id_matches: Object.fromEntries(query.map(name => {
        const values = url.searchParams.getAll(name);
        return [name, values.length === 1 && ids.has(values[0])];
      })),
      data_id_matches: Object.fromEntries(attributes.map(name => [name, ids.has(element.getAttribute(name))])),
      path_id_matches: parts.some(part => ids.has(part))};
  };
  const references = row => {
    let refs = pathValue(row, plan.attachmentPath);
    if (typeof refs === 'string' && refs.length <= 65536) {
      try { refs = JSON.parse(refs); } catch { return null; }
    }
    return Array.isArray(refs) && refs.length && refs.length <= 100 ? refs.map(ref => pathValue(ref, plan.idPath)) : null;
  };
  const rowControls = parent => [...parent.querySelectorAll('*')].filter(element => visible(element) &&
    element.closest('tr') === parent && (element.matches('a,button,[role="button"],[onclick]') || listeners.has(element)));
  if (action) {
    const row = action.row;
    const parent = domRows[row];
    const values = references(modelRows[row]);
    const parentId = pathValue(modelRows[row], plan.parentIdPath);
    if (!visible(parent) || !scalar(parentId) || modelRows.filter(item => pathValue(item, plan.parentIdPath) === parentId).length !== 1 ||
        values?.length !== 1 || !scalar(values[0]) ||
        await digest(JSON.stringify(parentId)) !== action.parent_sha256 || await digest(JSON.stringify(values[0])) !== action.reference_sha256)
      return 'wire_row_unconfirmed';
    const controls = rowControls(parent);
    if (controls.length !== 1) return 'control_not_unique';
    const [control] = controls;
    const ids = new Set([String(parentId), String(values[0])]);
    const structure = inspect(control, ids);
    if (!structure || !action.matches(control, structure)) return 'control_changed';
    if (control.matches(':disabled') || control.closest('[inert],[aria-disabled="true"],.is-disabled,.is-loading') ||
        getComputedStyle(control).pointerEvents === 'none') return 'control_disabled';
    const stillSelected = () => sameView() && same(tables, tableViews()) && tableBody() === body && table._vnode === vnode &&
        same(domRows, [...body.querySelectorAll(':scope > tr.el-table__row')]) && Array.isArray(table.store?.states?.data) &&
        same(modelRows, table.store.states.data) && same(columns, modelRows.map(item => pathValue(item, plan.columnPath))) &&
        pathValue(modelRows[row], plan.parentIdPath) === parentId && same(values, references(modelRows[row]) || []) &&
        same(rowControls(parent), controls) && action.matches(control, inspect(control, ids)) && !control.matches(':disabled') &&
        !control.closest('[inert],[aria-disabled="true"],.is-disabled,.is-loading') && getComputedStyle(control).pointerEvents !== 'none';
    if (!stillSelected()) return 'wire_row_unconfirmed';
    return action.prepare(control, body, ids, pathPattern, stillSelected);
  }
  return plan.positions.map(row => {
    const parent = domRows[row];
    if (!visible(parent)) return {row, status: 'row_unavailable', controls: []};
    const values = references(modelRows[row]);
    if (!values?.every(scalar)) return {row, status: 'references_unavailable', controls: []};
    const ids = new Set(values.map(String));
    const parentId = plan.parentIdPath && pathValue(modelRows[row], plan.parentIdPath);
    if (scalar(parentId)) ids.add(String(parentId));
    const controls = rowControls(parent);
    const structures = controls.length <= 32 ? controls.map(element => inspect(element, ids)) : [null];
    if (structures.includes(null)) return {row, status: 'controls_unconfirmed', controls: []};
    if (row === plan.clickRow && controls.length === 1) remember?.(controls[0], structures[0]);
    return {row, status: structures.length ? 'inspected' : 'no_controls', controls: structures};
  });
}
