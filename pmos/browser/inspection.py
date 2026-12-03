"""Read loaded DOM/component data only. No fetch, dropdown clicks or API construction."""

TREE_JS = r"""() => { // PMOS_OBSERVE_TREE
  const menus = [], seen = new Set();
  const route = v => typeof v === 'string' ? v.split('?')[0] : null;
  function add(id, url, path, source) {
    const route_requires_click = typeof url === 'string' && url.includes('?');
    id = id == null ? null : String(id).split('?')[0]; url = route(url);
    if (!path.length || path.length > 20) return;
    const key = id || url || path.join(' / ');
    if (!seen.has(key)) { seen.add(key); menus.push({id, route:url, path, depth:path.length-1, source, route_requires_click}); }
  }
  const visited = new WeakSet();
  function walk(nodes, parents=[], prefix='') {
    if (!Array.isArray(nodes)) return;
    for (const node of nodes.slice(0, 5000)) {
      if (!node || typeof node !== 'object' || visited.has(node) || parents.length > 19) continue;
      visited.add(node);
      const label = node.title || node.label || node.menuName || (node.meta && node.meta.title) || node.name;
      const raw = node.path || node.route || node.url;
      const url = typeof raw === 'string' && raw && !raw.startsWith('/') && !raw.startsWith('#') && !raw.includes('://')
        ? prefix.replace(/\/$/, '') + '/' + raw : raw;
      const path = label ? [...parents, String(label)] : parents;
      if (label) add(node.id ?? node.menuId ?? node.menuCode, url, path, 'loaded_component_or_router');
      walk(node.children || node.childMenus || node.subMenus, path, url || prefix);
    }
  }
  // The portal uses an Element tree, not the micro-app's Vue router. Its
  // currentNode is the site's own menu descriptor; nextNode holds children.
  for (const [tree_index, element] of [...document.querySelectorAll('.el-tree')].entries()) {
    const vm=element.__vue__;
    if (!vm || !element.getClientRects().length) continue;
    const props=vm.props || {}, data=vm.data || (vm.$props && vm.$props.data);
    const labelKey=typeof props.label==='string' ? props.label : 'label';
    const childrenKey=typeof props.children==='string' ? props.children : 'children';
    const treeSeen=new WeakSet();
    function treeWalk(nodes, parents=[]) {
      if (!Array.isArray(nodes) || parents.length>19) return;
      for (const node of nodes.slice(0,5000)) {
        if (!node || typeof node!=='object' || treeSeen.has(node)) continue;
        treeSeen.add(node);
        const current=node.currentNode || node;
        const label=node[labelKey] || current.name || current.title || node.name;
        if (!label) continue;
        const path=[...parents,String(label)];
        const identity='element-tree:'+tree_index+':'+String(node.id ?? node.guid ?? current.id ?? current.guid ?? path.join(' / '));
        const before=menus.length;
        add(identity,current.path || current.route || current.url || null,path,'loaded_element_tree');
        if (menus.length>before) {
          menus[menus.length-1].route_requires_click=true;
          menus[menus.length-1].tree_index=tree_index;
        }
        treeWalk(node[childrenKey] || node.nextNode || node.children,path);
      }
    }
    treeWalk(data);
  }
  walk(window.__MENU_TREE__); walk(window.__MENU_DATA__);
  for (const element of document.querySelectorAll('#app,.el-menu,[role=menu]')) {
    const vm = element.__vue__;
    if (!vm) continue;
    for (const key of ['menus','menuList','menuTree','routes','permission_routes']) walk(vm[key] || (vm.$data && vm.$data[key]));
    if (vm.$router && vm.$router.options) walk(vm.$router.options.routes);
  }
  for (const element of document.querySelectorAll('.el-menu-item,.el-submenu__title,[role=menuitem],a[href^="#/"]')) {
    const label = (element.innerText || element.textContent || '').trim().replace(/\s+/g,' ');
    const parents = [];
    for (let node = element.parentElement; node; node = node.parentElement) {
      if (node.classList.contains('el-submenu')) {
        const title = node.querySelector(':scope > .el-submenu__title');
        if (title && title !== element) parents.unshift((title.innerText || title.textContent || '').trim());
      }
    }
    const vm = element.__vue__, id = element.dataset.menuId || element.getAttribute('index') || (vm && vm.index);
    const href = element.dataset.route || element.getAttribute('href') || (vm && vm.route && vm.route.path);
    if (label) add(id, href, [...parents, label], 'loaded_dom');
  }
  return {menus:menus.slice(0,5000), truncated:menus.length>5000};
}"""

SIGNALS_JS = r"""() => { // PMOS_OBSERVE_SIGNALS
  const visible = e => !!(e && e.getClientRects().length);
  const text = (document.body && document.body.innerText || '').slice(0,200000);
  return {
    login_form:[...document.querySelectorAll('form input[type=password],.login-form input[type=password]')].some(visible),
    captcha:[...document.querySelectorAll('[id*=captcha],[class*=captcha],.geetest_holder,.nc-container,.yidun_control,[class*=slider-verify],iframe[src*=captcha]')].some(visible),
    frequent:/访问频繁|访问过于频繁|请求过于频繁|请求太频繁|稍后再试|too many requests/i.test(text),
    unauthorized:/请重新登[录陆]|未登[录陆]|无权限|无权访问|会话已[过注]/.test(text),
    popup_refused:!!(window[Symbol.for('pmos.observe.guard')] || {}).refused,
    route_failed:!!(window[Symbol.for('pmos.observe.guard')] || {}).route_failed
  };
}"""

ARM_JS = r"""() => { // PMOS_OBSERVE_ARM
  const key = Symbol.for('pmos.observe.guard');
  if (window[key]) throw Error('observation_guard_already_installed');
  const guard = {open:window.open, click:HTMLAnchorElement.prototype.click, refused:false};
  window[key] = guard;
  window.open = () => { guard.refused=true; return null; };
  HTMLAnchorElement.prototype.click = function() {
    if (this.target && this.target !== '_self') { guard.refused=true; return; }
    return guard.click.call(this);
  };
}"""

DISARM_JS = r"""() => { // PMOS_OBSERVE_DISARM
  const key=Symbol.for('pmos.observe.guard'), guard=window[key];
  if (guard) { window.open=guard.open; HTMLAnchorElement.prototype.click=guard.click; delete window[key]; }
}"""

OPEN_JS = r"""async menu => { // PMOS_OBSERVE_OPEN
  if (menu.source==='loaded_element_tree') {
    const element=[...document.querySelectorAll('.el-tree')][menu.tree_index];
    const tree=element && element.__vue__;
    if (!tree || typeof tree.getNode!=='function') return {opened:false,reason:'menu_tree_missing'};
    const props=tree.props || {};
    const labelKey=typeof props.label==='string' ? props.label : 'label';
    const childrenKey=typeof props.children==='string' ? props.children : 'children';
    const matches=[];
    function find(nodes, parents=[]) {
      if (!Array.isArray(nodes) || parents.length>19) return;
      for (const data of nodes.slice(0,5000)) {
        if (!data || typeof data!=='object') continue;
        const current=data.currentNode || data;
        const label=data[labelKey] || current.name || current.title || data.name;
        if (!label) continue;
        const path=[...parents,String(label)];
        const id='element-tree:'+menu.tree_index+':'+String(data.id ?? data.guid ?? current.id ?? current.guid ?? path.join(' / '));
        if (id===menu.id && JSON.stringify(path)===JSON.stringify(menu.path)) matches.push(data);
        find(data[childrenKey] || data.nextNode || data.children,path);
      }
    }
    find(tree.data || (tree.$props && tree.$props.data));
    if (matches.length!==1) return {opened:false,reason:'menu_tree_not_unique'};
    const node=tree.getNode(matches[0]), parents=[];
    for (let parent=node && node.parent;parent && parent.level>0;parent=parent.parent) parents.unshift(parent);
    for (const parent of parents) {
      if (parent.lazy && !parent.loaded) return {opened:false,reason:'menu_tree_lazy_parent'};
      parent.expand();
    }
    await new Promise(resolve=>tree.$nextTick(resolve));
    let target=null;
    const deadline=Date.now()+3000;
    do {
      const targets=[...element.querySelectorAll('.el-tree-node')].filter(e=>e.__vue__ && e.__vue__.node===node);
      if (targets.length>1) return {opened:false,reason:'menu_tree_dom_not_unique'};
      target=targets[0] && targets[0].querySelector(':scope > .el-tree-node__content');
      if (target && target.getClientRects().length) break;
      await new Promise(resolve=>setTimeout(resolve,100));
    } while(Date.now()<deadline);
    if (!target || !target.getClientRects().length) return {opened:false,reason:'menu_tree_not_visible'};
    target.click();
    return {opened:true,method:'loaded_element_tree_click'};
  }
  const wanted = menu.route;
  if (!menu.route_requires_click && wanted && (!wanted.includes('://') && (/^\//.test(wanted) || /^#\//.test(wanted)) && !wanted.startsWith('//'))) {
    for (const element of document.querySelectorAll('#app,.el-menu,[role=menu]')) {
      const vm=element.__vue__;
      if (vm && vm.$router && typeof vm.$router.push === 'function') {
        if (vm.$route && vm.$route.path === wanted.replace(/^#/,'')) return {opened:true, method:'loaded_router_current'};
        const pending=vm.$router.push(wanted.replace(/^#/,''));
        if (pending && pending.catch) pending.catch(() => {const guard=window[Symbol.for('pmos.observe.guard')];if(guard)guard.route_failed=true;});
        return {opened:true, method:'loaded_router'};
      }
    }
  }
  const nodes=[...document.querySelectorAll('.el-menu-item,[role=menuitem],a[href^="#/"]')];
  const matches=nodes.filter(e => {
    const vm=e.__vue__, id=e.dataset.menuId || e.getAttribute('index') || (vm && vm.index);
    const route=e.dataset.route || e.getAttribute('href') || (vm && vm.route && vm.route.path);
    const label=(e.innerText || e.textContent || '').trim().replace(/\s+/g,' ');
    return (menu.id && String(id).split('?')[0]===menu.id) || (wanted && typeof route==='string' && route.split('?')[0]===wanted) || (!menu.id && !wanted && label===menu.path[menu.path.length-1]);
  });
  if (matches.length !== 1) return {opened:false, reason:'menu_dom_not_unique'};
  const anchor=matches[0].closest('a');
  if (anchor && anchor.target && anchor.target !== '_self') return {opened:false, reason:'menu_requires_new_tab'};
  if (anchor && anchor.href && new URL(anchor.href, location.href).origin !== location.origin) return {opened:false, reason:'menu_requires_other_origin'};
  matches[0].click();
  return {opened:true, method:'loaded_dom_click'};
}"""

READY_JS = r"""() => { // PMOS_OBSERVE_READY
  const visible=e=>e.getClientRects().length>0;
  const tables=[...document.querySelectorAll('.el-table,table')].filter(e=>visible(e) &&
    !(e.tagName==='TABLE' && e.closest('.el-table')));
  const rows=tables.flatMap(e=>[...e.querySelectorAll('tbody tr')].filter(visible));
  const empty=[...document.querySelectorAll('.el-table__empty-block,.el-empty,[data-observe-empty]')]
    .some(e=>visible(e) && /暂无|无数据|没有|empty|no data/i.test(e.innerText || e.textContent || ''));
  const chart=[...document.querySelectorAll('canvas,[_echarts_instance_]')].some(visible);
  const resultText=rows.map(e=>e.innerText || '').join('\n')+
    [...document.querySelectorAll('.el-pagination')].filter(visible).map(e=>e.innerText || '').join('\n');
  let fingerprint=2166136261;
  for (const character of resultText) fingerprint=Math.imul(fingerprint^character.charCodeAt(0),16777619)>>>0;
  return {ready:document.readyState==='complete',
    busy:[...document.querySelectorAll('.el-loading-mask,[aria-busy=true]')].some(visible),
    text_size:(document.body && document.body.innerText || '').length,
    tables:tables.length, result_present:rows.length>0 || empty || chart,
    result_rows:rows.length, explicit_empty:empty, result_fingerprint:String(fingerprint),
    controls:[...document.querySelectorAll('input,select,button')].filter(visible).length};
}"""

SURVEY_JS = r"""() => { // PMOS_OBSERVE_SURVEY
  const visible=e => !!(e && e.getClientRects().length);
  const labels=e => e.getAttribute('aria-label') || e.getAttribute('placeholder') ||
    (e.closest('.el-form-item') && e.closest('.el-form-item').querySelector('.el-form-item__label') || {}).textContent || e.name || e.type;
  const controls=[];
  for (const element of document.querySelectorAll('input:not([type=password]):not([type=hidden]),select,.el-select')) {
    if (!visible(element) || (element.tagName==='INPUT' && element.closest('.el-select'))) continue;
    const vm=element.__vue__, options=[];
    if (element.tagName==='SELECT') for (const option of element.options) options.push({label:option.label,value:option.value});
    if (vm) for (const option of (vm.options || vm.cachedOptions || []).slice(0,1000)) {
      options.push({label:option.currentLabel || option.label || '', value:option.value, disabled:!!option.disabled});
    }
    controls.push({label:String(labels(element) || '').trim(), type:element.type || (vm && vm.$options.name) || 'select',
      value:vm && vm.value !== undefined ? vm.value : element.value,
      options, option_state:element.classList.contains('el-select') && !options.length ? '需交互加载' : '已加载'});
  }
  const text=(document.body && document.body.innerText || '').slice(0,100000);
  const dates=controls.filter(c => /date|年|月|日|日期|时间/i.test(c.type+' '+c.label)).map(c => ({label:c.label,value:c.value}));
  const periods=[];
  if (controls.some(c => c.type==='date' || /yyyy-MM-dd|日期|日数据/.test(c.label))) periods.push('日');
  if (controls.some(c => c.type==='month' || /月份|月度|年月/.test(c.label))) periods.push('月');
  if (controls.some(c => /year|年份|年度/.test(c.type+' '+c.label))) periods.push('年');
  if (!dates.length) periods.push('无日期快照（未识别日期控件）');
  const buttons=[...document.querySelectorAll('button,a,[role=button]')].filter(visible).map(e=>(e.innerText||e.textContent||'').trim());
  const export_button=buttons.some(t => /导出|下载|export|download/i.test(t));
  let kind=document.querySelector('.el-table,table') ? '表格查询' : /公告|通知/.test(text) ? '公告列表' :
    document.querySelector('canvas,[_echarts_instance_]') ? '图表' : export_button ? '文件下载' : '其他';
  const selectors=['[data-observe-data]','.el-table','.table-container','[_echarts_instance_]','canvas','.notice-list','.file-list'];
  const data_selector=selectors.find(selector => [...document.querySelectorAll(selector)].some(visible)) || null;
  const tables=[...document.querySelectorAll('.el-table,table')].filter(e=>visible(e) &&
    !(e.tagName==='TABLE' && e.closest('.el-table'))).slice(0,10).map(table=>({
      headers:[...table.querySelectorAll('thead th')].slice(0,200).map(e=>(e.innerText||'').trim()),
      rows:[...table.querySelectorAll('tbody tr')].filter(visible).slice(0,1000).map(row=>
        [...row.querySelectorAll('td')].slice(0,200).map(e=>(e.innerText||'').trim())),
      displayed_rows:table.querySelectorAll('tbody tr').length}));
  const pagination_text=[...document.querySelectorAll('.el-pagination')].filter(visible).map(e=>(e.innerText||'').trim());
  return {page_type:kind, period_clues:periods, filters:controls, displayed_dates:dates,
    pagination:!!document.querySelector('.el-pagination,[aria-label*=分页]'), export_button, data_selector,
    tables, pagination_text,
    viewport:{width:innerWidth,height:innerHeight}};
}"""
