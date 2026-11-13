"""Offline classification and integrity checks for surviving Jibei listed attachments.
An extension is only a validation plan; it does not authorize network dispatch.
"""
import io
from pathlib import PurePosixPath
import re
import struct
import zipfile
from xml.etree import ElementTree as ET
from . import jibei as jb
from ..excel import check_document, zip_preflight
from ..migration.jibei_review import original
from hashlib import sha256

def need(v, why):
    if not v: raise ValueError(why)

def candidate(scope):
    fid,name=scope['fileId'],scope['filename']
    if not re.fullmatch('[ln][0-9a-fA-F]{32}',fid) or name in ('','undefined'):
        return 'invalid_listing_identity',None
    label=name.removesuffix(';')
    if ';' in label: return 'multiple_names_one_id',None
    ext=PurePosixPath(label).suffix.lower()
    return ({'.wps':'conditional_office_payload','.ceb':'no_content_validator'}.get(ext,
             'validator_available' if ext in ('.docx','.xlsx','.rar','.ppt','.ofd') else 'not_reviewed'),ext)

def parse_xml(z,name,local):
    info=z.getinfo(name)
    need(0<info.file_size<=4*1024**2,'xml_size')
    raw=z.read(name)
    # Reject declarations of custom entities in any encoding, including UTF-16/32.
    need(b'<!DOCTYPE' not in raw.replace(b'\x00',b'').upper(),'untrusted_xml_doctype')
    root=ET.fromstring(raw);need(root.tag.rsplit('}',1)[-1]==local,'xml_type_changed')
    return root

def odf_ref(base, name):
    need(isinstance(name,str) and name and name.strip()==name,'ofd_ref_empty')
    path=PurePosixPath(name)
    need(not path.is_absolute() and '..' not in path.parts and '\\' not in name and ':' not in name,'ofd_ref_unsafe')
    return str(PurePosixPath(base)/path)

def validate(scope,raw,tmp):
    kind,ext=candidate(scope);need(kind in ('validator_available','conditional_office_payload'),'listed_file_not_supported')
    need(0<len(raw)<=64*1024**2,'size_limit')
    if ext=='.rar':
        from ..jibei_once import validate_rar
        return {**validate_rar(raw,tmp),'format':'.rar'}
    if ext=='.ofd':
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            zip_preflight(z); need(z.testzip() is None,'ofd_crc_error')
            root=parse_xml(z,'OFD.xml','OFD');ns={'o':'http://www.ofdspec.org/2016'}
            refs=root.findall('o:DocBody/o:DocRoot',ns);need(len(refs)==1,'ofd_doc_missing')
            docpath=odf_ref('',refs[0].text); doc=parse_xml(z,docpath,'Document')
            pages=doc.findall('o:Pages/o:Page',ns);need(0<len(pages)<=2048,'ofd_pages_missing')
            for page in pages:
                parse_xml(z,odf_ref(PurePosixPath(docpath).parent,page.get('BaseLoc')),'Page')
        return {'format':ext,'pages':len(pages)}
    detected=check_document(raw)['format']
    need(detected==ext or (ext=='.wps' and detected in ('.doc','.docx')),'file_structure_mismatch')
    if detected in ('.docx','.xlsx'):
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            parse_xml(z,'[Content_Types].xml','Types')
            parse_xml(z,'word/document.xml' if detected=='.docx' else 'xl/workbook.xml','document' if detected=='.docx' else 'workbook')
    elif detected=='.ppt':
        import olefile
        with olefile.OleFileIO(io.BytesIO(raw),raise_defects=olefile.DEFECT_INCORRECT) as ppt:
            data=ppt.openstream('PowerPoint Document').read()
            cur=ppt.openstream('Current User').read()
            need(len(cur)>=24 and struct.unpack_from('<H',cur,2)[0]==4086,'ppt_current_user_missing')
            off=struct.unpack_from('<I',cur,16)[0]
            need(off+8<=len(data) and struct.unpack_from('<H',data,off+2)[0]==4085 and
                 off+8+struct.unpack_from('<I',data,off+4)[0]<=len(data),'ppt_current_edit_invalid')
    return {'format':detected,'listedExtension':ext}

def detail_mapping(c,root,source,child):
    """Exact page-two JB015 file with same-query first-page native routing proof."""
    need(source['id']=='JB015' and source['component']=='operationOrganizationQuery','wrong_detail_source')
    get=lambda k: dict(c.execute('select * from work where identity=?',(k,)).fetchone())
    parent=get(child['parent_identity']); donor=get(parent['parent_identity'])
    rows=[];scopes=[];maps=[]
    for w,page in ((donor,1),(parent,2)):
        b=original(root,w,binding=True); raw=original(root,w)
        parsed=jb.replay_page(w,source,raw,binding=b)
        s,n,_=jb.page_scope(w,source)
        need(n==page and b.get('viewId')==source['menu'] and b.get('marketId')=='PHBJB' and
             b.get('params',{}).get('data')==s['data'] and
             b['params']['pageInfo']['pageNum']==n and b['params']['pageInfo']['pageSize']==s['pageSize'],'own_page_binding_required')
        scopes.append(s);rows.append(parsed.rows)
        maps.extend(b.get('ipcMap',[]))
    need(scopes[0]=={**scopes[1],'pageNum':1} and donor['total']==parent['total'],'same_query_required')
    listed=jb.listed_files(parent,source,parsed)
    cs=jb.work_scope(child,source); need(child['kind']=='attachment' and cs==listed.get(child['identity']),'exact_parent_file_required')
    selected,=[r for r in rows[1] if r['guid']==cs['publicationGuid']]
    info=selected['informationId'];donors=[r for r in rows[0] if r.get('informationId')==info and r.get('detailComponent')]
    need(donors and all(r.get('marketId')=='PHBJB' and r.get('informationTypeId')==selected['informationTypeId'] and r.get('sourceData')==selected.get('sourceData') for r in donors),'same_publication_type_required')
    values={r['detailComponent'] for r in rows[0]+rows[1] if r.get('informationId')==info and r.get('detailComponent')}
    values.update(v.get('detailComponent') for k,v in maps if k==info)
    need(values=={'unstructedMessage'},'ambiguous_native_detail')
    js='0b2955bf40b33f7905536851f99f2fec22c90690a089e41d70a69e6c4aaec25c'
    code=(root/'state/code_evidence'/(js+'.js')).read_bytes()
    need(sha256(code).hexdigest()==js and b't.detailComponent=t.ipcMap.get(e.informationId).detailComponent' in code,'observed_native_route_required')
    return {'menuGuid':source['menu'],'informationId':info,'detailComponent':'unstructedMessage','donorSha256':donor['sha256'],
            'matchingDonorRows':len(donors),'parentSha256':parent['sha256'],'publicationGuid':cs['publicationGuid'],'fileId':cs['fileId'],
            'identity':child['identity'],'nativeCodeSha256':js,'runtimeMatchRequired':True}

def reviewed_detail_request(c,root,source,work,consumed_files):
    """Offline plan only. Native preflight must still find this mapping on the real page."""
    proof=detail_mapping(c,root,source,work)
    parent=dict(c.execute('select * from work where identity=?',(work['parent_identity'],)).fetchone())
    parsed=jb.replay_page(parent,source,original(root,parent),binding=original(root,parent,binding=True))
    scopes=jb.listed_files(parent,source,parsed);scope=scopes[work['identity']]
    req=jb.attachment_request(work,source,parent,scopes,consumed_files)
    row,=[r for r in parsed.rows if r['guid']==proof['publicationGuid']]
    req['prepare'].insert(0,{'script':'select_listed_detail','args':{**scope,'component':source['component'],
                            'infoCode':source['info_code'],'title':row['title'],'informationId':proof['informationId']}})
    return proof,req
