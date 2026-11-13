"""Synthetic native calls and old work exports; never import the producer."""
import asyncio
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import AsyncMock

from pmos.adapters import jibei as jb
from pmos.browser.transport import RequestGate
from pmos.contracts import canonical
from pmos.engine import Engine
from pmos.faults import Fault
from pmos.migration.jibei import catalog, first_page_specs
from pmos.migration.jibei_review import review
from pmos.province import Province
from pmos.validate import Response, evaluate


def fixture():
    src = catalog()["JB048"]
    data = {"marketId":"PHBJB", "menuId":src["menu"], "filter":[]}
    scope = {"method":"POST", "path":src["path"], "pageNum":1, "pageSize":10, "data":data}
    key = jb.old_key("listing", src["id"], scope)
    file = {"id":"file-x", "name":"notice.pdf"}
    rows = [{"guid":str(i), "attachment":json.dumps([file] if i==0 else [])} for i in range(10)]
    raw = canonical({"status":0,"data":{"list":rows,"total":11,"pageNum":1,"pageSize":10}})
    digest = sha256(raw).hexdigest()
    r = {"identity":key,"kind":"listing","source_id":src["id"],"scope_json":json.dumps(scope),"status":"saved",
         "raw_path":"state/attempts/"+key+"/response.body","sha256":digest,"bytes":len(raw),"rows":10,"total":11,
         "receipt_json":json.dumps({"identity":key,"sha256":digest,"bytes":len(raw),"response":{"status":200},
                                    "method":"POST","path":src["path"],"bound":True,"rows":10,"total":11})}
    binding = {"viewId":src["menu"],"infoCode":src["info_code"],"marketId":"PHBJB","nativeView":src["component"],
               "params":{"data":data,"pageInfo":{"pageNum":1,"pageSize":10}}}
    return src, scope, r, raw, binding


class JibeiTests(TestCase):
    def test_confirmed_catalog_and_candidate_routes(self):
        c, specs = catalog(), first_page_specs()
        self.assertEqual(len(c), 182)
        self.assertEqual(c["JB091"]["family"], "publication")
        self.assertEqual(c["JB159"]["family"], "public_member_service")
        self.assertTrue({"JB048","JB155"} <= specs.keys())
        self.assertFalse({"JB001","JB007","JB091","JB159"} & specs.keys())
        province = Province.load("jibei")
        self.assertFalse(province.enabled())
        self.assertTrue(province.browser["request_gate"])
        for spec in specs.values():
            req = spec.build("2026-11-06")
            self.assertEqual(req["required_native_body"]["pageInfo.pageNum"], 1)
            self.assertEqual(req["args"], [c[spec.id]["menu"]])

    def test_only_own_pending_next_page_compiles(self):
        src, scope, parent, raw, binding = fixture()
        child_scope = {**scope, "pageNum":2}
        child = {**parent,"scope_json":json.dumps(child_scope),"parent_identity":parent["identity"],
                 "status":"pending","identity":jb.old_key("listing",src["id"],child_scope)}
        plan = jb.next_publication_request(child,src,parent,raw,binding)
        self.assertEqual((plan["call"],plan["args"]), ("handleCurrent",[2]))
        for change in ({"status":"sent"}, {"identity":"unknown"}, {"parent_identity":"wrong"}):
            with self.assertRaises(ValueError):
                jb.next_publication_request({**child,**change},src,parent,raw,binding)
        with self.assertRaises(ValueError):
            jb.next_publication_request(child,src,parent,raw,{**binding,"viewId":"other"})

    def test_error_envelope_empty_and_wrong_page(self):
        spec = {"kind":"jibei_page","family":"publication","page":1,"page_size":20}
        def classify(body):
            return evaluate(spec,Response(200,"application/json",canonical(body))).result
        data = {"pageNum":1,"pageSize":20,"total":0,"list":None}
        self.assertEqual(classify({"status":0,"data":data}),"empty")
        for body in ({"status":0,"data":None},{"status":40302,"data":data},
                     {"status":False,"data":data},{"status":0,"data":{**data,"pageNum":True}},
                     {"status":0,"data":{**data,"total":1}},
                     {"status":0,"data":{**data,"pageNum":2}}):
            with self.assertRaises(Fault):
                classify(body)

    def test_service_success_code_restricted_to_service(self):
        body = canonical({"status":200,"data":{"pageNum":1,"pageSize":20,"total":1,
                                               "list":[{"id":"m","membersType":"10"}]}})
        self.assertFalse(jb.decode_page(body,"public_member_service",1,20,members_type="10").empty)
        with self.assertRaises(ValueError):
            jb.decode_page(body,"publication",1,20)
        with self.assertRaises(ValueError):
            jb.decode_page(body,"public_member_service",1,20,members_type="30")

    def test_work_export_replay_and_cross_menu_consumption(self):
        src, scope, parent, raw, binding = fixture()
        parsed = jb.replay_page(parent,src,raw)
        ((key, fs),) = jb.listed_files(parent,src,parsed).items()
        child = {"identity":key,"source_id":src["id"],"kind":"attachment","scope_json":json.dumps(fs),
                 "status":"pending","parent_identity":parent["identity"]}
        other = catalog()["JB052"]
        oscope = {**fs, "menuGuid":other["menu"]}
        consumed = {**child,"source_id":other["id"],"status":"held","scope_json":json.dumps(oscope),
                    "identity":jb.old_key("attachment",other["id"],oscope)}
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            original = root/parent["raw_path"]
            original.parent.mkdir(parents=True)
            original.write_bytes(raw)
            snap = root/"rows.json"
            def run(rows):
                snap.write_bytes(canonical(rows))
                return review(snap,sha256(snap.read_bytes()).hexdigest(),root,"offline")
            self.assertEqual(run([child,parent])["pending_references"],{"listed_attachment_reference":1})
            self.assertEqual(run([child,consumed,parent])["pending_references"],{})
            self.assertEqual(run([child,{**parent,"sha256":"0"*64}])["replayed"],{})
            self.assertEqual(run([{**parent,"raw_path":"../unrelated.json"}])["replayed"],{})
            original.unlink()
            original.symlink_to(snap)
            self.assertEqual(run([parent])["held"],{"bounded_regular_file_required":1})
            with self.assertRaisesRegex(ValueError,"sha256_changed"):
                review(snap,"0"*64,root,"offline")

    def test_request_gate_ignores_wrong_frame_and_blocks_mismatched_query(self):
        src, _, _, _, _ = fixture()
        origin = "https://pmos.jibei.sgcc.com.cn"
        frame = SimpleNamespace(parent_frame=None)
        gate = RequestGate(None,origin,frame,("POST",src["path"]))
        gate.required_body = {"data.menuId":src["menu"],"pageInfo.pageNum":1}
        def send(menu,n,f):
            req = SimpleNamespace(url=origin+src["path"], method="POST", frame=f, resource_type="xhr",
                                  post_data_json={"data":{"menuId":menu},"pageInfo":{"pageNum":n}})
            route = SimpleNamespace(request=req, abort=AsyncMock(), continue_=AsyncMock())
            asyncio.run(gate.handle(route))
            return route
        for menu, n, f in (("other",1,frame),(src["menu"],True,frame),
                           (src["menu"],1,SimpleNamespace(parent_frame=frame))):
            send(menu,n,f).abort.assert_awaited_once()
        self.assertIsNone(gate.admitted)
        ok = send(src["menu"],1,frame)
        self.assertIs(gate.admitted,ok.request)
        send(src["menu"],1,frame).abort.assert_awaited_once()

    def test_file_gate_checks_id_once_even_for_a_static_resource(self):
        origin, frame = "https://pmos.jibei.sgcc.com.cn", SimpleNamespace(parent_frame=None)
        gate = RequestGate(None, origin, frame, ("GET",jb.FILE))
        gate.required_query = {"fileId":"target"}
        for query, ok in (("fileId=other",False),("fileId=target&fileId=other",False),
                          ("fileId=target",True),("fileId=target",False)):
            req = SimpleNamespace(url=origin+jb.FILE+"?"+query, method="GET", frame=frame, resource_type="image")
            route = SimpleNamespace(request=req, continue_=AsyncMock(), abort=AsyncMock())
            asyncio.run(gate.handle(route))
            (route.continue_ if ok else route.abort).assert_awaited_once()

    def test_shared_engine_archives_one_fixture(self):
        spec = first_page_specs()["JB048"]
        page = {"pageNum":1,"pageSize":20,"total":1,"list":[{"guid":"fixture","value":0}]}
        sender = SimpleNamespace(send=AsyncMock(return_value=Response(200,"application/json",
                                                      canonical({"status":0,"data":page}))))
        with TemporaryDirectory() as tmp:
            eng = Engine(Province.load("jibei"),sender,instance=Path(tmp),account_alias="fixture")
            eng.acquire()
            try:
                eng.ledger.seed(spec.id,["2026-11-06"])
                result = asyncio.run(eng.collect(spec,"2026-11-06"))
                self.assertTrue(eng.archive.verify(result.record))
                with self.assertRaisesRegex(Fault,"consumed_identity_requires_review"):
                    asyncio.run(eng.collect(spec,"2026-11-06"))
                sender.send.assert_awaited_once()
            finally:
                eng.release()
