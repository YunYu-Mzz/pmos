// Synthetic ElTree store. Eager nodes exist before their DOM is rendered.
// Lazy nodes are inserted during the parent node's asynchronous expand.
function fixtureDisclosureTree(roots, {lazy = true, opened = 1, failure = ''} = {}) {
  const root = {level: 0};
  const nodes = new Map();
  const expansions = [];
  function insert(data, parent) {
    if (failure === 'missing' && !data.children?.length) return;
    const level = parent.level + 1;
    const node = {data, parent, level, expanded: level <= opened};
    if (failure === 'level' && !data.children?.length) node.level++;
    if (failure === 'parent' && !data.children?.length) node.parent = root;
    const children = () => (data.children || []).forEach(row => insert(row, node));
    node.expand = () => {
      expansions.push(level);
      if (failure === 'expand') return;
      setTimeout(() => {
        node.expanded = true;
        if (lazy) children();
      }, 25);
    };
    nodes.set(data.guid, node);
    if (!lazy || node.expanded) children();
  }
  roots.forEach(data => insert(data, root));
  return {lazy, expansions, getNode: id => nodes.get(id) || null};
}
