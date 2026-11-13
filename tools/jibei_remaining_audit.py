"""Offline only: reconcile a frozen continuation plan with retained originals and current dedup state."""
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from pmos.adapters import jibei as jb
from pmos.adapters.jibei_reviewed_files import candidate,reviewed_detail_request
from pmos.migration.jibei import catalog
from pmos.migration.jibei_review import original

def audit(root,plan_path,pilot_path):
    sources=catalog();p=json.loads(plan_path.read_bytes());pilot=json.loads(pilot_path.read_bytes())
    c=sqlite3.connect((root/'state/queue.sqlite3').as_uri()+'?mode=ro',uri=True)
    c.row_factory=sqlite3.Row;c.execute('begin')
    work={r['identity']:dict(r) for r in c.execute('select * from work')}
    used={json.loads(r['scope_json']).get('fileId') for r in work.values() if r['kind']=='attachment' and r['status']!='pending'}
    old_issued={r[0] for r in c.execute("select identity from events where action='sent_before_native_action'")}
    used.update(json.loads(work[k]['scope_json']).get('fileId') for k in old_issued if k in work)
    for f in (root/'state/file_recovery_once').glob('*/file-lease-consumed.json'):
        used.add(json.loads(f.read_bytes())['fileId'])
    holds=dict(c.execute('select source_id,reason from source_holds'))
    items=[];result=[]
    for e in p['skipped']:
        key=e['identity'];w=work[key]; src=sources[w['source_id']]
        r={'identity':key,'source':src['id'],'menu':src['title'],'previousReason':e['reason'],'state':w['status'],'sourceHold':holds.get(src['id'])}
        if e['reason'].startswith('source_held:'):
            assert src['id'] in holds;r['review']='source_hold_preserved'
        elif e['reason']=='file_id_consumed_or_failed_in_any_directory':
            fid=json.loads(w['scope_json'])['fileId'];assert fid in used
            r.update(review='file_id_already_used',fileId=fid)
        else:
            scope=jb.work_scope(w,src);parent=work[w['parent_identity']]
            assert parent['source_id']==w['source_id'] and parent['status']=='saved' and parent['sha256']==scope['sourceListSha256']
            raw=original(root,parent); assert sha256(raw).hexdigest()==parent['sha256'] and len(raw)==parent['bytes']
            native=json.loads(raw);assert native['status']==0
            row,=[a for a in native['data']['list'] if a['guid']==scope['publicationGuid']]
            matches=[f for f in json.loads(row['attachment']) if f['id']==scope['fileId'] and f['name']==scope['filename']]
            # The source can itself list multiple identical placeholders.
            assert matches
            r.update(filename=scope['filename'],fileId=scope['fileId'],parentSha256=parent['sha256'],publicationGuid=row['guid'])
            if e['reason']=='observed_native_detail_mapping_missing':
                assert scope['fileId'] not in used and key not in old_issued and w['status']=='pending'
                proof,req=reviewed_detail_request(c,root,src,w,used); assert req['required_native_query']=={'fileId':scope['fileId']}; result.append({**proof,'sourceHold':holds.get(src['id']),'sendAuthorizedByAudit':False})
                r.update(review='detail_mapping_proved_offline',informationId=proof['informationId'])
            else:
                assert e['reason']=='unsupported_original_format'
                action,ext=candidate(scope);r.update(review=action,format=ext,consumed=scope['fileId'] in used)
                if key==pilot['identity']:
                    assert pilot['phase']=='saved_verified' and w['error']=='transferred_to_pmos_once_no_replay'
                    path=Path(pilot['original']);assert path.is_file() and sha256(path.read_bytes()).hexdigest()==pilot['sha256']
                    r.update(review='pilot_saved_verified',original=str(path),sha256=pilot['sha256'])
        items.append(r)
    assert len({i['identity'] for i in items})==len(items)
    return dict(planSha256=sha256(plan_path.read_bytes()).hexdigest(),items=items,count=len(items),reviewCounts=dict(Counter(x['review'] for x in items)),
                currentQueue=dict(c.execute('select status,count(*) from work group by status')),sourceHolds=len(holds),detailMappings=result)
if __name__=='__main__':
    print(json.dumps(audit(*(Path(k).resolve() for k in sys.argv[1:])),ensure_ascii=False,indent=2))
