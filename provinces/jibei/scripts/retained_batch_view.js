async a=>{
 const root=document.querySelector('#app')?.__vue__,all=()=>{const list=[],seen=new Set();function walk(v){if(!v||seen.has(v))return;seen.add(v);list.push(v);(v.$children||[]).forEach(walk)}walk(root);return list;};
 const [aside,...other]=all().filter(v=>v.$options?.name==='chAside');
 if(!aside||other.length||aside.marketAside!=='PHBJB')throw Error('wrong_market');
 const nodes=[];function visit(items){for(const n of items||[]){if(n.guid===a.menu)nodes.push(n);visit(n.children);}}visit(aside.leftTreedataTem);
 if(nodes.length!==1)throw Error('unique_menu_required');
 const [entry]=aside.decryData([JSON.parse(JSON.stringify(nodes[0]))]);
 if(entry.guid!==a.menu||entry.label!==a.title||entry.viewname!==a.component||entry.infoCode!==a.code||entry.openWay==='2')throw Error('menu_changed');
 const owners=()=>all().filter(v=>v.$options?.name===a.component&&v.viewId===a.menu);
 if(owners().length!==1){await aside.handleNodeClick(entry);await aside.$nextTick();}
 for(let i=0;i<55&&owners().length!==1;i++)await new Promise(r=>setTimeout(r,100));
 const views=owners();if(views.length!==1||views[0].marketInfoTwo!=='PHBJB')throw Error('native_view_not_loaded');
 const v=views[0];
 if(v.infoCode!==a.code)throw Error('native_info_code_changed');
 if(v.dialogTableVisible){v.dialogTableVisible=false;await v.$nextTick();}
 const existing=v.ipcMap.get(a.row.informationId);
 if(existing?.detailComponent && existing.detailComponent!==a.mapping)throw Error('detail_mapping_conflict');
 v.ipcMap.set(a.row.informationId,{detailComponent:a.mapping});
 // Only the verified native fields are shown. Never render retained HTML.
 v.resultValue=[{...a.row,content:'',attachment:JSON.parse(a.row.attachment)}];await v.$nextTick();
 return true;
}
