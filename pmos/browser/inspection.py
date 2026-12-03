"""Inspect loaded DOM/component data; query controls are operated by native UI only."""

TREE_JS = r"""() => { // PMOS_OBSERVE_TREE
  const menus = [], seen = new Set();
  const route = v => typeof v === 'string' ? v.split('?')[0] : null;
  function add(id, url, path, source, native=false, fields=[]) {
    const route_requires_click = native || typeof url === 'string' && url.includes('?');
    id = id == null ? null : String(id).split('?')[0]; url = route(url);
    if (!path.length || path.length > 20) return;
    const key = id || url || path.join(' / ');
    if (!seen.has(key)) { seen.add(key); menus.push({id, route:url, path, depth:path.length-1, source, route_requires_click, loaded_fields:fields}); }
  }
  const visited = new WeakSet();
  function walk(nodes, parents=[], prefix='') {
    if (!Array.isArray(nodes)) return;
    for (const node of nodes.slice(0, 5000)) {
      if (!node || typeof node !== 'object' || visited.has(node) || parents.length > 19) continue;
      visited.add(node);
      const label = node.title || node.label || node.menuName || (node.meta && node.meta.title) || node.name;
      const raw = node.path || node.route || node.url || node.menuPath || node.menuUrl || node.href || node.linkUrl;
      const url = typeof raw === 'string' && raw && !raw.startsWith('/') && !raw.startsWith('#') && !raw.includes('://')
        ? prefix.replace(/\/$/, '') + '/' + raw : raw;
      const path = label ? [...parents, String(label)] : parents;
      if (label) add(node.id ?? node.menuId ?? node.menuCode, url, path, 'loaded_component_or_router', false, Object.keys(node).slice(0,50));
      walk(node.children || node.childMenus || node.subMenus || node.nextNode, path, url || prefix);
    }
  }
  walk(window.__MENU_TREE__); walk(window.__MENU_DATA__);
  const components = [], componentSeen = new WeakSet();
  for (const element of document.querySelectorAll('#app,.el-menu,[role=menu]')) if (element.__vue__) components.push(element.__vue__);
  for (let i=0; i<components.length && i<1000; i++) {
    const vm = components[i];
    if (!vm || componentSeen.has(vm)) continue;
    componentSeen.add(vm);
    for (const child of vm.$children || []) if (!componentSeen.has(child)) components.push(child);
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
  // Portal shortcuts need not be Element menu items or entries in the router.
  // Inspect their existing DOM only; an actual open still uses their native click.
  const loadedLabels = new Set(menus.filter(menu => !menu.route).map(menu => String(menu.path[menu.path.length-1]).trim().replace(/\s+/g,' ')));
  const navigation = [...document.querySelectorAll('a[href],nav button,header button,[role=button],[onclick],.menu-item,.nav-item,.app-item,.system-item,.shortcut-item,span,div,li')]
    .filter(e => e.getClientRects().length && !e.closest('form,.el-form,.el-table,table'))
    .filter(e => !['SPAN','DIV','LI'].includes(e.tagName) || loadedLabels.has((e.innerText||e.textContent||'').trim().replace(/\s+/g,' ')) || e.matches('[onclick],.menu-item,.nav-item,.app-item,.system-item,.shortcut-item'));
  for (const element of navigation.slice(0,5000)) {
    const label = (element.innerText || element.textContent || '').trim().replace(/\s+/g,' ');
    if (['SPAN','DIV','LI'].includes(element.tagName) && !loadedLabels.has(label) && !element.matches('[onclick],.menu-item,.nav-item,.app-item,.system-item,.shortcut-item')) continue;
    if (!label || label.length>80 || navigation.some(other => other!==element && element.contains(other) && (other.innerText||other.textContent||'').trim().replace(/\s+/g,' ')===label)) continue;
    let href = element.getAttribute('href') || element.dataset.route || null;
    if (href) {
      try {
        const parsed = new URL(href, location.href);
        if (parsed.origin!==location.origin || !/^https?:$/.test(parsed.protocol)) continue;
        href = parsed.pathname + parsed.hash;
      } catch (_) { continue; }
    }
    add(null, href, [label], 'loaded_navigation_dom', true);
  }
  return {menus:menus.slice(0,5000), truncated:menus.length>5000};
}"""

SIGNALS_JS = r"""options => { // PMOS_OBSERVE_SIGNALS
  const visible = e => !!(e && e.getClientRects().length);
  const text = (document.body && document.body.innerText || '').slice(0,200000);
  const explicitFrequent=/访问频繁|访问过于频繁|请求过于频繁|请求太频繁|too many requests/i.test(text);
  let serviceUnavailable=false,reportPermissionDenied=false;
  if(options && options.province_id==='heilongjiang' && !explicitFrequent){
    try{
      const error=JSON.parse(document.querySelector('pre')?.textContent||text);
      serviceUnavailable=error.status===5030 && error.error==='Microservice internal exception' &&
        /^该服务暂不可用，请稍后再试[！!]/.test(error.message||'');
    }catch(_){}
    // A linked report can load as a document with HTTP 200, but show a
    // standalone permission-error envelope before any query controls exist.
    if (/^(application|text)\/json(?:$|;)/i.test(document.contentType)) {
      const pre=document.querySelector('pre');
      if (visible(pre) && getComputedStyle(pre).visibility==='visible') {
        const raw=pre.textContent||'';
        if (raw.length<=4096)try{
          const denial=JSON.parse(raw);
          reportPermissionDenied=String(denial.status)==='40302' && typeof denial.message==='string' &&
            /没有(?:该|此)接口访问权限/.test(denial.message) && (denial.data===undefined || denial.data===null);
        }catch(_){}
      }
    }
  }
  return {
    login_form:[...document.querySelectorAll('form input[type=password],.login-form input[type=password]')].some(visible),
    captcha:[...document.querySelectorAll('[id*=captcha],[class*=captcha],.geetest_holder,.nc-container,.yidun_control,[class*=slider-verify],iframe[src*=captcha]')].some(visible),
    frequent:explicitFrequent || !serviceUnavailable && /稍后再试/i.test(text),
    service_unavailable:serviceUnavailable,
    report_permission_denied:reportPermissionDenied,
    unauthorized:reportPermissionDenied || /请重新登[录陆]|未登[录陆]|无权限|无权访问|会话已[过注]/.test(text),
    popup_refused:!!(window[Symbol.for('pmos.observe.guard')] || {}).refused,
    route_failed:!!(window[Symbol.for('pmos.observe.guard')] || {}).route_failed
  };
}"""

ARM_JS = r"""options => { // PMOS_OBSERVE_ARM
  const key = Symbol.for('pmos.observe.guard');
  if (window[key]) throw Error('observation_guard_already_installed');
  const guard = {open:window.open, click:HTMLAnchorElement.prototype.click, refused:false};
  window[key] = guard;
  window.open = url => {
    if (options && options.same_page_popup && typeof url==='string') {
      const target=new URL(url,location.href);
      if (target.origin===location.origin && /^https?:$/.test(target.protocol) && !target.username && !target.password) {
        guard.same_page_target=target.href; return null;
      }
    }
    guard.refused=true; return null;
  };
  HTMLAnchorElement.prototype.click = function() {
    if (this.target && this.target !== '_self') { guard.refused=true; return; }
    return guard.click.call(this);
  };
}"""

DISARM_JS = r"""() => { // PMOS_OBSERVE_DISARM
  const key=Symbol.for('pmos.observe.guard'), guard=window[key];
  if (guard) { window.open=guard.open; HTMLAnchorElement.prototype.click=guard.click; delete window[key]; }
}"""

OPEN_JS = r"""menu => { // PMOS_OBSERVE_OPEN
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
  const selector = menu.source==='loaded_navigation_dom'
    ? 'a[href],nav button,header button,[role=button],[onclick],.menu-item,.nav-item,.app-item,.system-item,.shortcut-item,span,div,li'
    : '.el-menu-item,[role=menuitem],a[href^="#/"]';
  const nodes=[...document.querySelectorAll(selector)].filter(e => e.getClientRects().length && !e.closest('form,.el-form,.el-table,table'));
  let matches=nodes.filter(e => {
    const vm=e.__vue__, id=e.dataset.menuId || e.getAttribute('index') || (vm && vm.index);
    const route=e.dataset.route || e.getAttribute('href') || (vm && vm.route && vm.route.path);
    const label=(e.innerText || e.textContent || '').trim().replace(/\s+/g,' ');
    return (menu.id && String(id).split('?')[0]===menu.id) || (wanted && typeof route==='string' && route.split('?')[0]===wanted) || ((!menu.id && !wanted || menu.source==='loaded_navigation_dom') && label===menu.path[menu.path.length-1]);
  }).filter(element => !nodes.some(other => other!==element && element.contains(other) && (other.innerText||other.textContent||'').trim().replace(/\s+/g,' ')===(element.innerText||element.textContent||'').trim().replace(/\s+/g,' ')));
  function directoryArrows(target) {
    for (let row=target; row && row!==document.body; row=row.parentElement) {
      if (row.getBoundingClientRect().height>80) break;
      const arrows=[...row.querySelectorAll('i,svg,[aria-expanded]')].filter(e => e.getClientRects().length && (/arrow|caret|chevron/i.test(e.getAttribute('class')||'') || e.hasAttribute('aria-expanded')));
      if (arrows.length) return arrows;
    }
    return [];
  }
  if (matches.length>1 && menu.is_directory) matches=matches.filter(element => directoryArrows(element).length>0);
  if (matches.length>1 && menu.source==='loaded_navigation_dom' && !menu.is_directory) {
    const sidebar=matches.filter(element => {
      for (let row=element; row && row!==document.body; row=row.parentElement) {
        const box=row.getBoundingClientRect();
        if (box.left>=0 && box.left<innerWidth*0.1 && box.width>0 && box.width<=Math.min(420,innerWidth*0.35) && box.height>=innerHeight*0.5) return true;
      }
      return false;
    });
    const navigation=matches.filter(element => {
      for (let row=element; row && row!==document.body; row=row.parentElement) {
        if (row.matches('nav,aside,.el-menu,[role=menu],[role=menuitem]') || /sidebar|side[-_]?menu|left[-_]?menu|menu[-_]?(?:list|tree|container)/i.test(row.getAttribute('class')||'')) return true;
      }
      return false;
    });
    if (sidebar.length===1) matches=sidebar;
    else if (navigation.length===1) matches=navigation;
  }
  if (matches.length !== 1) return {opened:false, reason:'menu_dom_not_unique', matches:matches.length};
  const anchor=matches[0].closest('a');
  if (anchor && anchor.target && anchor.target !== '_self') {
    if (menu.same_page_popup && anchor.href && new URL(anchor.href,location.href).origin===location.origin)
      return {opened:true,method:'loaded_link_same_page',same_page_url:anchor.href};
    return {opened:false, reason:'menu_requires_new_tab'};
  }
  if (anchor && anchor.href && new URL(anchor.href, location.href).origin !== location.origin) return {opened:false, reason:'menu_requires_other_origin'};
  let target=matches[0];
  if (menu.is_directory) {
      const arrows=directoryArrows(target);
      if (arrows.some(e => e.getAttribute('aria-expanded')==='true' || /(?:down|bottom|\bexpanded\b)/i.test(e.getAttribute('class')||''))) return {opened:true,method:'loaded_dom_directory_expanded'};
      if (arrows.length) target=arrows[0];
  }
  const parts=[];
  for (let element=target; element && element.nodeType===1; element=element.parentElement) {
    const tag=element.tagName.toLowerCase();
    const siblings=element.parentElement ? [...element.parentElement.children].filter(other=>other.tagName===element.tagName) : [element];
    parts.unshift(tag+':nth-of-type('+(siblings.indexOf(element)+1)+')');
    if (parts.length>30) return {opened:false, reason:'menu_dom_too_deep'};
  }
  return {opened:true, method:'loaded_dom_native_target', native_selector:parts.join(' > ')};
}"""

_DISCLOSURE_CONTEXT_JS = r"""
  function loadedDisclosure() {
    const all=[...new Set([...document.querySelectorAll('*')].map(e=>e.__vue__).filter(Boolean))],seen=new Set(all);
    for(let i=0;i<all.length&&i<2000;i++)for(const child of all[i].$children||[])if(!seen.has(child)){seen.add(child);all.push(child);}
    const header=all.find(v=>v.$options?.name==='chHeader'),aside=all.find(v=>v.$options?.name==='chAside');
    if(!header||!aside||!header.menuBoxObj||typeof aside.decryData!=='function')return null;
    // Use the site's own already-loaded menu decoder, as in the existing
    // Liaoning column adapter. No endpoint, key or signature is reconstructed.
    const roots=aside.decryData(JSON.parse(JSON.stringify(Object.values(header.menuBoxObj).flat())));
    return {aside,roots};
  }
"""

DISCLOSURE_TREE_JS = "() => { // PMOS_DISCLOSURE_TREE\n" + _DISCLOSURE_CONTEXT_JS + r"""
  const context=loadedDisclosure(),menus=[];
  if(context){
    function walk(nodes,parents=['disclosure']){
      for(const node of nodes||[]){
        const path=[...parents,String(node.label||'')];
        if(node.guid&&node.label)menus.push({id:String(node.guid),route:null,path,source:'loaded_disclosure_component',
          route_requires_click:true,loaded_fields:Object.keys(node),component:node.viewname,info_code:node.infoCode});
        walk(node.children||node.childList,path);
      }
    }
    walk(context.roots);
  }
  return {menus};
}"""

OPEN_DISCLOSURE_JS = "menu => { // PMOS_OPEN_DISCLOSURE\n" + _DISCLOSURE_CONTEXT_JS + r"""
  const context=loadedDisclosure(),matches=[];
  if(!context||typeof context.aside.handleNodeClick!=='function')return {opened:false,reason:'disclosure_component_missing'};
  function walk(nodes,parents=['disclosure']){
    for(const node of nodes||[]){
      const path=[...parents,String(node.label||'')];
      if(String(node.guid)===menu.id&&JSON.stringify(path)===JSON.stringify(menu.path))matches.push(node);
      walk(node.children||node.childList,path);
    }
  }
  walk(context.roots);
  if(matches.length!==1)return {opened:false,reason:'disclosure_node_not_unique',matches:matches.length};
  const tree=context.aside.$refs&&context.aside.$refs.tree;
  const pending=context.aside.handleNodeClick(matches[0],tree&&tree.getNode(matches[0].guid));
  if(pending&&pending.catch)pending.catch(()=>{const guard=window[Symbol.for('pmos.observe.guard')];if(guard)guard.route_failed=true;});
  return {opened:true,method:'loaded_disclosure_component'};
}"""

QUERY_CONTROLS_JS = r"""() => { // PMOS_QUERY_CONTROLS
  const visible=e=>!!(e && e.getClientRects().length);
  const selector=e=>{const parts=[];for(;e&&e.nodeType===1;e=e.parentElement){const siblings=e.parentElement?[...e.parentElement.children].filter(s=>s.tagName===e.tagName):[e];parts.unshift(e.tagName.toLowerCase()+':nth-of-type('+(siblings.indexOf(e)+1)+')');}return parts.join(' > ')};
  const label=e=>String(e.closest('.el-form-item')?.querySelector('.el-form-item__label')?.textContent||e.getAttribute('aria-label')||e.getAttribute('placeholder')||e.name||'').trim();
  const controls=[];
  for(const e of document.querySelectorAll('input:not([type=password]):not([type=hidden]),select,.el-select')){
    if(!visible(e)||e.closest('.el-pagination,.el-table,table')||e.tagName==='INPUT'&&e.closest('.el-select'))continue;
    const editor=e.closest('.el-date-editor'),vm=(editor||e).__vue__;
    const type=vm?.type||(editor?.className.match(/el-date-editor--(\w+)/)||[])[1]||e.type||vm?.$options?.name||'select';
    const options=e.tagName==='SELECT'?[...e.options].map(o=>({label:o.label,value:o.value,disabled:o.disabled})):(vm?.options||vm?.cachedOptions||[]).map(o=>({label:o.currentLabel||o.label||'',value:o.value,disabled:!!o.disabled}));
    controls.push({selector:selector(e),label:label(e),type,tag:e.tagName,value:vm?.value!==undefined?vm.value:e.value,display_value:e.matches('.el-select')?e.querySelector('input')?.value:e.value,readonly:!!e.readOnly,disabled:!!e.disabled,options});
  }
  const buttons=[...document.querySelectorAll('button,a,[role=button]')].filter(visible).filter(e=>/^(查询|查\s+询|搜索|检索)$/.test((e.innerText||e.textContent||'').trim())).map(e=>({selector:selector(e),text:(e.innerText||e.textContent||'').trim(),disabled:!!e.disabled}));
  const dropdowns=[...document.querySelectorAll('.el-select-dropdown,.el-cascader__dropdown')].filter(visible).map(e=>({options:[...e.querySelectorAll('.el-select-dropdown__item,[role=option]')].filter(visible).map(o=>({label:o.innerText.trim(),disabled:o.classList.contains('is-disabled'),selector:selector(o)}))}));
  return {controls,buttons,dropdowns};
}"""

QUERY_DATA_JS = r"""() => { // PMOS_QUERY_DATA
  const visible=e=>!!(e && e.getClientRects().length);
  const inView=e=>{const b=e.getBoundingClientRect();return visible(e)&&b.bottom>0&&b.top<innerHeight&&b.right>0&&b.left<innerWidth};
  const fullyInView=e=>{
    if(!visible(e))return false;
    const b=e.getBoundingClientRect(),clip={left:0,top:0,right:innerWidth,bottom:innerHeight};
    for(let parent=e.parentElement;parent;parent=parent.parentElement){
      const style=getComputedStyle(parent),r=parent.getBoundingClientRect();
      if(/^(auto|scroll|hidden|clip)$/.test(style.overflowX)){clip.left=Math.max(clip.left,r.left+parent.clientLeft);clip.right=Math.min(clip.right,r.left+parent.clientLeft+parent.clientWidth);}
      if(/^(auto|scroll|hidden|clip)$/.test(style.overflowY)){clip.top=Math.max(clip.top,r.top+parent.clientTop);clip.bottom=Math.min(clip.bottom,r.top+parent.clientTop+parent.clientHeight);}
    }
    return b.left>=clip.left-1&&b.right<=clip.right+1&&b.top>=clip.top-1&&b.bottom<=clip.bottom+1;
  };
  const tables=[];
  for(const e of document.querySelectorAll('.el-table,.vxe-table,[role=table],[role=grid],table')){
    if(!visible(e)||e.tagName==='TABLE'&&e.closest('.el-table,.vxe-table'))continue;
    const vm=e.__vue__,rows=[...e.querySelectorAll('.el-table__body tbody tr,tbody tr,[role=row]')].filter(visible).filter(r=>r.querySelectorAll('td,[role=cell]').length && !/^(暂无数据|无数据|No data)$/.test(r.innerText.trim()));
    const data=vm&&(Array.isArray(vm.data)?vm.data:Array.isArray(vm.tableData)?vm.tableData:null);
    const headers=[...e.querySelectorAll('thead th,[role=columnheader]')],cells=rows.flatMap(r=>[...r.querySelectorAll('td,[role=cell]')]);
    const viewport={rendered_rows:rows.length,fully_visible_rows:rows.filter(r=>[...r.querySelectorAll('td,[role=cell]')].every(fullyInView)).length,rendered_header_cells:headers.length,fully_visible_header_cells:headers.filter(fullyInView).length,rendered_data_cells:cells.length,fully_visible_data_cells:cells.filter(fullyInView).length};
    viewport.all_rendered_rows_and_columns_visible=rows.length>0&&viewport.fully_visible_rows===rows.length&&viewport.fully_visible_header_cells===headers.length&&viewport.fully_visible_data_cells===cells.length;
    viewport.native_data_fully_rendered=Array.isArray(data)?data.length===rows.length:null;
    tables.push({headers:headers.map(c=>c.innerText.trim()),rows:rows.map(r=>[...r.querySelectorAll('td,[role=cell]')].map(c=>c.innerText.trim())),viewport_rows:rows.filter(inView).length,native_data:data,empty_text:[...e.querySelectorAll('.el-table__empty-block')].filter(visible).map(n=>n.innerText.trim()),viewport});
  }
  const charts=[];
  for(const e of document.querySelectorAll('[_echarts_instance_]'))if(visible(e)&&window.echarts){const chart=window.echarts.getInstanceByDom(e);if(chart){const option=chart.getOption();if((option.series||[]).some(s=>Array.isArray(s.data)&&s.data.length))charts.push(option);}}
  return {tables,charts,loading:[...document.querySelectorAll('.el-loading-mask')].some(visible)};
}"""

DOWNLOAD_ARM_JS = r"""options => { // PMOS_QUERY_DOWNLOAD_ARM
  const key=Symbol.for('pmos.observe.download');
  if(window[key])throw Error('observation_download_already_armed');
  const state={create:URL.createObjectURL,click:HTMLAnchorElement.prototype.click,open:window.open,xhrOpen:XMLHttpRequest.prototype.open,fetch:window.fetch,blobs:new Map(),result:null};
  window[key]=state;
  state.retain=(blob,native_response)=>{
    if(blob.size>64*1024*1024){state.result={error:'attachment_too_large'};return;}
    state.result={pending:true};blob.arrayBuffer().then(buffer=>{
      const bytes=new Uint8Array(buffer);let raw='';for(let i=0;i<bytes.length;i+=16384)raw+=String.fromCharCode(...bytes.subarray(i,i+16384));
      state.result={base64:btoa(raw),bytes:bytes.length,content_type:blob.type,native_response};
    },()=>{state.result={error:'attachment_blob_read_failed'}});
  };
  const wanted=url=>{try{const u=new URL(url,location.href);return options?.path&&u.origin===location.origin&&u.pathname===options.path;}catch{return false;}};
  if(options?.path){
    XMLHttpRequest.prototype.open=function(method,url){
      if(wanted(url)){
      state.result={pending:true};
      this.addEventListener('loadend',()=>{
        const info={source:'native_xhr',method:String(method).toUpperCase(),path:options.path,http_status:this.status,response_type:this.responseType};
        if(this.response instanceof Blob)state.retain(this.response,info);
        else if(this.response instanceof ArrayBuffer)state.retain(new Blob([this.response],{type:this.getResponseHeader('content-type')||''}),info);
        else {
          let value=this.response;try{if(typeof value==='string')value=JSON.parse(value);}catch{value=null;}
          state.result={error:'attachment_json_response',native_response:info,business_status:value?.status??value?.code??null,response_fields:value&&typeof value==='object'?Object.keys(value):[]};
        }
      },{once:true});
      }
      return state.xhrOpen.apply(this,arguments);
    };
    window.fetch=function(resource){
      const match=wanted(typeof resource==='string'||resource instanceof URL?resource:resource?.url);
      if(match)state.result={pending:true};
      const promise=state.fetch.apply(this,arguments);
      if(match)promise.then(response=>response.clone().blob().then(blob=>state.retain(blob,{source:'native_fetch',path:options.path,http_status:response.status}),()=>{}),()=>{});
      return promise;
    };
  }
  URL.createObjectURL=function(object){const url=state.create.apply(this,arguments);if(object instanceof Blob){state.blobs.set(url,object);while(state.blobs.size>4)state.blobs.delete(state.blobs.keys().next().value)}return url};
  HTMLAnchorElement.prototype.click=function(){
    if(this.hasAttribute('download')||/^blob:|^data:/.test(this.href||'')){
      const blob=state.blobs.get(this.href);
      if(blob)state.retain(blob);
      return;
    }
    return state.click.apply(this,arguments);
  };
  window.open=function(url){if(typeof url==='string'&&state.blobs.has(url)){state.retain(state.blobs.get(url));return null;}return state.open.apply(this,arguments)};
}"""

DOWNLOAD_RESULT_JS = "() => window[Symbol.for('pmos.observe.download')]?.result || null"

DOWNLOAD_DISARM_JS = r"""() => { // PMOS_QUERY_DOWNLOAD_DISARM
  const key=Symbol.for('pmos.observe.download'),state=window[key];if(!state)return;
  URL.createObjectURL=state.create;HTMLAnchorElement.prototype.click=state.click;window.open=state.open;XMLHttpRequest.prototype.open=state.xhrOpen;window.fetch=state.fetch;
  for(const url of state.blobs.keys())URL.revokeObjectURL(url);
  state.blobs.clear();state.result=null;delete window[key];
}"""

SURVEY_JS = r"""options => { // PMOS_OBSERVE_SURVEY
  const visible=e => !!(e && e.getClientRects().length);
  let scroll_reset_count=0;
  if (options && options.reset_scroll) {
    for (const element of [document.scrollingElement,...document.querySelectorAll('*')]) {
      if (!element || !visible(element) || !(element.scrollTop || element.scrollLeft)) continue;
      if (element===document.scrollingElement || element.querySelector('.el-table,table,[role=table],[role=grid],input:not([type=hidden]),select')) {
        element.scrollTo({top:0,left:0,behavior:'instant'});
        scroll_reset_count++;
      }
    }
  }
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
    const editor=element.closest('.el-date-editor');
    const editorVm=editor && editor.__vue__;
    const controlType=editorVm && editorVm.type || (editor && /el-date-editor--(\w+)/.exec(editor.className) || [])[1] || element.type || (vm && vm.$options.name) || 'select';
    const purpose=element.closest('.el-pagination') ? 'pagination' : element.closest('.el-table,table') ? (element.type==='checkbox' ? 'row_selection' : 'table_editor') : 'query_or_form';
    controls.push({label:String(labels(element) || '').trim(), type:controlType, purpose,
      value:vm && vm.value !== undefined ? vm.value : element.value,
      options, option_count:options.length,
      options_truncated:!!(vm && (vm.options || vm.cachedOptions || []).length>1000),
      option_state:element.classList.contains('el-select') && !options.length ? '需交互加载' : '已加载'});
  }
  const text=(document.body && document.body.innerText || '').slice(0,100000);
  const dates=controls.filter(c => /date|年|月|日|日期|时间/i.test(c.type+' '+c.label)).map(c => ({label:c.label,value:c.value}));
  const periods=[];
  if (controls.some(c => /^(date|daterange|datetime|datetimerange)$/.test(c.type) || /yyyy-MM-dd|日期|日数据/.test(c.label))) periods.push('日');
  if (controls.some(c => /^(month|monthrange)$/.test(c.type) || /月份|月度|年月/.test(c.label))) periods.push('月');
  if (controls.some(c => /year|年份|年度/.test(c.type+' '+c.label))) periods.push('年');
  if (!dates.length) periods.push('未识别日期控件（周期待确认）');
  const buttons=[...document.querySelectorAll('button,a,[role=button]')].filter(visible).map(e=>(e.innerText||e.textContent||'').trim());
  const export_button=buttons.some(t => /导出|下载|export|download/i.test(t));
  let kind=document.querySelector('.el-table,table') ? '表格查询' : /公告|通知/.test(text) ? '公告列表' :
    document.querySelector('canvas,[_echarts_instance_]') ? '图表' : export_button ? '文件下载' : '其他';
  const selectors=['[data-observe-data]','.el-table','.vxe-table','[role=table]','[role=grid]','.table-container','[_echarts_instance_]','canvas','.notice-list','.file-list'];
  const data_selector=selectors.find(selector => [...document.querySelectorAll(selector)].some(visible)) || null;
  const tables=[];
  for (const element of document.querySelectorAll('.el-table,.vxe-table,[role=table],[role=grid],table')) {
    if (!visible(element) || element.tagName==='TABLE' && element.closest('.el-table,.vxe-table')) continue;
    const vm=element.__vue__, data=vm && (Array.isArray(vm.data) ? vm.data : Array.isArray(vm.tableData) ? vm.tableData : null);
    const rows=element.querySelectorAll('.el-table__body tbody tr,tbody tr,[role=row]');
    const headers=[...element.querySelectorAll('thead th,[role=columnheader]')].map(e=>(e.innerText||e.textContent||'').trim());
    let bytes=null;
    if (data) { try {bytes=new TextEncoder().encode(JSON.stringify(data)).length;} catch (_) {} }
    tables.push({visible_rows:[...rows].filter(visible).length,loaded_rows:data && data.length,
      loaded_json_bytes:bytes,column_count:headers.length,headers});
  }
  const pagination_details=[];
  for (const element of document.querySelectorAll('.el-pagination,[aria-label*=分页]')) {
    if (!visible(element)) continue;
    const vm=element.__vue__, detail={};
    for (const key of ['total','pageSize','currentPage','pageCount']) {
      const value=vm && vm[key];
      if (typeof value==='number' && Number.isFinite(value)) detail[key]=value;
    }
    const match=/共\s*([\d,]+)\s*条/.exec(element.innerText||'');
    if (detail.total===undefined && match) detail.total=Number(match[1].replace(/,/g,''));
    pagination_details.push(detail);
  }
  const app=document.querySelector('#app'), vm=app && app.__vue__;
  const route=vm && vm.$route;
  const render_state={ready_state:document.readyState,iframe_count:document.querySelectorAll('iframe').length,
    route_matched_count:route && Array.isArray(route.matched) ? route.matched.length : null,
    loading_mask:[...document.querySelectorAll('.el-loading-mask')].some(visible),
    body_text_length:(document.body && document.body.innerText || '').length};
  return {page_type:kind, period_clues:periods, filters:controls, displayed_dates:dates,render_state,scroll_reset_count,
    pagination:pagination_details.length>0, pagination_details,tables,export_button,data_selector,
    viewport:{width:innerWidth,height:innerHeight}};
}"""
