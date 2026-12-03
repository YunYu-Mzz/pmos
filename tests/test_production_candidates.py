"""Offline candidate runs through a real ledger, transport and browser gate."""
import asyncio
import base64
from contextlib import closing
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from pmos.browser import inspection
from pmos.browser.attach import AttachError
from pmos.browser.navigation_inspection import inspection_expression
from pmos.browser.observation import observation_owner, province_owner
from pmos.contracts import ParsedArtifact, canonical
from pmos.engine import Engine
from pmos.faults import Fault
from pmos.ledger import Ledger
from pmos.production_candidates import LIMIT, run_candidates
from pmos.production_navigation_inspection import ATTACHMENT_CLICK, ATTACHMENT_PATH, PORTAL_NOT_READY
from pmos.production_handoff import first_handoff
from pmos.province import Province
from pmos.province_registry import NAVIGATION_KEY, registration
from pmos.spec import DatasetSpec

from observation_helpers import CDPSession, Context, Page, Request, Response, Route

PROVINCE = "heilongjiang"
DAY = "2026-10-31"
APPROVAL = "批准合成规格在固定日期合计不超过四次请求"
KEEPER = "/px-common-authority/framework/login/forAWhile"
DISCLOSURE_TARGET = "/px-settlement-infpubquery/ipDisclosureApply/getDataJykstzgk"
INDEPENDENT_DIRECTORY = "/fixture/independent-directory"
PORTAL_DIRECTORY = "/fixture/portal-directory"
RAW_COLUMN = "synthetic-confidential-column-value"
WIRE_MENU = "synthetic-hl236-menu"


def decode(raw, contract):
    assert contract["_pmos_period_bound"] and contract["expected_period"] == DAY
    rows = json.loads(raw)["data"]
    return ParsedArtifact(rows, not rows)


class CandidatePage(Page):
    def __init__(self):
        super().__init__()
        self.page = self.main_frame = self
        self.calls = []
        self.routes = []
        self.status = 200
        self.keeper_status = 200
        self.wire_date = DAY
        self.try_extra_background = False

    async def route_request(self, path, *, method="POST", resource_type="xhr", status=200, body=None):
        answer = Response(status=status)
        answer.headers = {"content-type": "application/json"}
        request = Request("https://example.invalid" + path, method=method, resource_type=resource_type,
                          body=body, response=answer)
        request.frame = self
        request.post_data_json = body
        route = Route(request, before=lambda: self.calls.append(path))
        self.routes.append((path, route))
        await self.context.handler(route)


class Navigator:
    def __init__(self, page, province, gate):
        self.page, self.gate = page, gate

    async def ensure_frame(self, request):
        if NAVIGATION_KEY in request:
            async with self.gate.navigation("entry", request):
                await self.page.route_request("/entry", method="GET", resource_type="document")
                await self.page.route_request(KEEPER, status=self.page.keeper_status)
            async with self.gate.navigation("leaf", request):
                await self.page.route_request("/options")
        return self.page


class Native:
    def __init__(self, page, province, gate):
        self.page, self.gate = page, gate

    async def invoke(self, request):
        frame = await self.select_frame(request)
        self.gate.expect(frame, request)
        await frame.route_request(request["path"], body={"date": frame.wire_date, "name": None}, status=frame.status)
        if frame.try_extra_background:
            await frame.route_request(KEEPER)


class InspectPage(CandidatePage):
    def __init__(self):
        super().__init__()
        listeners = Context()
        self.on, self.remove_listener = listeners.on, listeners.remove_listener
        self.menu = None
        self.mount = None
        self.menus = []
        self.at_ms = 1000000
        self.reuse_mount = False
        self.raw_field = False
        self.leaf_requests = []
        self.disclosure_tree = {"menus": []}
        self.read_overrides = {}
        self.menu_values = {}
        self.menu_matches = {}
        self.selection_complete = False
        self.first_read_before_selection = 0
        self.attachment_reads = []
        self.attachment_clicks = []
        self.click_requests = []

    def is_detached(self):
        return False

    async def evaluate(self, script, argument=None):
        if "PMOS_DISCLOSURE_TREE" in script or "PMOS_OBSERVE_TREE" in script:
            return self.disclosure_tree
        if "pmos.navigationInspection" not in script:
            return await super().evaluate(script, argument)
        phase = argument["phase"]
        if phase == "attachments":
            self.attachment_reads.append(argument)
        if phase == ATTACHMENT_CLICK:
            self.attachment_clicks.append(argument)
            for args, kwargs in self.click_requests:
                await self.cdp.navigate_request(*args, **kwargs)
            return "clicked"
        if phase in self.read_overrides:
            value = self.read_overrides[phase]
            if isinstance(value, Exception):
                raise value
            return value
        if phase == "before":
            return [self.mount] if self.mount else []
        if phase == "first" and not self.selection_complete:
            self.first_read_before_selection += 1
        if argument["menuSha256"] != self.menu:
            return "read_unavailable"
        self.at_ms += 1
        value = self.menu_values.get(self.menu, RAW_COLUMN)
        field = {"path": "$data.menuId", "type": "string", "sha256": hashlib.sha256(value.encode()).hexdigest()}
        if self.raw_field:
            field["value"] = RAW_COLUMN
        reply = {"mount_generation": self.mount, "at_ms": self.at_ms, "fields": [field]}
        if self.menu in self.menu_matches:
            reply["menu_matches"] = self.menu_matches[self.menu]
        return reply


class InspectCDP(CDPSession):
    def __init__(self, page):
        super().__init__(page)
        self.page = page
        self.events = {}
        self.delivered = {}
        self.approved = []
        self.refused = []
        self.on_forward = lambda seq: None

    def pause(self, path, *, status=200, method="GET", resource="Image", body=None, headers=None, redirected=None,
              queued=None, frame="main", post=None):
        seq = str(len(self.events) + 1)
        event = {"requestId": seq, "request": {"url": "https://example.invalid" + path, "method": method},
                 "resourceType": resource, "frameId": frame}
        if isinstance(post, bytes):
            event["request"]["postDataEntries"] = [{"bytes": base64.b64encode(post).decode()}]
        elif post is not None:
            event["request"]["postData"] = json.dumps(post)
        if redirected:
            event["redirectedRequestId"] = redirected
        terminal = {**event, "responseStatusCode": status,
                    "responseHeaders": [{"name": k, "value": v} for k, v in (headers or {}).items()]}
        self.events[seq] = (path, terminal, body, queued)
        self.delivered[seq] = asyncio.Event()
        self.emit("Fetch.requestPaused", event)
        return seq

    async def navigate_request(self, *args, **kwargs):
        seq = self.pause(*args, **kwargs)
        await asyncio.wait_for(self.delivered[seq].wait(), 2)
        return seq

    async def send(self, method, params=None):
        await super().send(method, params)
        if method == "Page.getFrameTree":
            return {"frameTree": {"frame": {"id": "main", "url": self.page.url}}}
        seq = (params or {}).get("requestId")
        if seq is None:
            return
        path, terminal, body, queued = self.events[seq]
        if method == "Fetch.getResponseBody":
            if isinstance(body, bytes):
                return {"body": base64.b64encode(body).decode(), "base64Encoded": True}
            return {"body": json.dumps({"status": 0} if body is None else body), "base64Encoded": False}
        if method == "Fetch.failRequest":
            self.refused.append(path)
        elif method == "Fetch.continueRequest" and seq not in self.approved:
            self.on_forward(seq)
            self.approved.append(seq)
            if queued:
                # Chrome can enqueue a further request before the previous response arrives.
                self.pause(*queued)
            self.emit("Fetch.requestPaused", terminal)
            return
        self.delivered[seq].set()


class InspectNavigator:
    def __init__(self, page, province, gate):
        self.page, self.gate = page, gate

    async def ensure_frame(self, request):
        plan = request[NAVIGATION_KEY]
        if self.page.url != self.gate.origin + plan["entry"]:
            async with self.gate.navigation("entry", request):
                await self.page.cdp.navigate_request("/entry", resource="Document")
                self.page.url = self.gate.origin + plan["entry"]
        self.page.menus.append(plan["dataset"])
        self.page.selection_complete = False
        async with self.gate.navigation("leaf", request):
            self.page.menu = plan["menu_sha256"]
            if not self.page.reuse_mount or self.page.mount is None:
                self.page.mount = f"{len(self.page.menus):032x}"
            for args, kwargs in self.page.leaf_requests:
                await self.page.cdp.navigate_request(*args, **kwargs)
            await asyncio.sleep(.06)  # Let the first reader see a mount before the navigator returns.
        self.page.selection_complete = True
        if not plan["disclosure"]:
            element = SimpleNamespace(is_visible=AsyncMock(return_value=True))
            frame = SimpleNamespace(url=self.gate.origin + request["frame"], is_detached=lambda: False,
                                    frame_element=AsyncMock(return_value=element), evaluate=self.page.evaluate)
            self.page.frames.append(frame)
            return frame
        return self.page


class ProductionCandidatesTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        directory = self.root / "profiles" / PROVINCE
        (directory / "datasets").mkdir(parents=True)
        (directory / "province.json").write_text(json.dumps({"id": PROVINCE, "name": "合成黑龙江",
            "origin": "https://example.invalid", "release": {"mode": "production"},
            "policy": {"response_interval_seconds": .2, "request_timeout_seconds": 10}}))
        spec = DatasetSpec("official", "合成正式", "enabled", {"kind": "day", "start": DAY, "end": "today"},
                           {"transport": "component", "method": "POST", "path": "/first", "frame": "/#/home",
                            "component": "Fixture", "call": "query", "match_request_body": {"date": "{date}", "name": None}},
                           {"kind": "json"}, source={"decoder_contract": {"profile": "whole_day_candidate"}})
        spec.save(directory / "datasets/official.json")
        for name, path in (("firstW", "/first"), ("secondW", "/second"), ("unlistedW", "/unlisted")):
            replace(spec, id=name, status="candidate", period={"kind": "day", "start": DAY, "end": DAY},
                    request={**spec.request, "path": path}).save(directory / "datasets" / (name + ".json"))
        self.province = Province.load(PROVINCE, self.root / "profiles")
        env = patch.dict(os.environ, PMOS_DATA=str(self.root / "production"))
        env.start()
        self.addCleanup(env.stop)
        navigator = SimpleNamespace(HeilongjiangNavigation=Navigator, same_route=lambda url, path, origin: url == origin + path,
                                    navigation_plan=lambda spec: {"dataset": spec.id})
        fixtures = patch.dict("sys.modules", {registration(PROVINCE).navigation_class.split(":")[0]: navigator})
        fixtures.start()
        self.addCleanup(fixtures.stop)
        native = patch("pmos.production_candidates.ComponentSampler", Native)
        native.start()
        self.addCleanup(native.stop)
        owners = patch("pmos.browser.observation._province_lock_directory", return_value=self.root / "owners")
        owners.start()
        self.addCleanup(owners.stop)
        self.instance = self.province.instance()
        source = self.root / "observation" / PROVINCE
        with province_owner(PROVINCE), observation_owner(source):
            evidence = source / "evidence"
            evidence.mkdir()
            (evidence / "menu_tree.json").write_text(json.dumps({"schema": "pmos-menu-tree/1", "province": PROVINCE}))
            (evidence / "observe.jsonl").write_text('{"event":"business_request","sequence":1}\n'
                '{"event":"business_response","sequence":1,"outcome":"finished"}\n')
        first_handoff(self.province, SimpleNamespace(sample_instance=source, account_alias="fixture-account",
            datasets="official", trial_date=DAY, budget=30, keepalive_dataset=None, keepalive_period=None, approval=APPROVAL),
            code_revision=lambda: ("b" * 40, "git"), record=lambda **_: None)
        self.instance.joinpath("state", ".worker.lock").touch()
        self.page = CandidatePage()
        self.cdp = CDPSession(self.page)
        self.driver = SimpleNamespace(stop=AsyncMock())
        self.attach = AsyncMock(side_effect=self.attach_page)
        self.record = Mock()

    def ledger(self):
        return Ledger(self.instance / "ledger.sqlite3")

    async def attach_page(self, province):
        self.assertIs(province, self.province)
        self.record.assert_called()
        with closing(self.ledger()) as ledger:
            receipt = ledger.db.execute("SELECT receipt_json FROM production_candidate_runs WHERE finished_at IS NULL").fetchone()
            self.assertEqual(json.loads(receipt[0])["approval"], APPROVAL)
        with self.assertRaisesRegex(ValueError, "province_browser_already_owned"), province_owner(PROVINCE):
            pass
        return self.driver, self.page

    async def run_candidate(self, names=("firstW", "secondW"), max_requests=4):
        return await run_candidates(self.province, list(names), max_requests, APPROVAL, attach=self.attach,
                                    stopped=asyncio.Event(), record=self.record, decoder=SimpleNamespace(decode=decode))

    def events(self, run):
        path = self.instance / "evidence/production_requests.jsonl"
        return [event for line in path.read_text().splitlines() if (event := json.loads(line))["run"] == run]

    async def test_total_limit_counts_document_dated_list_and_keeper_before_target(self):
        result = await self.run_candidate(max_requests=3)
        self.assertEqual((result["requests_reserved"], result["reason"], result["block"]), (3, LIMIT, None))
        self.assertEqual(self.page.calls, ["/entry", KEEPER, "/options"])
        self.assertEqual([item["outcome"] for item in result["items"]], ["not_sent"])
        charged = [e for e in self.events(result["run"]) if e["event"] == "candidate_request_reserved"]
        self.assertEqual([(e["request_number"], e["category"], e["path"]) for e in charged],
                         [(1, "static", "/entry"), (2, "background", KEEPER), (3, "business", "/options")])

    async def test_last_slot_can_save_a_target_without_changing_scope_or_daily_queue(self):
        with closing(self.ledger()) as ledger:
            scope = ledger.handoff()
            tasks = list(map(tuple, ledger.db.execute("SELECT * FROM tasks")))
        self.page.try_extra_background = True
        result = await self.run_candidate()
        self.assertEqual((result["requests_reserved"], result["reason"], result["block"]), (4, LIMIT, None))
        self.assertEqual(self.page.calls, ["/entry", KEEPER, "/options", "/first"])
        self.assertEqual(self.page.routes[-1][1].abort_calls, 1)
        item, = result["items"]
        self.assertEqual((item["outcome"], item["period"], item["summary"]["rows"]), ("success", DAY, 1))
        with closing(self.ledger()) as ledger:
            self.assertEqual(ledger.handoff(), scope)
            self.assertEqual(list(map(tuple, ledger.db.execute("SELECT * FROM tasks"))), tasks)
            row = ledger.last_attempt("candidate")
            self.assertEqual((row["id"], row["scope"], row["outcome"]), (item["attempt"], result["run"], "success"))
            receipt, digest, saved = ledger.db.execute(
                "SELECT receipt_json,receipt_sha256,result_json FROM production_candidate_runs").fetchone()
            self.assertEqual(json.loads(saved), result)
            self.assertEqual(hashlib.sha256(receipt.encode()).hexdigest(), result["receipt_sha256"])
            self.assertEqual(digest, item["original"]["receipt_sha256"])
            approval = json.loads(receipt)
            self.assertEqual([target["dataset"] for target in approval["targets"]], ["firstW", "secondW"])
            self.assertEqual([target["period"] for target in approval["targets"]], [DAY, DAY])
            self.assertEqual(approval["approval"], APPROVAL)
        root = self.instance / "candidates" / result["run"] / "original"
        self.assertEqual(hashlib.sha256((root / item["original"]["path"]).read_bytes()).hexdigest(), item["original"]["sha256"])
        self.assertEqual(json.loads((root / "manifest.jsonl").read_text()), item["original"])
        self.assertFalse((self.instance / "original").exists())
        self.driver.stop.assert_awaited_once()

    async def test_exact_day_is_required_on_the_wire(self):
        self.page.wire_date = "2026-10-30"
        result = await self.run_candidate()
        self.assertEqual(self.page.calls, ["/entry", KEEPER, "/options"])
        self.assertEqual(result["reason"], "sampling_request_outside_scope")
        self.assertIsNone(result["items"][0]["original"])

    async def test_only_the_named_candidates_are_executed_and_a_sent_identity_is_not_replayed(self):
        result = await self.run_candidate(names=("secondW",))
        self.assertEqual(self.page.calls, ["/entry", KEEPER, "/options", "/second"])
        self.assertEqual(result["items"][0]["outcome"], "success")
        second = await self.run_candidate(names=("secondW",))
        self.assertEqual(second["requests_reserved"], 0)
        self.assertEqual(second["items"], [{"dataset": "secondW", "period": DAY, "outcome": "already_consumed",
                                            "attempt": result["items"][0]["attempt"]}])

    async def test_regular_or_multi_day_specs_refuse_before_attach(self):
        spec = self.province.datasets()["unlistedW"]
        spec.period["end"] = "today"
        spec.save()
        for names, reason in ((("firstW", "official"), "requires_unscoped_json_component"),
                              (("unlistedW",), "requires_one_fixed_day")):
            with self.subTest(names=names), self.assertRaisesRegex(ValueError, reason):
                await self.run_candidate(names=names)
        self.attach.assert_not_awaited()
        self.record.assert_not_called()

    async def test_rejects_when_either_owner_or_worker_is_active(self):
        with province_owner(PROVINCE), self.assertRaisesRegex(ValueError, "province_browser_already_owned"):
            await self.run_candidate()
        engine = Engine(self.province, None)
        self.addCleanup(engine.release)
        engine.acquire()
        with self.assertRaisesRegex(ValueError, "production_instance_worker_owned"):
            await self.run_candidate()
        self.attach.assert_not_awaited()
        self.record.assert_not_called()

    async def test_429_on_last_request_persists_the_production_block(self):
        self.page.status = 429
        result = await self.run_candidate()
        self.assertEqual(self.page.calls, ["/entry", KEEPER, "/options", "/first"])
        self.assertEqual((result["requests_reserved"], result["reason"], result["block"]["http_status"]),
                         (4, "observation_http_429", 429))
        with closing(self.ledger()) as ledger:
            attempt = ledger.last_attempt("candidate")
            self.assertEqual((attempt["outcome"], attempt["http_status"]), ("failed", 429))
        with self.assertRaisesRegex(ValueError, "observation_block_requires_human_review"):
            await self.run_candidate()
        self.attach.assert_awaited_once()

    async def test_429_on_last_background_request_takes_precedence_over_the_budget(self):
        self.page.keeper_status = 429
        result = await self.run_candidate(max_requests=2)
        self.assertEqual(self.page.calls, ["/entry", KEEPER])
        self.assertEqual((result["requests_reserved"], result["reason"], result["block"]["http_status"]),
                         (2, "observation_http_429", 429))

    def inspection_fixture(self):
        existing = self.province.datasets()["official"]
        specs = self.province.datasets_dir
        directory = {**existing.source, "decoder_contract": {**existing.source["decoder_contract"], "profile": "directory"}}
        for name in ("HL236", "HL081", "HL082", "HL083", "HL090"):
            path = INDEPENDENT_DIRECTORY if name == "HL083" else DISCLOSURE_TARGET
            replace(existing, id=name, period={"kind": "snapshot"},
                    source=directory, status="sampled" if name == "HL090" else "enabled",
                    request={**existing.request, "path": path}).save(specs / (name + ".json"))
        replace(existing, id="HL016", period={"kind": "snapshot"}).save(specs / "HL016.json")
        replace(existing, id="HL073", period={"kind": "snapshot"}, source=directory,
                request={**existing.request, "path": PORTAL_DIRECTORY, "frame": "/report/#/temporary"}).save(specs / "HL073.json")
        scripts = self.province.directory / "scripts"
        scripts.mkdir()
        (scripts / "heilongjiang_inspect_directory.js").write_text("() => async () => null")
        self.page = InspectPage()
        self.cdp = self.page.cdp = InspectCDP(self.page)
        def navigation_plan(spec):
            disclosure = spec.id != "HL073"
            return {"dataset": spec.id, "path": ["disclosure" if disclosure else "portal", spec.id], "disclosure": disclosure,
                    "entry": spec.request["frame"] if disclosure else "/#/dashboard",
                    "menu_sha256": hashlib.sha256(spec.id.encode()).hexdigest(),
                    "binding": {"component": "Fixture" if disclosure else None, "documentPath": "/", "route": "/home",
                                "queryText": "查 询"}}

        navigator = SimpleNamespace(HeilongjiangNavigation=InspectNavigator, navigation_plan=navigation_plan,
                                    same_route=lambda url, path, origin: url == origin + path)
        modules = patch.dict("sys.modules", {registration(PROVINCE).navigation_class.split(":")[0]: navigator})
        modules.start()
        self.addCleanup(modules.stop)
        for script in ("DISCLOSURE_TREE_JS", "TREE_JS"):
            if not hasattr(inspection, script):
                probe = patch.object(inspection, script, "() => null /* PMOS_DISCLOSURE_TREE */", create=True)
                probe.start()
                self.addCleanup(probe.stop)
        self.cdp.on_forward = self.assert_request_reserved

    def assert_request_reserved(self, seq):
        with closing(self.ledger()) as ledger:
            row = ledger.db.execute("SELECT outcome,request_number FROM production_candidate_navigation_requests "
                                    "WHERE sequence=? AND run IN (SELECT run FROM production_candidate_runs "
                                    "WHERE finished_at IS NULL)", (int(seq),)).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row["outcome"], "reserved")
            self.assertIsNotNone(row["request_number"])

    async def run_inspection(self, names=("HL236", "HL081", "HL082"), max_requests=60, *, require_ready_portal=False,
                             attachment_rows=None):
        return await run_candidates(self.province, list(names), max_requests, APPROVAL, attach=self.attach,
                                    stopped=asyncio.Event(), record=self.record, inspect_navigation=True,
                                    require_ready_portal=require_ready_portal, attachment_rows=attachment_rows)

    def attachment_fixture(self):
        self.inspection_fixture()
        spec = self.province.datasets()["HL236"]
        spec.request["path"] = "/fixture-hl236-directory"
        spec.request["pagination"] = {"page": "args.1", "records": "data.list"}
        spec.source["decoder_contract"]["directory_ownership"] = {
            "request_field": "data.menuId", "request_sha256": hashlib.sha256(canonical(WIRE_MENU)).hexdigest(),
            "response": {"row_field": "infoCode", "column_sha256": hashlib.sha256(canonical(RAW_COLUMN)).hexdigest()},
        }
        spec.source["attachment_metadata_contract"] = {"attachments": {"path": "attachment", "id": "id"}}
        spec.save(self.province.datasets_dir / "HL236.json")
        menu = hashlib.sha256(b"HL236").hexdigest()
        self.page.menu_matches[menu] = True
        return spec, menu

    async def test_attachment_inspection_reserves_one_target_at_cap_and_keeps_download_unsent(self):
        spec, _ = self.attachment_fixture()
        self.page.url = self.province.origin + "/another-page"
        target = spec.request["path"]
        payload = json.dumps({"status": 0, "data": {"list": [{"infoCode": RAW_COLUMN, "title": "合成"}]}},
                             ensure_ascii=False).encode()
        query = {"method": "POST", "resource": "XHR", "post": canonical({"data": {"menuId": WIRE_MENU}}), "body": payload}
        self.page.leaf_requests = [(("/style.css",), {"resource": "Stylesheet"}), ((target,), query), ((target,), query),
                                   ((ATTACHMENT_PATH + "?fileId=" + RAW_COLUMN,), {"resource": "Document"}),
                                   (("/over",), {"resource": "Image"})]
        control = {"element_type": "a", "anchor_has_href": True, "same_origin": True, "path": ATTACHMENT_PATH,
                   "query_names": ["fileId"], "data_attributes": [], "target_blank": False, "vue_method": False,
                   "target": None, "download": False, "has_click_handler": False, "href_kind": "http", "pdf_path": False,
                   "expected_behavior": "navigation",
                   "query_id_matches": {"fileId": True}, "data_id_matches": {}, "path_id_matches": False}
        rows = [{"row": 2, "status": "inspected", "controls": [control]}]
        self.page.read_overrides["attachments"] = rows

        def formal_counts():
            with closing(self.ledger()) as ledger:
                return tuple(ledger.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                             for table in ("tasks", "attempts", "attempt_identities", "production_requests"))

        counts = formal_counts()
        result = await self.run_inspection(names=(spec.id,), max_requests=3, attachment_rows=[2])
        self.assertEqual(formal_counts(), counts)
        item, = result["items"]
        self.assertEqual(item["attachment_controls"], {"status": "inspected", "rows": rows})
        self.assertEqual((result["targets_sent"], result["requests_reserved"], result["reason"], result["block"]),
                         (1, 3, LIMIT, None))
        self.assertEqual([(req["category"], req["request_number"], req["reason"]) for req in result["requests"]],
                         [("entry", 1, None), ("static", 2, None), ("target", 3, None),
                          ("target", None, "candidate_attachment_query_limit"),
                          ("attachment", None, "candidate_navigation_attachment_not_sent"), ("static", None, LIMIT)])
        self.assertEqual(self.cdp.refused, [target, ATTACHMENT_PATH + "?fileId=" + RAW_COLUMN, "/over"])
        proof = item["attachment_query"]
        self.assertEqual((proof["sequence"], proof["request_matches"], proof["response_matches"], proof["http_status"]),
                         (3, True, True, 200))
        self.assertEqual(self.page.attachment_clicks, [])
        original = self.instance / proof["original"]
        self.assertEqual(original.name, hashlib.sha256(payload).hexdigest())
        self.assertEqual(original.read_bytes(), payload)
        args, = self.page.attachment_reads
        self.assertEqual(args["expectedMount"], item["stable"]["mount_generation"])
        self.assertEqual(args["attachmentPlan"]["positions"], [2])
        with closing(self.ledger()) as ledger:
            receipt, saved = ledger.db.execute("SELECT receipt_json,result_json FROM production_candidate_runs").fetchone()
            self.assertEqual(json.loads(receipt)["targets"][0]["attachment_rows"], [2])
            self.assertEqual(json.loads(receipt)["targets"][0]["attachment_query"], {"method": "POST", "path": target, "limit": 1})
            self.assertNotIn(RAW_COLUMN, saved)
            self.assertNotIn(WIRE_MENU, saved)
            self.assertIsNone(ledger.last_attempt("candidate"))

    async def test_attachment_inspection_refuses_wrong_request_column_before_send(self):
        spec, _ = self.attachment_fixture()
        self.page.leaf_requests = [((spec.request["path"],), {"method": "POST", "resource": "XHR",
                                                              "post": {"data": {"menuId": "other-menu"}}})]
        result = await self.run_inspection(names=(spec.id,), attachment_rows=[0])
        item, = result["items"]
        request, = result["requests"]
        reason = "candidate_attachment_query_request_column_mismatch"
        self.assertEqual((result["targets_sent"], result["requests_reserved"], result["block"]), (0, 0, None))
        self.assertEqual((request["outcome"], request["request_number"], request["reason"]), ("not_sent", None, reason))
        self.assertEqual(item["attachment_query"], {"sequence": request["sequence"], "request_matches": False,
                                                    "response_matches": None, "reason": reason})
        self.assertEqual(item["attachment_controls"], {"status": "query_unverified", "rows": []})
        self.assertEqual(self.page.attachment_reads, [])
        self.assertEqual(self.page.attachment_clicks, [])

    async def test_attachment_inspection_cannot_prove_a_duplicate_request_column(self):
        spec, _ = self.attachment_fixture()
        body = b'{"data":{"menuId":"wrong","menuId":' + canonical(WIRE_MENU) + b'}}'
        self.page.leaf_requests = [((spec.request["path"],), {"method": "POST", "resource": "XHR", "post": body})]
        result = await self.run_inspection(names=(spec.id,), attachment_rows=[0])
        item, = result["items"]
        request, = result["requests"]
        self.assertEqual((result["targets_sent"], request["request_number"], request["reason"]),
                         (0, None, "candidate_attachment_query_request_body_unavailable"))
        self.assertEqual(item["attachment_controls"]["status"], "query_unverified")
        self.assertEqual(self.page.attachment_reads, [])

    async def test_attachment_inspection_retains_wrong_response_but_never_reads_controls(self):
        spec, _ = self.attachment_fixture()
        body = {"status": 0, "data": {"list": [{"infoCode": RAW_COLUMN}, {"infoCode": "other-column"}]}}
        self.page.click_requests = [((spec.request["path"],), {"method": "POST", "resource": "Fetch", "body": body,
                                                               "post": {"data": {"menuId": WIRE_MENU}}})]
        result = await self.run_inspection(names=(spec.id,), attachment_rows=[0])
        item, = result["items"]
        request, = result["requests"]
        reason = "candidate_attachment_query_response_column_mismatch"
        self.assertEqual((result["targets_sent"], result["requests_reserved"], result["block"]), (1, 1, None))
        self.assertEqual((request["stage"], request["outcome"], request["reason"]), (ATTACHMENT_CLICK, "finished", reason))
        proof = item["attachment_query"]
        self.assertEqual((proof["click"], proof["request_matches"], proof["response_matches"], proof["reason"]),
                         ("clicked", True, False, reason))
        self.assertEqual((self.instance / proof["original"]).read_bytes(), json.dumps(body).encode())
        self.assertEqual(item["attachment_controls"], {"status": "query_unverified", "rows": []})
        self.assertEqual(self.page.attachment_reads, [])

    async def test_attachment_click_without_a_request_ends_without_retry(self):
        spec, _ = self.attachment_fixture()
        self.province.policy = replace(self.province.policy, request_timeout_seconds=0.8)
        result = await self.run_inspection(names=(spec.id,), attachment_rows=[0])
        item, = result["items"]
        self.assertEqual((result["targets_sent"], result["requests_reserved"], result["block"]), (0, 0, None))
        self.assertEqual(item["attachment_query"], {"sequence": None, "request_matches": None, "response_matches": None,
                         "click": "clicked", "reason": "candidate_attachment_query_click_no_request"})
        self.assertEqual(item["attachment_controls"], {"status": "query_unverified", "rows": []})
        self.assertEqual(len(self.page.attachment_clicks), 1)

    async def test_attachment_click_refuses_an_unmatched_request_and_does_not_take_a_second(self):
        spec, _ = self.attachment_fixture()
        query = {"method": "POST", "resource": "XHR", "post": {"data": {"menuId": WIRE_MENU}}}
        self.page.click_requests = [(("/different-endpoint",), query), ((spec.request["path"],), query)]
        result = await self.run_inspection(names=(spec.id,), attachment_rows=[0])
        item, = result["items"]
        reason = "candidate_attachment_query_request_mismatch"
        self.assertEqual((result["targets_sent"], result["requests_reserved"], result["block"]), (0, 0, None))
        self.assertEqual([(request["stage"], request["request_number"], request["reason"]) for request in result["requests"]],
                         [(ATTACHMENT_CLICK, None, reason), (ATTACHMENT_CLICK, None, "candidate_attachment_query_limit")])
        self.assertEqual((item["attachment_query"]["click"], item["attachment_query"]["reason"],
                          item["attachment_query"]["request_matches"]), ("clicked", reason, False))
        self.assertEqual(len(self.page.attachment_clicks), 1)
        self.assertEqual(self.page.attachment_reads, [])

    async def test_attachment_inspection_does_not_admit_a_shared_endpoint(self):
        spec, _ = self.attachment_fixture()
        donor = self.province.datasets()["HL081"]
        donor.request["path"] = DISCLOSURE_TARGET
        spec.request["path"] = donor.request["path"]
        del spec.source["decoder_contract"]["directory_ownership"]
        spec.save()
        donor.save()
        with self.assertRaisesRegex(ValueError, "candidate_attachment_controls_reviewed_parent_required:HL236"):
            await self.run_inspection(names=(spec.id,), attachment_rows=[0])
        self.attach.assert_not_awaited()
        self.page.leaf_requests = [((spec.request["path"],), {"method": "POST", "resource": "XHR"})]
        result = await self.run_inspection(names=(spec.id,))
        self.assertEqual((result["targets_sent"], result["requests_reserved"]), (0, 0))
        self.assertEqual(self.cdp.refused, [spec.request["path"]])

    async def test_attachment_inspection_rejects_unbound_target_variants(self):
        spec, _ = self.attachment_fixture()
        path = spec.request["path"]
        query = {"method": "POST", "resource": "XHR", "post": {"data": {"menuId": WIRE_MENU}}}
        self.page.leaf_requests = [((path,), {**query, "frame": "child"}),
                                   ((path,), {**query, "method": "GET"}),
                                   ((path,), {**query, "redirected": "parent"}),
                                   ((path + "?q=wrong",), query), ((path + "/",), query), ((DISCLOSURE_TARGET,), query)]
        result = await self.run_inspection(names=(spec.id,), attachment_rows=[0])
        self.assertEqual((result["targets_sent"], result["requests_reserved"]), (0, 0))
        self.assertEqual([req["reason"] for req in result["requests"]],
                         ["candidate_attachment_query_frame_unproven"] + ["candidate_navigation_target_not_sent"] * 5)
        self.assertEqual(self.page.attachment_reads, [])

    async def test_attachment_inspection_refuses_the_follow_up_to_its_native_target(self):
        spec, _ = self.attachment_fixture()
        self.page.leaf_requests = [((spec.request["path"],), {"method": "POST", "resource": "XHR",
                                    "post": {"data": {"menuId": WIRE_MENU}}, "status": 307, "headers": {"location": "/next"}})]
        result = await self.run_inspection(names=(spec.id,), attachment_rows=[0])
        target, follow_up = result["requests"]
        reason = "candidate_attachment_query_redirect_refused"
        self.assertEqual((result["targets_sent"], result["requests_reserved"], result["block"]), (1, 1, None))
        self.assertEqual((target["http_status"], target["reason"]), (307, reason))
        self.assertEqual((follow_up["path"], follow_up["outcome"], follow_up["request_number"], follow_up["reason"]),
                         ("/next", "not_sent", None, reason))
        self.assertEqual(result["items"][0]["attachment_query"]["response_matches"], False)
        self.assertEqual(self.page.attachment_reads, [])

    async def test_attachment_inspection_preserves_http_protection_on_the_last_route(self):
        spec, _ = self.attachment_fixture()
        self.page.leaf_requests = [((spec.request["path"],), {"method": "POST", "resource": "XHR",
                                                              "post": {"data": {"menuId": WIRE_MENU}}, "status": 429})]
        result = await self.run_inspection(names=(spec.id,), max_requests=1, attachment_rows=[0])
        self.assertEqual((result["targets_sent"], result["requests_reserved"], result["reason"], result["block"]["http_status"]),
                         (1, 1, "observation_http_429", 429))
        self.assertEqual(result["items"][0]["attachment_query"]["response_matches"], False)
        self.assertEqual(self.page.attachment_reads, [])

    async def test_attachment_inspection_requires_registered_dataset_and_bound_view(self):
        spec, menu = self.attachment_fixture()
        for names, rows, reason in ((("HL081",), [0], "dataset_not_registered"),
                                    ((spec.id, "HL081"), [0], "dataset_not_registered"),
                                    ((spec.id,), [0, 0], "rows_invalid")):
            with self.assertRaisesRegex(ValueError, reason):
                await self.run_inspection(names=names, attachment_rows=rows)
        self.assertEqual(self.cdp.approved, [])
        self.page.menu_matches[menu] = False
        result = await self.run_inspection(names=(spec.id,), attachment_rows=[0])
        self.assertEqual(result["items"][0]["attachment_controls"], {"status": "view_unconfirmed", "rows": []})
        self.assertEqual(self.page.attachment_reads, [])

    @unittest.skipUnless(shutil.which("node"), "offline DOM fixture requires Node")
    def test_attachment_dom_reads_neither_clicks_nor_downloads_and_omits_values(self):
        probe = """() => async () => ({generation: 'b'.repeat(32), menu_matches: true, fields: []})"""
        fixture = Path(__file__).with_name("navigation_attachment_controls_dom.cjs")
        js = inspection_expression(probe, attachments=True)
        completed = subprocess.run(["node", str(fixture)], input=json.dumps(js), capture_output=True, text=True, timeout=10)
        self.assertEqual(completed.returncode, 0, completed.stderr)

    async def test_inspection_suppresses_all_known_directory_targets_and_writes_digest_receipt(self):
        self.inspection_fixture()
        get_data = DISCLOSURE_TARGET.removesuffix("Jykstzgk")
        self.page.leaf_requests = [((get_data + "?query=" + RAW_COLUMN,), {"method": "POST", "resource": "XHR"}),
                                   ((DISCLOSURE_TARGET,), {"method": "POST", "resource": "XHR"}),
                                   (("/style.css",), {"resource": "Stylesheet"})]
        result = await self.run_inspection()
        self.assertIsNone(result["reason"])
        self.assertEqual(self.page.menus, ["HL236", "HL081", "HL082"])
        self.assertEqual((result["targets_sent"], result["requests_reserved"]), (0, 3))
        self.assertEqual(self.cdp.refused, [get_data + "?query=" + RAW_COLUMN, DISCLOSURE_TARGET] * 3)
        requests = result["requests"]
        self.assertEqual([row["outcome"] for row in requests[:3]], ["not_sent", "not_sent", "response_headers"])
        self.assertEqual([row["path"] for row in requests[:3]], [get_data, DISCLOSURE_TARGET, "/style.css"])
        self.assertIsNone(requests[0]["request_number"])
        self.assertEqual([item["same"] for item in result["items"]], [True] * 3)
        self.assertEqual(result["stable_fields_HL081_vs_HL082"], {"$data.menuId": True})
        with closing(self.ledger()) as ledger:
            receipt, saved = ledger.db.execute("SELECT receipt_json,result_json FROM production_candidate_runs").fetchone()
            self.assertEqual(json.loads(receipt)["mode"], "inspect_navigation")
            self.assertEqual(json.loads(saved), result)
            self.assertNotIn(RAW_COLUMN, saved)
            self.assertIsNone(ledger.last_attempt("candidate"))
        self.assertFalse((self.instance / "candidates").exists())

    async def test_inspection_hard_cap_refuses_61st_request_and_next_menu(self):
        self.inspection_fixture()
        self.page.leaf_requests = [((f"/asset-{i}",), {}) for i in range(1, 60)]
        self.page.leaf_requests.append((("/asset-60",), {"queued": ("/asset-61",)}))
        result = await self.run_inspection()
        self.assertEqual((result["reason"], result["block"], result["requests_reserved"]), (LIMIT, None, 60))
        self.assertEqual(self.cdp.approved, [str(i) for i in range(1, 61)])
        self.assertEqual(self.cdp.refused, ["/asset-61"])
        self.assertEqual(self.page.menus, ["HL236"])
        last = result["requests"][-1]
        self.assertEqual((last["sequence"], last["outcome"], last["request_number"]), (61, "not_sent", None))

    async def test_inspection_accepts_150_counts_request_121_and_refuses_151(self):
        self.inspection_fixture()
        self.page.leaf_requests = [((f"/asset-{i}",), {}) for i in range(1, 150)]
        self.page.leaf_requests.append((("/asset-150",), {"queued": ("/asset-151",)}))
        result = await self.run_inspection(max_requests=150)
        self.assertEqual((result["reason"], result["block"], result["requests_reserved"]), (LIMIT, None, 150))
        self.assertEqual(self.cdp.approved, [str(i) for i in range(1, 151)])
        self.assertEqual(self.cdp.refused, ["/asset-151"])
        self.assertEqual(self.page.menus, ["HL236"])
        self.assertEqual([(row["path"], row["request_number"]) for row in result["requests"]],
                         [(f"/asset-{i}", i) for i in range(1, 151)] + [("/asset-151", None)])

    async def test_inspection_requires_existing_ready_portal_and_all_selected_menus(self):
        self.inspection_fixture()
        full_tree = {"menus": [{"path": ["disclosure", name], "id": name} for name in ("HL236", "HL081", "HL082")]}
        for url, tree in (("https://other.invalid/#/home", full_tree),
                          ("https://example.invalid/#/dashboard", full_tree),
                          ("https://example.invalid/#/home", {"menus": []}),
                          ("https://example.invalid/#/home", {"menus": full_tree["menus"][:-1]}),
                          ("https://example.invalid/#/home", {"menus": [{**menu, "id": "other"} for menu in full_tree["menus"]]}),
                          ("https://example.invalid/#/home", {"menus": full_tree["menus"] + full_tree["menus"][:1]})):
            with self.subTest(url=url, tree=tree):
                self.page.url, self.page.disclosure_tree = url, tree
                result = await self.run_inspection(require_ready_portal=True)
                self.assertEqual((result["reason"], result["block"], result["requests_reserved"]),
                                 (PORTAL_NOT_READY, None, 0))
                self.assertEqual(result["targets_sent"], 0)
                self.assertEqual(result["requests"], [])
                self.assertEqual([item["outcome"] for item in result["items"]], ["not_entered"] * 3)
        self.assertEqual(self.cdp.calls, [])
        self.assertEqual(self.page.menus, [])

    async def test_inspection_reports_missing_site_page_as_not_ready(self):
        self.inspection_fixture()
        self.attach.side_effect = AttachError("site_page_missing")
        result = await self.run_inspection(require_ready_portal=True)
        self.assertEqual((result["reason"], result["requests_reserved"], result["requests"]), (PORTAL_NOT_READY, 0, []))
        self.assertEqual(self.cdp.calls, [])

    async def test_inspection_reuses_ready_portal_under_existing_gate(self):
        self.inspection_fixture()
        self.page.disclosure_tree = {"menus": [{"path": ["disclosure", "HL236"], "id": "HL236"}]}
        self.page.leaf_requests = [((DISCLOSURE_TARGET,), {"method": "POST", "resource": "XHR"}), (("/style.css",), {})]
        result = await self.run_inspection(names=("HL236",), max_requests=150, require_ready_portal=True)
        self.assertEqual((result["reason"], result["targets_sent"], result["requests_reserved"]), (None, 0, 1))
        self.assertEqual(self.page.menus, ["HL236"])
        self.assertEqual(result["items"][0]["outcome"], "inspected")
        self.assertEqual([(row["path"], row["stage"], row["request_number"]) for row in result["requests"]],
                         [(DISCLOSURE_TARGET, "leaf", None), ("/style.css", "leaf", 1)])
        with closing(self.ledger()) as ledger:
            receipt = ledger.db.execute("SELECT receipt_json FROM production_candidate_runs").fetchone()[0]
            self.assertIs(json.loads(receipt)["require_ready_portal"], True)

    async def test_inspection_refuses_entry_fallback_after_ready_portal_changes(self):
        self.inspection_fixture()
        self.page.disclosure_tree = {"menus": [{"path": ["disclosure", "HL236"], "id": "HL236"}]}
        send = self.cdp.send

        async def change_page_during_arm(method, params=None):
            if method == "Fetch.enable":
                self.page.url = "https://example.invalid/#/dashboard"
            await send(method, params)

        with patch.object(self.cdp, "send", side_effect=change_page_during_arm):
            result = await self.run_inspection(names=("HL236",), require_ready_portal=True)
        self.assertEqual((result["reason"], result["block"], result["requests_reserved"]), (PORTAL_NOT_READY, None, 0))
        self.assertEqual(self.cdp.events, {})
        self.assertEqual(self.page.menus, [])

        result = await self.run_inspection(names=("HL236",))
        self.assertEqual((result["reason"], result["requests_reserved"], result["items"][0]["outcome"]), (None, 1, "inspected"))
        self.assertEqual([(row["path"], row["stage"]) for row in result["requests"]], [("/entry", "entry")])

    async def test_inspection_counts_redirected_request_and_stops_login_redirect(self):
        self.inspection_fixture()
        self.page.leaf_requests = [(("/entry",), {"resource": "Document", "status": 302, "headers": {"Location": "/config"}}),
            (("/config",), {"resource": "XHR", "redirected": "1", "headers": {"Content-Type": "application/json"}}),
            (("/asset",), {"status": 302, "headers": {"Location": "/login"}})]
        result = await self.run_inspection()
        self.assertEqual(result["requests_reserved"], 3)
        self.assertEqual(self.page.menus, ["HL236"])
        self.assertEqual(result["reason"], "observation_login_route")
        self.assertEqual(result["block"]["category"], "auth")
        self.assertEqual([(row["request_number"], row["path"], row["redirected"]) for row in result["requests"]],
                         [(1, "/entry", 0), (2, "/config", 1), (3, "/asset", 0), (None, "/login", 1)])

    async def test_inspection_refuses_redirect_follow_up_when_parent_uses_last_slot(self):
        self.inspection_fixture()
        self.page.leaf_requests = [(("/entry",), {"status": 302, "headers": {"Location": "/over"}})]
        result = await self.run_inspection(max_requests=1)
        self.assertEqual((result["reason"], result["block"], result["requests_reserved"]), (LIMIT, None, 1))
        self.assertEqual(self.page.menus, ["HL236"])
        self.assertEqual([(row["request_number"], row["path"], row["outcome"]) for row in result["requests"]],
                         [(1, "/entry", "stopped"), (None, "/over", "not_sent")])

    async def test_inspection_protection_on_last_slot_overrides_budget(self):
        self.inspection_fixture()
        self.page.leaf_requests = [((KEEPER,), {"method": "POST", "status": 429, "resource": "XHR"})]
        result = await self.run_inspection(max_requests=1)
        self.assertEqual((result["reason"], result["block"]["http_status"]), ("observation_http_429", 429))
        self.assertEqual(self.page.menus, ["HL236"])
        self.assertEqual(result["requests"][0]["outcome"], "stopped")

    async def test_inspection_rejects_previous_mount_even_if_menu_id_changes(self):
        self.inspection_fixture()
        self.page.reuse_mount = True
        self.page.menu_values = {
            hashlib.sha256("HL236".encode()).hexdigest(): RAW_COLUMN,
            hashlib.sha256("HL081".encode()).hexdigest(): "reused-menu-value",
            hashlib.sha256("HL082".encode()).hexdigest(): RAW_COLUMN,
        }
        self.page.menu_matches = {
            hashlib.sha256("HL081".encode()).hexdigest(): True,
            hashlib.sha256("HL082".encode()).hexdigest(): False,
        }
        result = await self.run_inspection()
        self.assertEqual([item["outcome"] for item in result["items"]],
                         ["inspected", "inspected_reused", "mount_reused_menu_unconfirmed"])
        self.assertEqual([item["reason"] for item in result["items"]],
                         [None, "candidate_navigation_mount_reused", "candidate_navigation_mount_reused"])
        self.assertEqual([item["mount_reused"] for item in result["items"]], [False, True, True])
        self.assertEqual(result["items"][1]["changed_paths"], ["$data.menuId"])
        self.assertEqual(result["items"][2]["changed_paths"], ["$data.menuId"])
        self.assertEqual([item["ownership_eligible"] for item in result["items"]], [None, False, False])
        self.assertEqual(self.page.first_read_before_selection, 0)
        self.assertNotIn("reused-menu-value", json.dumps(result))

    async def test_inspection_reused_component_without_identity_confirmation_stays_unconfirmed(self):
        self.inspection_fixture()
        self.page.reuse_mount = True
        self.page.menu_matches[hashlib.sha256("HL081".encode()).hexdigest()] = False
        result = await self.run_inspection(names=("HL236", "HL081"))
        item, = result["items"][1:]
        self.assertEqual((item["outcome"], item["reason"], item["mount_reused"], item["changed_paths"]),
                         ("mount_reused_menu_unconfirmed", "candidate_navigation_mount_reused", True, []))
        self.assertIs(item["ownership_eligible"], False)

    async def test_inspection_rejects_field_with_raw_value_without_retaining_it(self):
        self.inspection_fixture()
        self.page.raw_field = True
        result = await self.run_inspection()
        self.assertEqual(result["reason"], "candidate_navigation_inspection_read_invalid")
        self.assertEqual(result["items"][0]["phase"], "first")
        self.assertIsNone(result["items"][0]["first"])
        self.assertNotIn(RAW_COLUMN, json.dumps(result))

    async def test_inspection_distinguishes_navigation_frame_and_component_failures(self):
        self.inspection_fixture()
        self.page.read_overrides["component"] = False
        for navigator_code, expected in (("heilongjiang_menu_open_failed", "candidate_navigation_menu_not_ready"),
                                         ("heilongjiang_report_frame_not_ready", "candidate_navigation_frame_not_unique"),
                                         ("heilongjiang_report_selection_not_ready", "candidate_navigation_component_not_unique")):
            with self.subTest(navigator_code=navigator_code), patch.object(
                    InspectNavigator, "ensure_frame", side_effect=Fault(navigator_code, "local", unsent=True)):
                result = await self.run_inspection(names=("HL236",))
            item, = result["items"]
            self.assertEqual((item["phase"], item["reason"], result["reason"], result["block"]),
                             ("navigation", expected, expected, None))

    async def test_inspection_sanitizes_raw_exceptions_by_read_phase(self):
        self.inspection_fixture()
        error = RuntimeError(RAW_COLUMN)
        for phase in ("first", "stable"):
            with self.subTest(phase=phase):
                self.page.read_overrides = {phase: error}
                result = await self.run_inspection(names=("HL236",))
                item, = result["items"]
                self.assertEqual((item["phase"], item["reason"], result["reason"]),
                                 (phase, f"candidate_navigation_{phase}_read_failed", f"candidate_navigation_{phase}_read_failed"))
                self.assertEqual(item["first"] is not None, phase == "stable")
                self.assertIsNone(item["stable"])
        with closing(self.ledger()) as ledger:
            for row in ledger.db.execute("SELECT result_json FROM production_candidate_runs"):
                self.assertNotIn(RAW_COLUMN, row[0])

    async def test_inspection_waits_for_stable_read_and_reports_persistent_loading(self):
        self.inspection_fixture()
        self.province.policy = replace(self.province.policy, request_timeout_seconds=0.8)
        stable_probes = 0
        evaluate = self.page.evaluate

        async def busy_once(script, argument=None):
            nonlocal stable_probes
            if argument and argument.get("phase") == "stable":
                stable_probes += 1
                if stable_probes == 1:
                    return "not_settled"
            return await evaluate(script, argument)

        with patch.object(self.page, "evaluate", side_effect=busy_once):
            result = await self.run_inspection(names=("HL236",))
        self.assertEqual((result["items"][0]["outcome"], stable_probes), ("inspected", 2))

        self.page.read_overrides["stable"] = "not_settled"
        result = await self.run_inspection(names=("HL236",))
        item, = result["items"]
        self.assertEqual((item["phase"], item["reason"], result["block"]),
                         ("stable", "candidate_navigation_stable_read_timeout", None))
        self.assertIsNotNone(item["first"])
        self.assertIsNone(item["stable"])

    async def test_inspection_never_uses_a_stable_read_from_a_different_mount(self):
        self.inspection_fixture()
        self.page.read_overrides["stable"] = {"mount_generation": "b" * 32, "at_ms": self.page.at_ms + 100, "fields": []}
        result = await self.run_inspection(names=("HL236",))
        item, = result["items"]
        self.assertEqual((item["phase"], item["reason"], item["outcome"]),
                         ("stable", "candidate_navigation_mount_changed", "reads_not_from_same_mount"))
        self.assertIsNotNone(item["first"])
        self.assertIsNone(item["stable"])

    async def test_inspection_refuses_running_worker_and_unreviewed_menu_before_attach(self):
        self.inspection_fixture()
        with province_owner(PROVINCE), self.assertRaisesRegex(ValueError, "province_browser_already_owned"):
            await self.run_inspection()
        engine = Engine(self.province, None)
        self.addCleanup(engine.release)
        engine.acquire()
        with self.assertRaisesRegex(ValueError, "production_instance_worker_owned"):
            await self.run_inspection()
        engine.release()
        with self.assertRaisesRegex(ValueError, "dataset_not_registered"):
            await self.run_inspection(names=("firstW",))
        with self.assertRaisesRegex(ValueError, "^candidate_navigation_budget_above_150$"):
            await self.run_inspection(max_requests=151, require_ready_portal=True)
        self.attach.assert_not_awaited()
        self.record.assert_not_called()

    async def test_inspection_uses_enabled_directory_snapshot_specs_in_requested_order(self):
        self.inspection_fixture()
        for names in (("HL081", "HL090"), ("HL081", "HL016")):
            with self.assertRaisesRegex(ValueError, "candidate_navigation_dataset_not_registered:" + names[-1]):
                await self.run_inspection(names=names)
        self.attach.assert_not_awaited()
        self.page.leaf_requests = [((path,), {"method": "POST", "resource": "XHR"})
                                   for path in (INDEPENDENT_DIRECTORY, DISCLOSURE_TARGET)]
        names = ("HL083", "HL082", "HL081")
        result = await self.run_inspection(names=names, max_requests=150)
        self.assertIsNone(result["reason"])
        self.assertEqual(self.page.menus, list(names))
        self.assertEqual(self.cdp.refused, [INDEPENDENT_DIRECTORY, DISCLOSURE_TARGET] * 3)
        self.assertEqual((result["targets_sent"], result["requests_reserved"]), (0, 0))

    async def test_inspection_covers_portal_directory_without_shared_component(self):
        self.inspection_fixture()
        self.page.leaf_requests = [((PORTAL_DIRECTORY,), {"method": "POST", "resource": "XHR"})]
        result = await self.run_inspection(names=("HL081", "HL073", "HL083"), max_requests=150)
        self.assertIsNone(result["reason"])
        self.assertEqual(self.page.menus, ["HL081", "HL073", "HL083"])
        self.assertEqual(self.cdp.refused, [PORTAL_DIRECTORY] * 3)
        standalone = result["items"][1]
        self.assertEqual((standalone["outcome"], standalone["first"], standalone["stable"], standalone["ownership_eligible"]),
                         ("navigation_confirmed", None, None, False))

    async def test_inspection_ready_portal_checks_portal_directory_tree(self):
        self.inspection_fixture()
        self.page.url = self.province.origin + "/#/dashboard"
        self.page.disclosure_tree = {"menus": [{"path": ["portal", "HL073"], "id": "HL073"}]}
        mixed = await self.run_inspection(names=("HL073", "HL083"), require_ready_portal=True)
        self.assertEqual((mixed["reason"], mixed["requests_reserved"]), (PORTAL_NOT_READY, 0))
        result = await self.run_inspection(names=("HL073",), require_ready_portal=True)
        self.assertIsNone(result["reason"])
        self.assertEqual((result["items"][0]["outcome"], result["requests_reserved"]), ("navigation_confirmed", 0))
