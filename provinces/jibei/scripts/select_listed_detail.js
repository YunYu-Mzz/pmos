// Select an already loaded, exactly matched row under preflight's zero business budget.
async a => {
  if (location.origin !== 'https://pmos.jibei.sgcc.com.cn') throw Error('origin_changed');
  const seen = new Set(), views = new Set();
  for (const el of document.querySelectorAll('*')) {
    let v=el.__vue__;
    while (v && !seen.has(v)) {
      seen.add(v);
      if (v.$options?.name === a.component && v.viewId === a.menuGuid && v.infoCode === a.infoCode &&
          v.marketInfoTwo === 'PHBJB' && Array.isArray(v.resultValue)) views.add(v);
      v=v.$parent;
    }
  }
  if (views.size !== 1) throw Error('unique_parent_required');
  const [v]=views, rows=v.resultValue.filter(r=>r.guid===a.publicationGuid);
  if(rows.length!==1) throw Error('unique_row_required');
  const [r]=rows;
  if(r.marketId!=='PHBJB' || r.title!==a.title || r.informationId!==a.informationId ||
    v.ipcMap?.get(r.informationId)?.detailComponent!=='unstructedMessage') throw Error('native_mapping_changed');
  const files=Array.isArray(r.attachment)?r.attachment:JSON.parse(r.attachment);
  if(files.filter(f=>f.id===a.fileId && f.name===a.filename).length!==1) throw Error('file_changed');
  if(v.dialogTableVisible && v.messagePropData?.applyId!==a.publicationGuid) {
    v.dialogTableVisible=false; await v.$nextTick();
  }
  await v.titleClick(r);
  await v.$nextTick();
  if(v.messagePropData?.applyId!==a.publicationGuid || !v.dialogTableVisible) throw Error('detail_not_bound');
  return true;
}
