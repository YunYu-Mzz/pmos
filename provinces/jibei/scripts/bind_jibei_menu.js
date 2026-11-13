// Prepare the original chAside menu action without calling it during preflight.
// The common component transport invokes it once, inside its request gate.
args => {
  if (location.origin !== 'https://pmos.jibei.sgcc.com.cn') throw Error('jibei_origin_changed');
  const seen = new Set(), asides = [];
  function walk(v) {
    if (!v || seen.has(v)) return;
    seen.add(v);
    if (v.$options?.name === 'chAside') asides.push(v);
    for (const child of v.$children || []) walk(child);
  }
  walk(document.querySelector('#app')?.__vue__);
  if (asides.length !== 1) throw Error('unique_jibei_menu_required');
  const aside = asides[0];
  function selected() {
    const matches = [];
    function visit(nodes) {
      for (const n of nodes || []) {
        if (n.guid === args.menu) matches.push(n);
        visit(n.children);
      }
    }
    visit(aside.leftTreedataTem);
    if (matches.length !== 1 || aside.marketAside !== 'PHBJB') throw Error('jibei_menu_changed');
    const [item] = aside.decryData([JSON.parse(JSON.stringify(matches[0]))]);
    if (!item || item.guid !== args.menu || item.label !== args.title || item.viewname !== args.component ||
        item.infoCode !== args.info_code || item.isMenu !== '1' || item.openWay === '2')
      throw Error('jibei_menu_scope_changed');
    return item;
  }
  selected();
  aside.__pmosJibeiFirstPage = function(menu) {
    if (menu !== args.menu) throw Error('jibei_menu_changed');
    return aside.handleNodeClick(selected());
  };
  aside.__pmosJibeiBound = args.menu;
}
