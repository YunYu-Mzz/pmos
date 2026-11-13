"""Read already captured, hash-verified Jibei bytes only. Never opens a browser or queue."""
from pathlib import Path,PurePosixPath
from collections import Counter
import io,json,re,sys,zipfile,subprocess
from .adapters.jibei_reviewed_files import parse_xml
from .archive import Archive
from .excel import zip_preflight
from .jibei_once import check,sha,record

P='http://schemas.openxmlformats.org/presentationml/2006/main'
R='http://schemas.openxmlformats.org/officeDocument/2006/relationships'
PK='http://schemas.openxmlformats.org/package/2006/relationships'
CT='http://schemas.openxmlformats.org/package/2006/content-types'
def check_slides(payload):
    with zipfile.ZipFile(io.BytesIO(payload)) as z:
        zip_preflight(z);check(z.testzip() is None,'pptx_crc_failed')
        types=parse_xml(z,'[Content_Types].xml','Types')
        declarations={e.get('PartName'):e.get('ContentType') for e in types.findall('{'+CT+'}Override')}
        check(declarations.get('/ppt/presentation.xml')=='application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml','pptx_content_type_changed')
        doc=parse_xml(z,'ppt/presentation.xml','presentation')
        rel=parse_xml(z,'ppt/_rels/presentation.xml.rels','Relationships')
        ids=[e.get('{'+R+'}id') for e in doc.findall('{'+P+'}sldIdLst/{'+P+'}sldId')]
        check(0<len(ids)<=2048 and len(set(ids))==len(ids),'pptx_slide_list_invalid')
        for rid in ids:
            found=[e for e in rel.findall('{'+PK+'}Relationship') if e.get('Id')==rid and e.get('Type')==R+'/slide' and e.get('TargetMode','Internal')=='Internal']
            check(len(found)==1,'pptx_slide_relationship_missing')
            target=found[0].get('Target','');check(re.fullmatch(r'(?:/ppt/)?(?:slides/slide[0-9]+\.xml)',target),'pptx_slide_target_invalid')
            name=target[1:] if target.startswith('/') else 'ppt/'+target
            check(declarations.get('/'+name)=='application/vnd.openxmlformats-officedocument.presentationml.slide+xml','pptx_slide_content_type_missing')
            slide=parse_xml(z,name,'sld');check(slide.tag=='{'+P+'}sld','pptx_slide_namespace_changed')
    return {'format':'.pptx','slideCount':len(ids),'crc':'passed','allSlideRelationships':'verified'}
def check_pdf_archive(payload):
    with zipfile.ZipFile(io.BytesIO(payload)) as z:
        zip_preflight(z);check(z.testzip() is None,'zip_crc_failed')
        members=[m for m in z.infolist() if not m.is_dir()]
        check(0<len(members)<=128,'invalid_member_count')
        counts=[]
        for m in members:
            check(m.filename.lower().endswith('.pdf') and 0<m.file_size<=32*1024**2,'unexpected_archive_member')
            pdf=z.read(m)
            check(pdf.startswith(b'%PDF-') and pdf.rstrip().endswith(b'%%EOF'),'incomplete_archive_pdf')
            stat=subprocess.run(['/usr/bin/pdfinfo','-'],input=pdf,capture_output=True,timeout=10,env={'LC_ALL':'C'})
            pages=re.search(rb'(?m)^Pages:\s+(\d+)\s*$',stat.stdout)
            check(stat.returncode==0 and b'Syntax Error' not in stat.stderr and pages and int(pages[1])>0,'unreadable_archive_pdf')
            counts.append(int(pages[1]))
    return {'format':'.zip','pdfCount':len(counts),'pdfPages':counts,'crc':'passed','allPdfMembers':'verified'}
def review(instance):
    check((instance/'receipt.json').is_file(),'wait_for_batch_exit')
    target=instance/'offline_review';target.mkdir(exist_ok=False,mode=0o700)
    archive=Archive(target/'original','jibei');out=[]
    for receipt in sorted(instance.glob('items/*/receipt.json')):
        d=json.loads(receipt.read_bytes())
        checks={('.ppt','file_structure_mismatch'):check_slides,('.rar','not_rar'):check_pdf_archive}
        validate=checks.get((d['format'],d.get('reason')))
        if d.get('outcome')!='format_failure_sealed' or not validate or not d.get('quarantine'):continue
        raw=Path(d['quarantine']);key=d['identity']
        check(raw.resolve()==instance.resolve()/'quarantine'/key and re.fullmatch('[0-9a-f]{64}',key),'own_quarantine_required')
        data=raw.read_bytes();check(len(data)==d['bytes'] and sha(data)==d['sha256'] and d['http']==200 and d['observedResponses']==[200] and d['requestEvents']==1,'retained_bytes_changed')
        try: proof=validate(data)
        except (ValueError,KeyError,zipfile.BadZipFile):continue
        m=archive.store(d['source'],d['responseAt'][:10],data,proof['format'],scope=key,acquisition='offline_original_type_validation')
        check(archive.verify(m) and m['sha256']==d['sha256'],'original_verification_failed')
        out.append(dict(identity=key,source=d['source'],filename=d['filename'],fileId=d['fileId'],sha256=d['sha256'],bytes=d['bytes'],original=str(archive.root/m['path']),originalReceipt=str(receipt),validation=proof))
    record(target/'verified.json',{'fileCount':len(out),'additionalRequests':0,'items':out});print('verified',len(out))
if __name__=='__main__':review(Path(sys.argv[1]).resolve())
