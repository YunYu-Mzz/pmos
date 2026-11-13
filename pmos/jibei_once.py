"""Exclusive single listed RAR pilot. No scheduler, fresh listing, login or retry."""
import asyncio
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import resource
import sqlite3
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit, parse_qs
from urllib.request import urlopen

from .adapters import jibei as jb
from .archive import Archive
from .browser.transport import PageTransport, Templates, RequestGate
from .migration.jibei import catalog, ORIGIN
from .migration.jibei_review import original
from .province import PROVINCES

PORT = 'http://127.0.0.1:9223'
def now(): return datetime.now(timezone.utc).isoformat()
def sha(b): return hashlib.sha256(b).hexdigest()
def check(v, reason):
    if not v: raise ValueError(reason)
def jsonfile(p): return json.loads(p.read_bytes())
def record(path, data):
    # Append-only milestones, written before dispatch, even if the client crashes.
    with path.open('x', encoding='utf-8') as f:
        json.dump(data,f,ensure_ascii=False,indent=2); f.write('\n'); f.flush(); os.fsync(f.fileno())
    fd=os.open(path.parent,os.O_RDONLY)
    try: os.fsync(fd)
    finally: os.close(fd)
def targets():
    with urlopen(PORT+'/json/list',timeout=5) as f: return json.load(f)
def worker_counts():
    counts={'old':0,'pmos_other':0,'old_keeper':0}
    for p in Path('/proc').glob('[0-9]*/cmdline'):
        try:
            if int(p.parent.name)==os.getpid(): continue
            args=p.read_bytes().split(b'\0')
            if not args: continue
            exe=Path(os.fsdecode(args[0])).name
            if not re.match(r'^(python([0-9.]+)?|node)$',exe): continue
            for a in args[1:]:
                name=Path(os.fsdecode(a)).name
                if name in {'continue_worker.py','automatic_login.py','anomaly_retry_worker.py'}: counts['old']+=1
                if name in {'session_keepalive.py','session_keeper.py'}: counts['old_keeper']+=1
                if a==b'pmos.jibei_once' or name=='jibei_once.py': counts['pmos_other']+=1
        except (OSError,ValueError): pass
    return counts
def plan(c, root, cfg):
    get=lambda k: dict(c.execute('select * from work where identity=?',(k,)).fetchone())
    w=get(cfg['identity']); p=get(w['parent_identity']); src=catalog()[w['source_id']]
    scope=jb.work_scope(w,src); fid=scope['fileId']; key=w['identity']
    check(src['id']==cfg['source'] and fid==cfg['fileId'] and scope['filename'].lower().endswith('.rar'),'wrong_pilot_scope')
    check(not list(c.execute("select 1 from work where status in ('sent','leased') union all select 1 from window_reads where status in ('sent','leased')")),'prior_inflight')
    check(not list(c.execute('select 1 from source_holds where source_id=?',(src['id'],))),'source_held')
    peers=list(c.execute("select identity,status from work where json_extract(scope_json,'$.fileId')=?",(fid,)))
    check([tuple(r) for r in peers]==[(key,'pending')],'file_consumed_or_ambiguous')
    check(not list(c.execute('select 1 from events where identity=?',(key,))) and not list(c.execute('select 1 from anomaly_retries where file_id=? or old_identity=? or retry_identity=?',(fid,key,key))),'existing_attempt_or_exception')
    check(not (root/'state/queue_attempts'/key).exists(),'old_attempt_directory')
    parsed=jb.replay_page(p,src,original(root,p),binding=original(root,p,binding=True))
    files=jb.listed_files(p,src,parsed); req=jb.attachment_request(w,src,p,files,set())
    row=next(r for r in parsed.rows if r['guid']==scope['publicationGuid'])
    req['prepare'].insert(0,{'script':'select_listed_detail','args':{**scope,'component':src['component'],'infoCode':src['info_code'],'title':row['title'],'informationId':row['informationId']}})
    return scope,src,req
def check_prior(root, cfg):
    key,fid=cfg['identity'].encode(),cfg['fileId'].encode()
    for folder in ('state','verification'):
        for path,dirs,files in os.walk(root/folder):
            for name in {'issued.json','file-lease-consumed.json'}.intersection(files):
                b=(Path(path)/name).read_bytes()
                check(key not in b and fid not in b and cfg['identity'] not in path,'prior_wire_receipt')
def check_owner(root,cfg):
    st=root/'state'
    for p in (st/'session_keepalive/block.json',st/'collection-auth-hold.json',st/'adaptation-stop',root/'adaptation-stop',st/'resume/adaptation-stop'):
        check(not p.exists(),'legacy_guard_present')
    current=jsonfile(st/'continuation/current.json')['runId']
    check(jsonfile(st/'continuation'/current/'status.json')['phase']=='finished_no_proven_unconsumed_work','legacy_turn_unfinished')
    for n in ('activation','status'):
        v=jsonfile(st/('session_keepalive/'+n+'.json')); check(v['sessionId']==cfg['session'],'other_login_context')
        if n=='status': check(v['outcome']=='success','last_auth_not_verified')
    units=subprocess.check_output(['systemctl','--user','list-units','--plain','--no-legend','--state=active,activating','jibei*'],text=True)
    allowed={'jibei-chrome.service','jibei-display.service','jibei-openbox.service','jibei-vnc.service','jibei-collection-report-send.timer','jibei-collection-report-send.service'}
    check(all(s.split()[0] in allowed for s in units.splitlines() if s.strip()),'other_active_unit')
    check(not any(worker_counts().values()),'other_worker')
def validate_rar(blob, folder):
    check(0<len(blob)<=64*1024**2 and blob.startswith((b'Rar!\x1a\x07\x00',b'Rar!\x1a\x07\x01\x00')),'not_rar')
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        p=Path(tmp)/'content.rar'; p.write_bytes(blob)
        def limits():
            resource.setrlimit(resource.RLIMIT_AS,(400*1024**2,400*1024**2));resource.setrlimit(resource.RLIMIT_CPU,(12,12))
            resource.setrlimit(resource.RLIMIT_FSIZE,(4*1024**2,4*1024**2))
        def run(cmd):
            with tempfile.TemporaryFile(dir=tmp) as out:
                x=subprocess.run(['/usr/bin/unrar',cmd,'-cfg-','-p-',str(p)],stdout=out,stderr=subprocess.DEVNULL,stdin=subprocess.DEVNULL,timeout=16,cwd=tmp,env={'LC_ALL':'C'},preexec_fn=limits)
                check(x.returncode==0,'rar_validation_failed');out.seek(0);return out.read(4*1024**2)
        listing=run('lt')
        count=len(re.findall(rb'^\s*Type:\s*File\s*$',listing,re.M))
        sizes=[int(v) for v in re.findall(rb'^\s*Size:\s*(\d+)\s*$',listing,re.M)]
        check(0<count<=2048 and 0<sum(sizes)<=128*1024**2,'rar_members_not_verifiable')
        run('t')
        return {'format':'RAR5' if blob[6]==1 else 'RAR4','members':count,'uncompressedBytes':sum(sizes),'crcTest':'passed'}
def reserve(c,claims,key,fid,instance):
    # Immutable cross-directory claim plus tombstone in the old collector's own dedup ledger.
    record(claims/sha(fid.encode()),{'fileId':fid,'identity':key,'instance':str(instance),'at':now()})
    cur=c.execute("update work set status='held',error='transferred_to_pmos_once_no_replay' where identity=? and status='pending' and error is null",(key,))
    check(cur.rowcount==1,'handoff_race')
    c.execute("insert into events(identity,action,evidence_json) values(?,'pmos_one_shot_handoff',?)",(key,json.dumps({'instance':str(instance),'fileId':fid})))
    c.commit()
async def trial(c,root,home,instance,cfg,rec):
    from playwright.async_api import async_playwright
    scope,src,req=plan(c,root,cfg); key=cfg['identity'];fid=scope['fileId']
    rec.update(source=src['id'],menu=src['title'],filename=scope['filename'],fileId=fid,parentSha256=scope['sourceListSha256'],method=req['method'],path=req['path'])
    tags=lambda:[(t['id'],t['url']) for t in targets() if t['type']=='page']
    base=ORIGIN+'/pxf-settlement-outnetpub/#/pxf-settlement-outnetpub/columnHomeLeftMenuNew'
    tabs=tags(); ids=[i for i,u in tabs if u==base]
    check(len(ids)==1 and any(i==cfg['portal'] and u.startswith(ORIGIN+'/') for i,u in tabs),'dedicated_context_required')
    check(not (home/'claims'/sha(fid.encode())).exists(),'spent_claim')
    js={n:(PROVINCES/'jibei/scripts'/(n+'.js')).read_text() for n in ['bind_jibei_file','select_listed_detail']}
    async with async_playwright() as pw:
        browser=await pw.chromium.connect_over_cdp(PORT)
        pages=[p for ctx in browser.contexts for p in ctx.pages if p.url==base]
        check(len(pages)==1,'dedicated_page_missing');page=pages[0]
        check(not page.context.service_workers and not await page.evaluate('!!navigator.serviceWorker?.controller'),'service_worker_active')
        tr=PageTransport(page,ORIGIN,Templates(ORIGIN),15,scripts=js,gate=True)
        async with RequestGate(page,ORIGIN,page.main_frame,None) as outer:
            await tr.preflight(req)
            check(tr.last_preflight['business']==0 and tr.last_preflight['blocked']==0,'unexpected_preflight_request')
            safe=await page.evaluate("""id => {const s=window[Symbol.for('jibei.automated.file.request.fence.v1')];
              return !!s && s.proto.send===s.send && s.proto.open===s.open && !s.failed.has(id) && !s.attempts.has(id) &&
              [...s.attempts.values()].every(a=>a.remaining===0 && [...a.requests].every(x=>x.readyState===0 || x.readyState===4))}""",fid)
            check(safe,'native_fence_not_idle')
            req['_preflighted']=True; rec['preflight']=tr.last_preflight
            check_owner(root,cfg);c.execute('begin immediate'); plan(c,root,cfg)
            rec['workersBeforeDispatch']=worker_counts(); reserve(c,home/'claims',key,fid,instance)
            rec['reservedAt']=now(); rec['phase']='reserved_never_retry'
            wire=[]
            def observed(resp):
                u=urlsplit(resp.url)
                if u.path==jb.FILE and parse_qs(u.query).get('fileId')==[fid] and resp.request.method=='GET' and resp.request.frame==page.main_frame:
                    wire.append({'at':now(),'http':resp.status})
            page.on('response',observed)
            try:
                record(instance/'reserved.json',rec)
                # Reuse the existing XHR interceptor without replacing it or clearing any failed ID.
                armed=await page.evaluate("""id => {
                  const s=window[Symbol.for('jibei.automated.file.request.fence.v1')];
                  if (!s || s.proto.send!==s.send || s.proto.open!==s.open || s.failed.has(id) || s.attempts.has(id)) return false;
                  s.attempts.set(id,{attemptId:'pmos-once',deadline:Date.now()+50000,remaining:1,requests:new Set()});return true
                }""",fid)
                check(armed,'native_fence_unavailable')
                res=await asyncio.wait_for(tr.send(req),50)
                rec.update(responseAt=now(),http=res.status,contentType=res.media_type,bytes=len(res.body),sha256=sha(res.body),operation=res.operation)
                check(res.operation['business']==1 and len(wire)==1,'wire_binding_ambiguous')
                if res.status!=200 or not res.body.startswith(b'Rar!'):
                    rec['phase']='business_failure_sealed'
                    try:
                        j=json.loads(res.body); code=j.get('status')
                        if type(code) is int: rec['businessStatus']=code
                        if '未在主表和子表中找到该文件' in str(j): rec['reason']='file_not_found_by_site'
                        if '请登录后查看' in str(j): rec['reason']='site_requires_login'
                    except (ValueError,AttributeError,UnicodeError): pass
                    # Error envelopes can contain credentials; retain only their safe digest/metadata.
                    return
                raw=instance/'received.rar'
                with raw.open('xb') as dest: dest.write(res.body);dest.flush();os.fsync(dest.fileno())
                rec['receivedPath']=str(raw);rec['validation']=validate_rar(res.body,instance)
                archive=Archive(instance/'original','jibei'); item=archive.store(src['id'],rec['responseAt'][:10],res.body,'.rar',scope=key,acquisition='pmos_native_one_shot')
                check(archive.verify(item) and item in archive.records(src['id']) and sha(raw.read_bytes())==item['sha256'],'archive_check_failed')
                rec.update(original=str(archive.root/item['path']),manifest=str(archive.manifest),phase='saved_verified')
            finally:
                try:
                    await asyncio.wait_for(page.close(run_before_unload=False),10)
                    rec['disclosureClosed']=ids[0] not in {i for i,_ in tags()}
                    check(rec['disclosureClosed'],'context_close_unverified')
                finally:
                    rec['observedResponses']=wire
                    await asyncio.sleep(5.1)
                    rec['paceReleasedAt']=now();rec['outerGate']=outer.summary()
def main():
    os.umask(0o077)
    cfg=jsonfile(Path(sys.argv[1]));root=Path(cfg['legacy']).resolve();home=Path(cfg['home']).resolve()
    check(re.fullmatch('[a-zA-Z0-9_-]{1,80}',cfg['run']) and re.fullmatch('[a-f0-9]{40}',cfg['commit']),'invalid_run')
    rel=Path(__file__).resolve();check(rel==home/'releases'/cfg['commit']/'pmos/pmos/jibei_once.py','wrong_release')
    instance=home/'instances'/cfg['run']; instance.mkdir(parents=True,exist_ok=False)
    claims=home/'claims'; claims.mkdir(exist_ok=True)
    rec={'startedAt':now(),'identity':cfg['identity'],'commit':cfg['commit'],'module':str(rel),'moduleSha256':sha(rel.read_bytes()),'phase':'preflight','requestBudget':1}
    with (root/'state/turn.lock').open('rb') as lk:
        try:
            fcntl.flock(lk,fcntl.LOCK_EX|fcntl.LOCK_NB);check_owner(root,cfg);check_prior(root,cfg)
            with sqlite3.connect(root/'state/queue.sqlite3',timeout=2) as c:
                c.row_factory=sqlite3.Row;asyncio.run(trial(c,root,home,instance,cfg,rec))
        except Exception as e:
            msg=getattr(e,'code','') or str(e)
            rec['failure']=msg if re.fullmatch('[a-z_]{2,90}',msg) else type(e).__name__
            rec['phase']='reserved_error_sealed' if 'reservedAt' in rec else 'preflight_no_dispatch'
        finally:
            rec['workersAtExit']=worker_counts();rec['finishedAt']=now();record(instance/'receipt.json',rec)
    print(str(instance/'receipt.json'),rec['phase'])
    return int(rec['phase']!='saved_verified')
if __name__=='__main__': sys.exit(main())
