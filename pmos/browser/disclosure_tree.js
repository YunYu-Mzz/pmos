async ({chain, origin, documentPath, route, action, waitMs, evidenceMarker, expandedThrough}) => { // PMOS_REVIEWED_DISCLOSURE_OPEN
  const facts = {disclosure_tree_node_found: false, disclosure_ancestors_expanded: 0};
  const fail = reason => ({opened: false, reason, ...facts});
  const onEntry = () => location.origin === origin && location.pathname === documentPath &&
    location.hash.slice(1).split('?')[0] === route;
  if (!onEntry()) return fail('disclosure_tree_path_mismatch');

  const views = new Set();
  function visit(vm) {
    if (!vm || views.has(vm) || views.size >= 4000) return;
    views.add(vm);
    for (const child of vm.$children || []) visit(child);
  }
  for (const el of document.querySelectorAll('*')) visit(el.__vue__?.$root || el.__vue__);
  const asides = [...views].filter(vm => vm.$options?.name === 'chAside' &&
    vm.$el instanceof Element && vm.$el.isConnected && vm.$el.getClientRects().length &&
    getComputedStyle(vm.$el).visibility !== 'hidden' && typeof vm.handleNodeClick === 'function');
  if (asides.length !== 1) return fail('disclosure_component_missing');
  const [aside] = asides;
  const tree = aside.$refs?.tree;
  if (typeof tree?.getNode !== 'function') return fail('disclosure_tree_node_missing');
  if (typeof tree.lazy === 'boolean') facts.disclosure_tree_lazy = tree.lazy;

  const leaf = chain[chain.length - 1];
  const deadline = performance.now() + waitMs;
  const pause = () => new Promise(resolve => setTimeout(resolve, 40));
  const sameTree = () => onEntry() && aside.$refs?.tree === tree &&
    aside.$el instanceof Element && aside.$el.isConnected;
  const get = entry => tree.getNode(entry.id);
  const measureLeaf = node => {
    facts.disclosure_tree_node_found = !!node;
    delete facts.disclosure_tree_node_level;
    if (Number.isSafeInteger(node?.level)) facts.disclosure_tree_node_level = node.level;
  };
  const initial = get(leaf);
  measureLeaf(initial);
  facts.disclosure_tree_node_found_before_expansion = !!initial;
  if (Number.isSafeInteger(initial?.level)) facts.disclosure_tree_node_level_before_expansion = initial.level;

  const check = (node, entry, parent, level) => {
    if (!node) return 'disclosure_tree_node_missing';
    if (node.level !== level) return 'disclosure_tree_level_mismatch';
    if ((parent ? node.parent !== parent : node.parent?.level !== 0 || node.parent.parent) ||
        String(node.data?.guid ?? '') !== entry.id || String(node.data?.label ?? '') !== entry.label)
      return 'disclosure_tree_path_mismatch';
    return null;
  };

  let parent = null;
  for (let i = 0; i < chain.length; i++) {
    const entry = chain[i], isLeaf = i === chain.length - 1;
    let node = get(entry);
    if (action === 'expand') {
      while (!node && sameTree() && performance.now() < deadline) {
        await pause();
        node = get(entry);
      }
    }
    if (!sameTree()) return fail('disclosure_tree_path_mismatch');
    if (isLeaf) measureLeaf(node);
    if (parent && parent.expanded !== true) return fail('disclosure_ancestor_not_expanded');
    const problem = check(node, entry, parent, i + 1);
    if (problem) return fail(problem);
    if (!isLeaf && node.expanded !== true && action === 'prepare_entry') {
      // One native expansion per probe. The caller checks control between
      // probes; no page-side timer can expand another node after cancellation.
      const waiting = fail('disclosure_ancestor_not_expanded');
      if (i < expandedThrough || typeof node.expand !== 'function') return waiting;
      waiting.expandedThrough = i + 1;
      try {
        const pending = node.expand();
        if (pending?.catch) pending.catch(() => {});
      } catch (_) { /* Do not trigger this expansion a second time. */ }
      return waiting;
    }
    if (!isLeaf && node.expanded !== true && action === 'expand') {
      if (typeof node.expand !== 'function') return fail('disclosure_ancestor_not_expanded');
      let expansionFailed = false;
      try {
        const pending = node.expand();
        if (pending?.catch) pending.catch(() => { expansionFailed = true; });
      } catch (_) {
        return fail('disclosure_ancestor_not_expanded');
      }
      while (!expansionFailed && sameTree() && node.expanded !== true && performance.now() < deadline) await pause();
      if (expansionFailed) return fail('disclosure_ancestor_not_expanded');
      if (!sameTree() || get(entry) !== node) return fail('disclosure_tree_path_mismatch');
    }
    if (!isLeaf) {
      if (node.expanded !== true) return fail('disclosure_ancestor_not_expanded');
      facts.disclosure_ancestors_expanded++;
    }
    parent = node;
  }

  if (action === 'expand' || action === 'prepare_entry') return {prepared: true, ...facts};
  // This pass has no awaits. All live parents, levels and GUIDs were checked
  // again after expansion, immediately before using the same objects as a click.
  // A directory evidence caller can use Chromium's initiator stack to bind the
  // configuration request to this exact native leaf action.
  const pending = typeof evidenceMarker === 'string' && /^pmosDirectoryLeaf_[0-9a-f]{32}$/.test(evidenceMarker)
    ? ({[evidenceMarker]() { return aside.handleNodeClick(parent.data, parent); }})[evidenceMarker]()
    : aside.handleNodeClick(parent.data, parent);
  if (pending?.catch) pending.catch(() => {
    const guard = window[Symbol.for('pmos.observe.guard')];
    if (guard) guard.route_failed = true;
  });
  return {opened: true, ...facts};
}
