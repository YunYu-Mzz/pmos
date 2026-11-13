// Only an already opened, unambiguous native detail qualifies. Never open a dialog in preflight.
args => {
  if (location.origin !== 'https://pmos.jibei.sgcc.com.cn') throw Error('jibei_origin_changed');
  function selected() {
    const matches = new Map();
    for (const button of document.querySelectorAll('.el-dialog button')) {
      let detail = button.__vue__;
      while (detail && detail.$options?.name !== 'unstructedMessage') detail = detail.$parent;
      if (!detail || typeof detail.fileDownload !== 'function') continue;
      let parent = detail.$parent;
      while (parent && !['attchViewQueryJY','operationOrganizationQuery'].includes(parent.$options?.name))
        parent = parent.$parent;
      if (parent?.viewId !== args.menuGuid || parent?.messagePropData?.applyId !== args.publicationGuid ||
          parent?.marketInfoTwo !== 'PHBJB' || !Array.isArray(detail.attachment)) continue;
      const files = detail.attachment.filter(f => f.id === args.fileId && f.name === args.filename);
      if (files.length === 1) matches.set(detail, files[0]);
    }
    if (matches.size !== 1) throw Error('unique_listed_attachment_required');
    return [...matches.entries()][0];
  }
  const [detail] = selected();
  detail.__pmosJibeiFile = args.key;
  detail.__pmosJibeiDownload = function(key) {
    const [current, file] = selected();
    if (current !== detail || key !== args.key) throw Error('jibei_attachment_changed');
    return current.fileDownload(file);
  };
}
