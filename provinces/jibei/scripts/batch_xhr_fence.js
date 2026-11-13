// Owned disposable tab: reject all unarmed file traffic, even after a timeout or driver loss.
(() => {
 const key=Symbol.for('pmos.jibei.bounded.files'), path='/px-settlement-infpubmeex/fileService/download';
 if(window[key])return;
 const originalOpen=XMLHttpRequest.prototype.open, originalSend=XMLHttpRequest.prototype.send;
 const metadata=new WeakMap(),spent=new Set();let slot=null;
 const target=url=>{const u=new URL(url,location.href);return u.pathname===path?u:null;};
 const refuse=()=>{throw new DOMException('unarmed_file','AbortError')};
 const open=function(method,url,...rest){const u=target(url);if(u){
   const ids=u.searchParams.getAll('fileId');
   if(!slot||slot.closed||slot.used||Date.now()>=slot.deadline||u.origin!==location.origin||String(method).toUpperCase()!=='GET'||ids.length!==1||ids[0]!==slot.id)refuse();
   metadata.set(this,slot);
 }else metadata.delete(this);return Reflect.apply(originalOpen,this,[method,url,...rest]);};
 const send=function(...args){const s=metadata.get(this);if(s){
   if(s!==slot||s.used||s.closed||Date.now()>=s.deadline)refuse();s.used=true;s.xhr=this;
 }return Reflect.apply(originalSend,this,args);};
 XMLHttpRequest.prototype.open=open; XMLHttpRequest.prototype.send=send;
 const fetch0=window.fetch;window.fetch=function(input,...args){if(target(input?.url||input))refuse();return Reflect.apply(fetch0,this,[input,...args]);};
 Object.defineProperty(window,key,{value:(op,id)=>{
   if(XMLHttpRequest.prototype.open!==open||XMLHttpRequest.prototype.send!==send)throw Error('xhr_owner_changed');
   if(op==='arm'){if(spent.has(id)||(slot&&!slot.closed))refuse();spent.add(id);slot={id,used:false,closed:false,deadline:Date.now()+41000};return true;}
   if(op==='seal'){if(!slot||slot.id!==id)refuse();slot.closed=true;let x=slot.xhr;
     if(x && x.readyState!==4 && x.readyState!==0)x.abort();
     return {used:slot.used,closed:!x||x.readyState===4||x.readyState===0,deadlineExpired:Date.now()>=slot.deadline};}
   return !slot||slot.closed;
 }});
})();
