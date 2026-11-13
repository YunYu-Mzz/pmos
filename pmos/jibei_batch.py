"""A reviewed, content-pinned set of unprotected file IDs. No retries or scheduler."""
import asyncio
import fcntl
import json
import os
from collections import Counter
from pathlib import Path
import re
import sqlite3
import sys
import time
from urllib.parse import urlsplit,parse_qs
from . import platform
from .adapters import jibei as jb
from .adapters.jibei_reviewed_files import candidate, validate
from .archive import Archive
from .browser.transport import PageTransport,Templates
from .jibei_once import (check,check_owner,now,record,sha,targets,PORT,jsonfile,reserve,worker_counts)
from .migration.jibei import catalog,ORIGIN
from .migration.jibei_review import original
from .province import PROVINCES

BASE=ORIGIN+'/pxf-settlement-outnetpub/#/pxf-settlement-outnetpub/columnHomeLeftMenuNew'
SCRIPT=PROVINCES/'jibei/scripts'
META={'/px-settlement-infpubquery'+s for s in ('/pSysparamConfig/getZxMenuConfig','/ipMemberFolder/queryMemberFolders','/ipMemberFolder/queryMemberFoldersAndMenus','/ipHomeMenu/queryParent','/ipProvinceUrl/queryProvinceUrlList','/pSysparamConfig/getFootProg','/pSysparamConfig/getFootContact','/ipHomeMenu/changeInformationTypeIdNew','/pSysparamConfig/getMemberNewInfoCode','/ipParameterConfiguration/getByConditionByPublishType')}
def approved(data):
    rows=[r for r in data['items'] if r['review']=='validator_available' and not r['sourceHold']]
    check(len(rows)==len({r['identity'] for r in rows})==len({r['fileId'] for r in rows})==24 and
          all(r['state']=='pending' and r['consumed'] is False for r in rows),'review_scope_changed')
    return rows
def simple(e):
    v=getattr(e,'code','') or str(e)
    return v if re.fullmatch('[a-z_]{2,100}',v) else type(e).__name__
def inspect(c,root,home,r):
    key=r['identity'];fid=r['fileId']
    get=lambda k:dict(c.execute('select * from work where identity=?',(k,)).fetchone())
    w=get(key);p=get(w['parent_identity']);s=catalog()[w['source_id']];scope=jb.work_scope(w,s)
    check(not (home/'claims'/sha(fid.encode())).exists(),'spent_claim')
    check(not c.execute('select 1 from source_holds where source_id=?',(r['source'],)).fetchone(),'source_held')
    check(not c.execute("select 1 from work where status in ('leased','sent') union all select 1 from window_reads where status in ('leased','sent')").fetchone(),'old_inflight')
    peers=c.execute("select identity,status from work where json_extract(scope_json,'$.fileId')=?",(fid,)).fetchall()
    check([tuple(q) for q in peers]==[(key,'pending')] and not c.execute('select 1 from events where identity=?',(key,)).fetchone(),'consumed_or_ambiguous')
    check(not c.execute('select 1 from anomaly_retries where file_id=? or old_identity=? or retry_identity=?',(fid,key,key)).fetchone() and
          not any((root/'state'/d/key).exists() for d in ('queue_attempts','window_attempts','attempts')),'prior_attempt')
    check((s['id'],scope['fileId'],scope['filename'],scope['publicationGuid'],p['sha256'],candidate(scope))==
          (r['source'],fid,r['filename'],r['publicationGuid'],r['parentSha256'],('validator_available',r['format'])),'scope_changed')
    b=original(root,p,binding=True);parsed=jb.replay_page(p,s,original(root,p),binding=b)
    req=jb.attachment_request(w,s,p,jb.listed_files(p,s,parsed),set())
    row,=[x for x in parsed.rows if x['guid']==scope['publicationGuid']]
    mapped=[v.get('detailComponent') for k,v in b['ipcMap'] if k==row['informationId']]
    check(mapped==['unstructedMessage'] and b['viewId']==s['menu'] and b['infoCode']==s['info_code'] and b['nativeView']==s['component'],'native_mapping_unproven')
    select={**scope,'component':s['component'],'infoCode':s['info_code'],'title':row['title'],'informationId':row['informationId']}
    reduced={k:v for k,v in row.items() if k in ('title','guid','marketId','informationId','attachment','readAmount','operateDate','publishType','uploadDepartment','uploadDepartmentFather','infoCode')}
    prep={'menu':s['menu'],'code':s['info_code'],'component':s['component'],'title':s['title'],'row':reduced,'mapping':mapped[0]}
    req['prepare'].insert(0,{'script':'select_listed_detail','args':select})
    return req,prep,scope
def historical_wires(root,rows):
    ids={r['identity']:r for r in rows};indices={r['fileId'].encode():k for k,r in ids.items()};indices.update({k.encode():k for k in ids})
    past=set()
    for name in ('state','verification'):
        for folder,ds,fs in os.walk(root/name):
            for n in {'issued.json','file-lease-consumed.json'}.intersection(fs):
                p=Path(folder)/n;b=os.fsencode(folder)+b' '+p.read_bytes()
                past.update(k for token,k in indices.items() if token in b)
    return past
class Session:
    def __init__(self,ctx,stat):
        self.ctx=ctx;self.stat=stat;self.blocked=Counter();self.page=None;self.active=None
    async def route(self,route):
        req=route.request
        try: mine=req.frame.page==self.page
        except Exception: mine=False
        if not mine:return await route.fallback()
        u=urlsplit(req.url);same=f'{u.scheme}://{u.netloc}'==ORIGIN
        if same and (u.path in META or u.path in platform.GATE_AUTH_PATHS or
                     (req.method in ('GET','HEAD') and req.resource_type in platform.GATE_STATIC_TYPES and
                      (u.path.startswith('/pxf-settlement-outnetpub/') or re.search(r'\.(js|css|woff2?|ttf|jpg|jpeg|svg|gif|png|ico)$',u.path,re.I)))):
            return await route.continue_()
        self.blocked[(req.method,u.path)]+=1
        await route.abort('blockedbyclient')
    async def start(self):
        self.page=page=await self.ctx.new_page()
        self.id=(await (await self.ctx.new_cdp_session(page)).send('Target.getTargetInfo'))['targetInfo']['targetId']
        check(not self.ctx.service_workers,'unexpected_service_worker')
        await page.add_init_script(path=SCRIPT/'batch_xhr_fence.js')
        # A full Playwright route disables Chrome's asset cache. Bootstrap only with
        # the observed disclosure/CDP endpoints interdicted, on this one owned target.
        bootstrap=await self.ctx.new_cdp_session(page)
        events=[];pending=set()
        def response(msg):
            r=msg.get('response',{});u=urlsplit(r.get('url',''))
            if msg.get('type') in ('Document','XHR','Fetch') and u.scheme in ('https','http'):
                events.append({'kind':msg.get('type'),'path':u.path,'status':r.get('status')})
        bootstrap.on('Network.responseReceived',response)
        bootstrap.on('Network.loadingFailed',lambda m:events.append({'kind':m.get('type'),'netError':str(m.get('errorText',''))[:60]}))
        await bootstrap.send('Network.enable')
        async def decide(m):
            u=urlsplit(m['request']['url']); allow=u.path in META and (u.scheme+'://'+u.netloc)==ORIGIN
            if not allow:self.blocked[(m['request']['method'],u.path)]+=1
            await bootstrap.send('Fetch.continueRequest' if allow else 'Fetch.failRequest',
                                 {'requestId':m['requestId'],**({} if allow else {'errorReason':'BlockedByClient'})})
        def paused(m):
            t=asyncio.create_task(decide(m));pending.add(t);t.add_done_callback(pending.discard)
        bootstrap.on('Fetch.requestPaused',paused)
        await bootstrap.send('Fetch.enable',{'patterns':[{'urlPattern':ORIGIN+'/'+v+'*','requestStage':'Request'} for v in ('px-settlement-','px-contract-')]})
        try:
            await asyncio.wait_for(bootstrap.send('Page.navigate',{'url':BASE}),25)
            await page.wait_for_function("""()=>{let a;function w(v){if(!v||a)return;if(v.$options?.name==='chAside')a=v;else (v.$children||[]).forEach(w)}w(document.querySelector('#app')?.__vue__);return a?.leftTreedataTem?.length>0&&a.marketAside==='PHBJB'}""",timeout=45000)
            await self.ctx.route('**/*',self.route)
        finally:
            self.stat['bootstrapNetwork']=events[-36:];self.stat['bootstrapTarget']=self.id
            if pending:await asyncio.gather(*list(pending),return_exceptions=True)
            # Keep the block installed until close on failure. On success the main gate is already installed.
        await bootstrap.send('Fetch.disable')
        await bootstrap.detach()
        check(not await page.evaluate('!!navigator.serviceWorker?.controller'),'service_worker_controls_tab')
        self.tr=PageTransport(page,ORIGIN,Templates(ORIGIN),20,scripts={n:(SCRIPT/(n+'.js')).read_text() for n in ('select_listed_detail','bind_jibei_file')},gate=True)
    async def close(self):
        if not self.page:return
        await asyncio.wait_for(self.page.close(run_before_unload=False),12)
        check(not any(t['id']==self.id for t in targets()),'owned_context_still_open')
        await self.ctx.unroute('**/*',self.route)
        self.stat['closedTabs']=self.stat.get('closedTabs',0)+1
        self.stat['blockedBeforeWire']={m+' '+p:n for (m,p),n in self.blocked.items()}
    async def prepare(self,req,prep):
        await asyncio.wait_for(self.page.evaluate((SCRIPT/'retained_batch_view.js').read_text(),prep),14)
        await self.tr.preflight(req);check(self.tr.last_preflight['business']==0,'preflight_sent');req['_preflighted']=True
    async def acquire(self,req,scope,d,archive):
        page=self.page;fid=scope['fileId'];wire=[];finished=[];wires=[];fence=None
        def event(request):
            u=urlsplit(request.url)
            return u.path==jb.FILE and parse_qs(u.query).get('fileId')==[fid] and request.frame==page.main_frame
        def started(q):
            if event(q):wires.append(q)
        def onres(a):
            if event(a.request):wire.append(a.status)
        def end(q):
            if event(q):finished.append(q)
        hooks={'request':started,'response':onres,'requestfinished':end,'requestfailed':end}
        for k,v in hooks.items():page.on(k,v)
        try:
            check(await page.evaluate("id=>window[Symbol.for('pmos.jibei.bounded.files')]('arm',id)",fid),'fence_not_armed')
            d['nativeCallAt']=now();res=await asyncio.wait_for(self.tr.send(req),42)
            d.update(http=res.status,bytes=len(res.body),sha256=sha(res.body),responseAt=now(),operation=res.operation,contentType=res.media_type)
            check(res.operation['business']==1 and wire==[res.status],'wire_binding_ambiguous')
            if res.status in (401,403) or res.body[:8192].find('请登录后查看'.encode())>=0:
                d['outcome']='auth_failure_sealed';return
            if res.status!=200 or res.body.lstrip()[:1] in (b'{',b'['):
                d['outcome']='server_failure_sealed'
                try:
                    j=json.loads(res.body);code=j.get('status')
                    if type(code) is int:d['businessStatus']=code
                    if '未在主表和子表中找到该文件' in str(j):d['reason']='site_file_missing'
                except (ValueError,AttributeError):pass
                return
            try: info=validate(scope,res.body,archive.root.parent)
            except Exception as e:
                d.update(outcome='format_failure_sealed',reason=simple(e))
                # Keep returned binary for offline review. HTML and auth envelopes are never exported.
                if res.body[:4] in (b'PK\x03\x04',b'Rar!',bytes.fromhex('d0cf11e0')):
                    path=archive.root.parent/'quarantine'/d['identity'];path.parent.mkdir(exist_ok=True)
                    with path.open('xb') as f:f.write(res.body);f.flush();os.fsync(f.fileno())
                    d['quarantine']=str(path)
                return
            item=archive.store(d['source'],d['responseAt'][:10],res.body,info['format'],scope=d['identity'],acquisition='pmos_native_batch')
            check(archive.verify(item) and item['sha256']==d['sha256'],'archive_mismatch')
            d.update(outcome='saved',original=str(archive.root/item['path']),validation=info)
        except Exception as e:d.update(outcome='transport_failure_sealed',reason=simple(e))
        finally:
            try:
                fence=await page.evaluate("id=>window[Symbol.for('pmos.jibei.bounded.files')]('seal',id)",fid)
                for _ in range(12):
                    if len(finished)>=len(wires):break
                    await asyncio.sleep(.1)
                d['transportClosed']=fence['closed'] and len(wires)<=1 and len(finished)==len(wires) and all(q in finished for q in wires)
            except Exception:d['transportClosed']=False
            for k,v in hooks.items():page.remove_listener(k,v)
            d.update(nativeXHR=fence,observedResponses=wire,requestEvents=len(wires),wireFinished=len(finished))
            await asyncio.sleep(5.15)
            d['releasedAt']=now()
async def execute(c,root,home,instance,cfg,rows,stat,archive,skip):
    from playwright.async_api import async_playwright
    prior=historical_wires(root,rows)
    async with async_playwright() as pw:
        b=await pw.chromium.connect_over_cdp(PORT);entries=[t for t in targets() if t['type']=='page']
        check(any(t['id']==cfg['portal'] and t['url']==ORIGIN+'/#/dashboard' for t in entries) and
              not any(t['url']==BASE for t in entries),'exclusive_portal_required')
        ctx,=b.contexts;portal,=[p for p in ctx.pages if p.url==ORIGIN+'/#/dashboard']
        contract=jsonfile(root/'state/session_keepalive/native-contract.json')
        check(contract['portalTargetId']==cfg['portal'] and await portal.evaluate('performance.timeOrigin')==contract['pageTimeOrigin'],'portal_owner_changed')
        s=Session(ctx,stat)
        try:
            await s.start()
            for r in rows:
                key=r['identity'];fid=r['fileId'];folder=instance/'items'/key;dest=folder/'receipt.json'
                if key in skip:continue
                d={k:r[k] for k in ('source','menu','identity','filename','fileId','format')};d['startedAt']=now()
                folder.mkdir(parents=True,exist_ok=True)
                try:
                    check_owner(root,cfg)
                    check(key not in prior,'prior_wire_receipt')
                    req,prep,scope=inspect(c,root,home,r)
                    await s.prepare(req,prep)
                    check_owner(root,cfg);c.execute('begin immediate')
                    inspect(c,root,home,r)
                    reserve(c,home/'claims',key,fid,folder)
                    d['reservedAt']=now();record(folder/'reserved.json',d)
                    await s.acquire(req,scope,d,archive)
                except Exception as e:
                    c.rollback()
                    d.update(outcome='reserved_failure_sealed' if 'reservedAt' in d else 'preflight_not_sent',reason=simple(e))
                    # Keep a safe, compact diagnostic for a local DOM failure. Never log content, account or URLs.
                    text=str(e)
                    d['detail']=next((k for k in ('wrong_market','unique_menu_required','menu_changed','native_view_not_loaded','native_info_code_changed','detail_mapping_conflict','unique_parent_required','unique_row_required','native_mapping_changed','file_changed','detail_not_bound','unique_listed_attachment_required') if k in text),None)
                record(dest,d);stat['counts'][d['outcome']]+=1
                print(d['source'],key[:9],d['outcome'],d.get('reason',''),d.get('detail') or '',d.get('bytes',''),flush=True)
                if d['outcome']=='preflight_not_sent' and d.get('reason') not in {'prior_wire_receipt','prior_attempt','source_held','spent_claim','consumed_or_ambiguous'}:
                    # Fix a local preflight before consuming any other scope.
                    raise ValueError('preflight_needs_review')
                if d['outcome']=='auth_failure_sealed':raise ValueError('authentication_rejected')
                if 'reservedAt' in d and not d.get('transportClosed'):raise ValueError('transport_needs_reconciliation')
        finally:
            await s.close()
def main():
    os.umask(0o077)
    cfg=jsonfile(Path(sys.argv[1]));root=Path(cfg['legacy']);home=Path(cfg['home']);rel=Path(__file__).resolve()
    check(re.fullmatch('[0-9a-f]{40}',cfg['commit']) and rel==home/'releases'/cfg['commit']/'pmos/pmos/jibei_batch.py','wrong_release')
    check(re.fullmatch(r'batch-[a-z0-9-]+',cfg['run']),'invalid_instance')
    audit=Path(cfg['audit']).read_bytes();check(sha(audit)==cfg['auditSha256'],'review_hash_changed');rows=approved(json.loads(audit))
    instance=home/'instances'/cfg['run'];instance.mkdir(parents=True,exist_ok=False)
    stat={'startedAt':now(),'commit':cfg['commit'],'reviewSha256':sha(audit),'moduleSha256':sha(rel.read_bytes()),'counts':Counter(),'planned':len(rows)}
    archive=Archive(instance/'original','jibei')
    with (root/'state/turn.lock').open('rb') as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB);check_owner(root,cfg)
            with sqlite3.connect(root/'state/queue.sqlite3',timeout=3) as c:
                c.row_factory=sqlite3.Row
                asyncio.run(execute(c,root,home,instance,cfg,rows,stat,archive,set()))
            stat['phase']='completed'
        except Exception as e:stat.update(phase='protected_exit',reason=simple(e))
        finally:
            stat['workersAtExit']=worker_counts();stat['finishedAt']=now();record(instance/'receipt.json',stat)
    print(json.dumps(stat,ensure_ascii=False),flush=True);return int(stat['phase']!='completed')
if __name__=='__main__':sys.exit(main())
