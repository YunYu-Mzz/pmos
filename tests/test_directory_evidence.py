"""Evidence admission and a synthetic Vue disclosure page over loopback."""
import asyncio
from contextlib import asynccontextmanager, closing
from copy import deepcopy
from datetime import datetime
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sqlite3
from threading import Thread
from types import SimpleNamespace
from urllib.parse import urlsplit
import unittest
from unittest.mock import patch

from pmos import production_directory_evidence as directory
from pmos.browser.inspection import ARM_JS, DISARM_JS
from pmos.contracts import canonical
from pmos.production_candidates import LIMIT, run_candidates
from pmos.production_directory_evidence import CONFIG, DISCLOSURE, MEMBERS, MENU_TREE_NOT_READY, REASON, plan_directory_evidence
from pmos.province_registry import GateRegistration, NAVIGATION_KEY, registration
from pmos.province import Province
from test_production_review import APPROVAL, ReviewFixture

FRAME = "/pxf-settlement-outnetpub/#/pxf-settlement-outnetpub/columnHomeLeftMenuNew"
ENTRY_CONFIG = "/px-settlement-infpubquery/ipHomeMenu/queryParent"
CHANGE_TYPE = "/px-settlement-infpubquery/ipHomeMenu/changeInformationTypeIdNew"
ROLL_NOTICE = "/px-settlement-infpubquery/ipNoticeApply/getRollNoticeApplyData"
REGISTERED = Path(__file__).resolve().parents[1].joinpath("pmos/browser/heilongjiang_navigation.py").is_file()
COHORT = "HL081 HL096 HL098 HL174 HL175 HL176 HL177 HL178 HL180 HL182 HL183 HL184 HL230 HL231 HL233 HL234 HL283 HL287 HL288 HL289 HL290".split()
HTML = Path(__file__).with_name("fixtures").joinpath("directory_evidence.html").read_text(encoding="utf-8")


def digest(value):
    return sha256(canonical(value)).hexdigest()


class FixtureNavigator:
    """Use the real common native leaf selector with reviewed synthetic nodes."""

    def __init__(self, page, province, gate):
        self.page, self.gate, self.timeout = page, gate, 4

    async def _check(self):
        if self.gate.closed or not getattr(self.gate, "check_control", lambda: True)():
            raise ValueError("fixture_gate_closed")

    async def _wait(self, probe, reason):
        from pmos.faults import Fault

        for _ in range(20):
            if value := await probe():
                return value
            await asyncio.sleep(.05)
        raise Fault(reason, "local", unsent=True)

    async def _frame(self, request, plan):
        return self.page.main_frame

    async def _selected(self, menu, plan):
        return await self.page.evaluate("id => view.viewId === id || tree.getCurrentNode().guid === id", menu["id"])

    async def ensure_frame(self, request):
        plan = request[NAVIGATION_KEY]
        member_anchor = getattr(self.gate, "member_evidence_anchor", None)
        member_formal = getattr(self.gate, "member_directory", False)
        native = getattr(self.gate, "native_directory_action", False)
        menu = (plan["dataset"] if member_anchor or member_formal else
                "members" if plan["binding"]["component"] == "marketShowQueryZHC" else "directory")
        nodes = [{"id": "branch", "path": ["disclosure", "Branch"]},
                 {"id": menu, "path": ["disclosure", "Branch", "Report"]}]
        await self.page.evaluate(ARM_JS)
        try:
            if member_formal and await self._selected(nodes[-1], plan):
                return await self._ready(request, plan, nodes[-1], audit=True)
            async with self.gate.navigation("leaf", request):
                await self._open_menu(plan, nodes[-1], nodes)
                if member_anchor:
                    return await self._ready(request, plan, nodes[-1])
                if native:
                    await self._ready(request, plan, nodes[-1])
            if native:
                return await self._ready(request, plan, nodes[-1], audit=True)
        finally:
            await self.page.evaluate(DISARM_JS)
        return self.page.main_frame


def navigation_plan(spec):
    return {"dataset": spec.id, "path": ["disclosure", *spec.source["menu_path"][1:]],
            "menu_sha256": spec.source["menu_identity_sha256"], "entry": FRAME, "disclosure": True,
            "binding": spec.request["prepare"][0]["args"],
            **({"query_hook": True} if spec.request["prepare"][0]["args"].get("directoryOwnership") else {})}


class EvidenceTests(unittest.IsolatedAsyncioTestCase):
    def fixture(self, *, member=False, registered=False, member_anchor=False, dataset=None):
        fixture = ReviewFixture(self, directory=True, dataset=dataset or ("HL287" if member else "HL230"),
                                query_hook=True, target_path=MEMBERS if member else DISCLOSURE + "getData")
        if member:
            anchors = ({name: (sha256(name.encode()).hexdigest(), digest(value)) for name, value in
                        (("HL287", "synthetic-member"), ("HL288", "other-member"))} if member_anchor else {})
            fixture.resources.enter_context(patch.dict(directory.MEMBER_ANCHORS, anchors, clear=True))
        if not registered:
            nav = registration("heilongjiang").navigation_class.split(":")[0]
            module = SimpleNamespace(HeilongjiangNavigation=FixtureNavigator, navigation_plan=navigation_plan,
                                     same_route=lambda url, route, origin: url == origin + route)
            fixture.resources.enter_context(patch.dict("sys.modules", {nav: module}))
        # The production review fixture substitutes its own navigation plan.
        # In a merge tree dispatch back to the actual registered planner.
        fixture.resources.enter_context(patch.object(GateRegistration, "plan", new=lambda rules, spec: rules.navigation()[0].navigation_plan(spec)))
        menu = fixture.dataset if member_anchor else "members" if member else "directory"
        spec = fixture.spec
        component = "marketShowQueryZHC" if member else "operationOrganizationQuery"
        spec.request.update(frame=FRAME, args=[None, 1, 20], pagination={"page": "args.1", "first_page": 1,
            "page_size": 20, "records": "data.list", "total": "data.total"})
        spec.request["prepare"][0]["args"] = {"dataset": spec.id, "title": "Report", "component": component,
            "documentPath": FRAME.split("#")[0], "route": FRAME.split("#")[1], "menuIdentitySha256": sha256(menu.encode()).hexdigest(),
            "queryText": "查 询", "periodKind": "snapshot", "preparePeriod": None, "preparePageSize": 20}
        if member:
            spec.request["prepare"][0]["args"]["wirePageFields"] = ["pageInfo.pageNum", "pageInfo.pageSize"]
        spec.source.update(menu_path=["综合披露", "Branch", "Report"], menu_identity_sha256=sha256(menu.encode()).hexdigest(),
                           decoder_contract={"profile": "directory", "directory_ownership": {
                               "query_model_sha256": digest({"menuId": menu}),
                               "configuration_path": CONFIG if member else CONFIG + "ByPublishType"}})
        spec.save()
        if not member:
            neighbor = deepcopy(spec.to_json())
            neighbor["id"] = "HL229"
            neighbor["source"]["menu_path"] = ["综合披露", "Branch", "Neighbor"]
            neighbor["source"]["menu_identity_sha256"] = sha256(b"neighbor").hexdigest()
            neighbor["source"]["decoder_contract"]["directory_ownership"] = {
                "mode": "response_pinned", "query_model_sha256": digest({"menuId": "neighbor"}),
                "configuration_path": CONFIG + "ByPublishType", "configuration_column": {"array_path": "data", "field": "guid"},
                "response": {"row_field": "informationId", "column_sha256": digest("neighbor-column")}}
            (fixture.province.datasets_dir / "HL229.json").write_bytes(canonical(neighbor))
        with fixture.state.edit_dataset_holds() as holds:
            holds[spec.id] = {"status": "paused", "reason": "directory_evidence_fixture", "source": "operator"}
        return fixture

    async def run_evidence(self, fixture, attach, *, max_requests=4, stopped=None, **kwargs):
        return await run_candidates(fixture.province, kwargs.pop("names", [fixture.dataset]), max_requests, APPROVAL,
                                    attach=attach, stopped=stopped or asyncio.Event(), record=lambda: None,
                                    directory_evidence=True, **kwargs)

    async def test_refuses_scope_hold_and_budget_before_attach(self):
        fixture = self.fixture()

        async def forbidden(_):
            raise AssertionError("no browser needed")

        for kwargs, reason in (({"names": [fixture.dataset, "HL229"]}, "one_dataset_required"),
                               ({"names": ["HL229"]}, "registered_dataset_required"),
                               ({"max_requests": 151}, "budget_above_150")):
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, REASON + reason):
                await self.run_evidence(fixture, forbidden, **kwargs)
        fixture.state.write("dataset_holds", {})
        with self.assertRaisesRegex(ValueError, REASON + "dataset_hold_required"):
            await self.run_evidence(fixture, forbidden)
        self.assertFalse((fixture.instance / "evidence/directory_inspections").exists())

    def test_candidate_cli_passes_directory_mode_and_single_table(self):
        fixture = self.fixture()
        seen = []

        async def run(province, names, max_requests, approval, **kwargs):
            seen.append((province.id, names, max_requests, approval, kwargs["directory_evidence"], kwargs["inspect_navigation"]))
            return {"outcome": "fixture"}

        with patch("pmos.production_candidates.run_candidates", side_effect=run):
            code, _, error = fixture.invoke("candidate-run", "--datasets", fixture.dataset,
                                            "--directory-evidence", "--max-requests", "12", "--approval", APPROVAL)
            self.assertEqual((code, error), (0, ""))
        self.assertEqual(seen, [("heilongjiang", [fixture.dataset], 12, APPROVAL, True, False)])

    async def test_does_not_attach_with_unsettled_evidence(self):
        fixture = self.fixture()
        path = fixture.instance / "evidence/directory_inspections/interrupted/routes.sqlite3"
        path.parent.mkdir(parents=True)
        with closing(sqlite3.connect(path)) as journal:
            journal.execute("CREATE TABLE production_candidate_runs (finished_at REAL)")
            journal.execute("INSERT INTO production_candidate_runs VALUES(NULL)")
            journal.commit()

        async def forbidden(_):
            raise AssertionError("no browser needed")

        with self.assertRaisesRegex(ValueError, REASON + "prior_run_unsettled"):
            await self.run_evidence(fixture, forbidden)

    def test_registered_province_specs_admit_the_21_held_directories(self):
        if not Path(__file__).resolve().parents[1].joinpath("provinces/heilongjiang/province.json").is_file():
            self.skipTest("requires merged Heilongjiang specifications")
        province = Province.load("heilongjiang", Path(__file__).resolve().parents[1] / "provinces")
        specs = province.datasets()
        state = SimpleNamespace(read=lambda *args: {name: {"status": "paused", "reason": "fixture"} for name in COHORT})
        ledger = SimpleNamespace(retired_datasets=lambda: frozenset())
        for name in COHORT:
            with self.subTest(dataset=name):
                plan = plan_directory_evidence(registration(province.id), specs, name, {"scope": COHORT}, ledger, state)
                self.assertEqual(plan.request["path"], specs[name].request["path"])
                self.assertEqual(plan.member, name in {"HL287", "HL288", "HL289", "HL290"})
                if name == "HL230":
                    self.assertIn("HL229", {other for names in plan.foreign_columns.values() for other in names})
                if plan.member:
                    self.assertEqual(plan.member_anchor_sha256, directory.MEMBER_ANCHORS[name][1])
                    self.assertEqual(set().union(*map(set, plan.foreign_columns.values())) & directory.MEMBER_ANCHORS.keys(),
                                     directory.MEMBER_ANCHORS.keys() - {name})

    @asynccontextmanager
    async def loopback(self, fixture, mode):
        try:
            from playwright.async_api import async_playwright
        except ImportError:
            self.skipTest("playwright not installed")
        wire = []
        member = mode.startswith("member")
        empty = mode.startswith(("empty", "member_empty")) or mode == "stale_empty"
        config = CONFIG if member else CONFIG + "ByPublishType"
        target = MEMBERS if member else DISCLOSURE + "getData"

        class Site(BaseHTTPRequestHandler):
            def do_GET(self):
                if (mode.startswith("cold") and self.path == urlsplit(FRAME).path) or self.path == "/child-config":
                    self.admitted()
                raw = ("<!doctype html><title>fixture not ready</title>" if self.path == "/not-ready" else
                       HTML.replace("__MODE__", mode).replace("__MEMBER_MENU__", fixture.dataset if mode.startswith("member_anchor") else "members"))
                self.reply(raw.encode(), "text/html; charset=utf-8")

            def do_POST(self):
                self.rfile.read(int(self.headers["content-length"]))
                self.admitted()
                if self.path in (ENTRY_CONFIG, ROLL_NOTICE):
                    data = []
                elif self.path == CHANGE_TYPE:
                    data = [{"ready": True}]
                elif self.path == config:
                    selector = "other-member" if mode == "member_anchor_foreign" else "synthetic-member"
                    data = ([] if empty and not member else
                            [{"guid": "own-column", **({"memberType": selector} if member and mode != "member_anchor_config_missing" else {})}])
                    if mode == "member_anchor_config_duplicate":
                        data.append({**data[0], "guid": "other-column"})
                else:
                    columns = ["neighbor-column"] * 11 if mode == "neighbor" else (
                        ["own-column"] * 5 + ["neighbor-column"] if mode == "mixed" else ["own-column"] * 6)
                    rows = [] if empty else [{"guid": f"fixture-row-{i}", "informationId": None if member else column,
                        **({"memberType": "wrong-member" if mode.endswith("row_mismatch") else "synthetic-member"} if member else {})}
                        for i, column in enumerate(columns)]
                    data = None if mode == "empty_null" else {"pageNum": 1, "pageSize": 20, "total": len(rows), "list": rows if rows else None}
                status = 429 if ((mode == "rate_limited" and self.path == target)
                                 or (mode == "cold_rate_limited" and self.path == CHANGE_TYPE)) else 200
                self.reply(canonical({"status": 0, "message": "", "data": data}), "application/json", status=status)

            def admitted(self):
                # At admission time the exact candidate row already exists on
                # disk, while the production database remains opened read-only.
                root = fixture.instance / "evidence/directory_inspections"
                path, = root.glob("*/routes.sqlite3")
                with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
                    row = db.execute("SELECT outcome,request_number FROM production_candidate_navigation_requests "
                                     "WHERE path=? AND request_number IS NOT NULL ORDER BY sequence DESC LIMIT 1", (self.path,)).fetchone()
                wire.append((self.path, row))

            def reply(self, raw, media, *, status=200):
                self.send_response(status)
                self.send_header("Content-Type", media)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *args):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), Site) as server:
            fixture.province.origin = f"http://127.0.0.1:{server.server_port}"
            worker = Thread(target=lambda: server.serve_forever(poll_interval=.05), daemon=True)
            worker.start()
            try:
                async with async_playwright() as playwright:
                    browser = await playwright.chromium.launch(headless=True, channel=os.environ.get("PMOS_LOCAL_UI_CHANNEL"),
                        args=["--proxy-server=http://127.0.0.1:9", "--disable-background-networking"])
                    try:
                        context = await browser.new_context(service_workers="block")
                        page = await context.new_page()
                        await page.goto(fixture.province.origin + ("/not-ready" if mode.startswith("cold") or mode == "not_ready" else FRAME), timeout=5000)
                        yield page, wire, config, target
                    finally:
                        await browser.close()
            finally:
                await asyncio.to_thread(server.shutdown)
                worker.join()

    @unittest.skipUnless(os.environ.get("PMOS_LOCAL_UI_TEST") == "1", "local browser fixture is opt-in")
    async def test_loopback_single_page_evidence(self):
        registered = REGISTERED
        scenarios = [("rows", 4, "rows_bound", None), ("empty", 4, "empty_proved", None),
                ("empty_null", 4, "empty_observed", REASON + "source_total_absent"),
                ("empty_no_ui", 4, "pending", REASON + "same_mount_or_empty_ui_unverified"),
                ("stale_empty", 4, "pending", REASON + "same_mount_or_empty_ui_unverified"),
                ("member", 4, "member_anchor_candidate", None), ("member_wire_mismatch", 4, "pending", REASON + "target_wire_model_unverified"),
                ("member_empty", 4, "empty_observed", REASON + "member_row_anchor_unverified"),
                ("member_row_mismatch", 4, "pending", REASON + "row_column_mismatch"), ("neighbor", 4, "pending", REASON + "row_column_mismatch"),
                ("mixed", 4, "pending", REASON + "row_column_mismatch"), ("rows", 1, "pending", LIMIT),
                ("duplicate", 4, "rows_bound", None), ("duplicate", 2, "rows_bound", None),
                ("already_selected", 4, "rows_bound", None), ("child", 4, "rows_bound", None),
                ("rate_limited", 4, "pending", "observation_http_429"),
                ("unrelated_config", 4, "pending", REASON + "configuration_unverified")]
        if registered:
            scenarios += [("not_ready", 4, "pending", "candidate_navigation_portal_not_ready")]
        for mode, budget, expected, reason in scenarios:
            fixture = self.fixture(member=mode.startswith("member"), registered=registered)
            with self.subTest(mode=mode, budget=budget), fixture.resources:
                before = fixture.database.read_bytes()
                async with self.loopback(fixture, mode) as (page, wire, config, target):
                    async def attach(_):
                        return SimpleNamespace(stop=lambda: asyncio.sleep(0)), page

                    result = await self.run_evidence(fixture, attach, max_requests=budget, require_ready_portal=registered)
                self.assertEqual((result["outcome"], result["reason"]), (expected, reason), result)
                if mode == "rate_limited":
                    self.assertEqual(result["block"]["reason"], reason)
                else:
                    self.assertIsNone(result["block"])
                target_count = int(budget > 1 and mode not in ("member_wire_mismatch", "not_ready", "unrelated_config"))
                paths = [] if mode in ("not_ready", "unrelated_config") else [config] + [target] * target_count
                self.assertEqual(wire, [(path, ("reserved", index)) for index, path in enumerate(paths, 1)])
                self.assertEqual(result["targets_sent"], target_count)
                self.assertEqual(result["requests_reserved"], len(paths))
                self.assertEqual(fixture.database.read_bytes(), before)
                self.assertIn(fixture.dataset, fixture.state.read("dataset_holds"))
                raw = (fixture.instance / result["receipt"]).read_bytes()
                self.assertEqual(sha256(raw).hexdigest(), result["result_sha256"])
                if mode in ("not_ready", "unrelated_config"):
                    self.assertEqual(result["configuration"], [])
                    if mode == "unrelated_config":
                        self.assertEqual([(row["path"], row["reason"]) for row in result["requests"]],
                                         [(config, REASON + "configuration_initiator_unverified")])
                    continue
                config_receipt, = result["configuration"]
                for original in [config_receipt, *([result["target"]] if target_count and mode != "rate_limited" else [])]:
                    self.assertEqual(sha256((fixture.instance / original["original"]).read_bytes()).hexdigest(), original["sha256"])
                if target_count:
                    self.assertEqual(config_receipt["mount"], result["target"]["model"]["mount"])
                    self.assertEqual(config_receipt["document_sha256"], result["target"]["document_sha256"])
                    self.assertTrue(any(row["path"] == target and row["stage"] != "directory_evidence_query"
                                        and row["outcome"] == "not_sent" for row in result["requests"]))
                if mode == "rows" and target_count:
                    self.assertEqual(result["target"]["row_values"][0]["indexes"], list(range(6)))
                    self.assertTrue(any(row["path"].endswith("/download") and row["outcome"] == "not_sent" for row in result["requests"]))
                if mode == "child":
                    self.assertTrue(any(row["path"] == "/child-config" and row["outcome"] == "not_sent" for row in result["requests"]))
                if mode == "neighbor":
                    self.assertEqual(result["target"]["row_values"][0]["other_datasets"], ["HL229"])
                if expected == "empty_proved":
                    self.assertEqual((config_receipt["rows"], result["target"]["source_total"], result["target"]["empty_ui"]["page"]), (0, 0, 1))
                if mode == "empty_null":
                    self.assertIsNone(result["target"]["source_total"])
                if mode == "member_empty":
                    self.assertEqual((config_receipt["match"]["index"], result["target"]["source_total"],
                                      result["target"]["empty_basis"]), (0, 0, "wire_and_ui_total_zero"))
                if mode == "member":
                    self.assertEqual((config_receipt["match"]["index"], result["target"]["row_field"],
                                      result["target"]["rows_matching_configuration"]), (0, "memberType", 6))
                if mode == "duplicate":
                    self.assertTrue(any(row["path"] == target and row["outcome"] == "not_sent"
                                        and row["request_number"] is None for row in result["requests"][2:]))
                if budget == 1:
                    self.assertEqual(result["reason"], LIMIT)

    @unittest.skipUnless(os.environ.get("PMOS_LOCAL_UI_TEST") == "1", "local browser fixture is opt-in")
    async def test_a_real_candidate_run_can_be_reverified_offline(self):
        from pmos.ledger import Ledger

        with closing(self.fixture(registered=REGISTERED)) as fixture:
            fixture.spec.source["decoder_contract"]["directory_ownership"]["response"] = {
                "row_field": "informationId", "column_sha256": digest("own-column")}
            fixture.spec.save()
            async with self.loopback(fixture, "rows") as (page, _, _, _):
                async def attach(_):
                    return SimpleNamespace(stop=lambda: asyncio.sleep(0)), page

                report = await self.run_evidence(fixture, attach)
            with closing(Ledger(fixture.database, read_only=True)) as formal:
                handoff = formal.handoff()
                plan = plan_directory_evidence(registration(fixture.province.id), fixture.province.datasets(),
                                               fixture.dataset, handoff, formal, fixture.state)
                retained = directory.retained_rows_bound(fixture.instance, plan, handoff, report["run"], report["result_sha256"])
            self.assertEqual((retained["observed_rows"], retained["observed_total"], retained["target_sha256"]),
                             (6, 6, report["target"]["sha256"]))

    @unittest.skipUnless(os.environ.get("PMOS_LOCAL_UI_TEST") == "1", "local browser fixture is opt-in")
    async def test_member_anchor_uses_the_configuration_initialized_model_on_the_same_mount(self):
        for mode, dataset, reason, sent in (
            ("member_anchor", "HL287", None, 1),
            ("member_anchor", "HL288", "member_configuration_unverified", 0),  # Same selector from a different leaf.
            ("member_anchor_config_missing", "HL287", "member_configuration_unverified", 0),
            ("member_anchor_config_duplicate", "HL287", "member_configuration_unverified", 0),
            ("member_anchor_model_missing", "HL287", "member_model_unverified", 0),
            ("member_anchor_model_wrong", "HL287", "member_model_unverified", 0),
            ("member_anchor_replaced", "HL287", "member_model_unverified", 0),
            ("member_anchor_wrong_view", "HL287", "configuration_mount_unverified", 0),
            ("member_anchor_wire_mismatch", "HL287", "target_wire_model_unverified", 0),
            ("member_anchor_row_mismatch", "HL287", "row_column_mismatch", 1),
        ):
            fixture = self.fixture(member=True, member_anchor=True, registered=REGISTERED, dataset=dataset)
            with self.subTest(mode=mode, dataset=dataset), fixture.resources:
                before = fixture.database.read_bytes()
                async with self.loopback(fixture, mode) as (page, wire, config, target):
                    async def attach(_):
                        return SimpleNamespace(stop=lambda: asyncio.sleep(0)), page

                    result = await self.run_evidence(fixture, attach)
                    self.assertEqual(await page.evaluate("[view.viewId ?? null, tree.getCurrentNode().guid, boot.clicks]"),
                                     ["neighbor" if mode.endswith("wrong_view") else None, "neighbor", 1])
                self.assertEqual(result["reason"], REASON + reason if reason else None, result)
                self.assertEqual(result["outcome"], "pending" if reason else "member_anchor_candidate")
                self.assertIsNone(result["block"], result)
                self.assertEqual(result["targets_sent"], sent)
                self.assertEqual(wire, [(config, ("reserved", 1))] + [(target, ("reserved", 2))] * sent)
                self.assertEqual(fixture.database.read_bytes(), before)
                self.assertIn(dataset, fixture.state.read("dataset_holds"))
                if reason is None:
                    self.assertEqual(result["configuration"][0]["match"]["member_type_sha256"], digest("synthetic-member"))
                    self.assertEqual(result["target"]["model"]["member_type_sha256"], digest("synthetic-member"))
                    self.assertEqual(result["target"]["wire_member"], {"member_type_sha256": digest("synthetic-member"),
                                                                      "page": 1, "size": 20})
                    self.assertEqual(result["target"]["row_values"], [
                        {"sha256": digest("synthetic-member"), "indexes": list(range(6)), "other_datasets": []}])
                    self.assertTrue(any((row["path"], row["outcome"], row["request_number"]) == (target, "not_sent", None)
                                        for row in result["requests"]))

    @unittest.skipUnless(os.environ.get("PMOS_LOCAL_UI_TEST") == "1", "local browser fixture is opt-in")
    async def test_loopback_mount_prefers_view_id_and_uses_tree_only_when_absent(self):
        for mode, view, selected, accepted in (
            ("cold_stale_tree", "directory", "neighbor", True),
            ("wrong_view_id", "neighbor", "directory", False),
            ("missing_view_id_stale_tree", None, "neighbor", False),
            ("missing_view_id", None, "directory", True),
        ):
            cold = mode.startswith("cold")
            if cold and not REGISTERED:
                continue
            fixture = self.fixture(registered=REGISTERED)
            with self.subTest(mode=mode), fixture.resources:
                before = fixture.database.read_bytes()
                async with self.loopback(fixture, mode) as (page, wire, config, target):
                    async def attach(_):
                        return SimpleNamespace(stop=lambda: asyncio.sleep(0)), page

                    result = await self.run_evidence(fixture, attach, max_requests=6 if cold else 4,
                                                     require_ready_portal=REGISTERED and not cold)
                    self.assertEqual(await page.evaluate("[view.viewId ?? null, tree.getCurrentNode().guid, boot.clicks]"),
                                     [view, selected, 1], result)
                self.assertEqual(fixture.database.read_bytes(), before)
                self.assertIsNone(result["block"], result)
                config_receipt, = result["configuration"]
                config_route, = [row for row in result["requests"] if row["path"] == config and row["request_number"]]
                self.assertEqual((config_receipt["sequence"], config_route["stage"], config_route["http_status"]),
                                 (config_route["sequence"], "leaf", 200))
                auto = [row for row in result["requests"] if row["path"] == target and row["stage"] != directory.QUERY]
                self.assertTrue(auto, result)
                self.assertTrue(all((row["outcome"], row["reason"], row["request_number"]) ==
                                    ("not_sent", REASON + "target_not_armed", None) for row in auto), result)
                if cold:
                    self.assertTrue(any(row["stage"] == "leaf" and row["sequence"] < config_route["sequence"]
                                        for row in auto), result)
                paths = ([urlsplit(FRAME).path, ENTRY_CONFIG, CHANGE_TYPE, ROLL_NOTICE] if cold else []) + [config]
                if accepted:
                    self.assertEqual((result["outcome"], result["reason"], result["targets_sent"], config_route["reason"]),
                                     ("rows_bound", None, 1, None), result)
                    self.assertRegex(config_receipt["mount"], directory.MOUNT)
                    self.assertEqual((result["target"]["model"]["mount"], result["target"]["model"]["page"],
                                      result["target"]["configuration_sequence"], result["target"]["rows_matching_configuration"]),
                                     (config_receipt["mount"], 1, config_receipt["sequence"], 6))
                    paths.append(target)
                    if cold:
                        self.assertIs(result["navigation"]["component_view_id_matches_menu"], True)
                        self.assertIs(result["navigation"]["tree_selection_matches_menu"], False)
                else:
                    self.assertEqual((result["outcome"], result["targets_sent"], result["target"], config_receipt.get("mount")),
                                     ("pending", 0, None, None), result)
                    self.assertEqual(config_route["reason"], REASON + "configuration_mount_unverified")
                self.assertEqual(wire, [(path, ("reserved", index)) for index, path in enumerate(paths, 1)])

    @unittest.skipUnless(os.environ.get("PMOS_LOCAL_UI_TEST") == "1", "local browser fixture is opt-in")
    @unittest.skipUnless(REGISTERED, "requires the merged Heilongjiang navigator")
    async def test_loopback_cold_entry_waits_for_native_leaf(self):
        fixture = self.fixture(registered=True)
        with fixture.resources:
            before = fixture.database.read_bytes()
            async with self.loopback(fixture, "cold") as (page, wire, config, target):
                async def attach(_):
                    return SimpleNamespace(stop=lambda: asyncio.sleep(0)), page

                result = await self.run_evidence(fixture, attach, max_requests=6)
                self.assertEqual(await page.evaluate("boot"), {"ready": True, "clicks": 1, "expansions": 1}, result)
            self.assertEqual((result["outcome"], result["reason"], result["targets_sent"], result["block"]),
                             ("rows_bound", None, 1, None), result)
            self.assertEqual((result["entry_menu_tree"]["ready"], result["entry_menu_tree"]["disclosure_tree_node_found"],
                              result["entry_menu_tree"]["disclosure_ancestors_expanded"]), (True, True, 1), result)
            routes = [(urlsplit(FRAME).path, "entry"), (ENTRY_CONFIG, "entry"), (CHANGE_TYPE, "entry"),
                      (ROLL_NOTICE, "leaf"), (config, "leaf"), (target, directory.QUERY)]
            self.assertEqual(result["requests_reserved"], len(routes))
            self.assertEqual([(row["path"], row["stage"]) for row in result["requests"] if row["request_number"]], routes)
            self.assertEqual(wire, [(path, ("reserved", index)) for index, (path, _) in enumerate(routes, 1)])
            self.assertEqual([(row["path"], row["stage"], row["reason"]) for row in result["initialization_refusals"]],
                             [(ROLL_NOTICE, stage, REASON + "route_outside_scope") for stage in ("leaf", directory.QUERY)])
            self.assertNotIn("fixture=private", json.dumps(result))
            self.assertEqual(fixture.database.read_bytes(), before)

    @unittest.skipUnless(os.environ.get("PMOS_LOCAL_UI_TEST") == "1", "local browser fixture is opt-in")
    @unittest.skipUnless(REGISTERED, "requires the merged Heilongjiang navigator")
    async def test_loopback_blocked_initialization_leaves_tree_unready_and_no_target(self):
        fixture = self.fixture(registered=True)
        with fixture.resources, patch.object(directory, "ENTRY_CONFIG_PATHS", directory.ENTRY_CONFIG_PATHS - {CHANGE_TYPE}):
            before = fixture.database.read_bytes()
            async with self.loopback(fixture, "cold") as (page, wire, _, _):
                async def attach(_):
                    return SimpleNamespace(stop=lambda: asyncio.sleep(0)), page

                result = await self.run_evidence(fixture, attach, max_requests=6)
                self.assertTrue(await page.evaluate("Boolean(header.menuBoxObj)"))
                self.assertEqual(await page.evaluate("boot"), {"ready": False, "clicks": 0, "expansions": 0})
            self.assertEqual((result["outcome"], result["reason"], result["targets_sent"], result["block"]),
                             ("pending", MENU_TREE_NOT_READY, 0, None), result)
            self.assertFalse(result["entry_menu_tree"]["ready"])
            self.assertEqual((result["configuration"], result["target"], result["navigation"]), ([], None, None))
            self.assertEqual(wire, [(urlsplit(FRAME).path, ("reserved", 1)), (ENTRY_CONFIG, ("reserved", 2))])
            refused, = result["initialization_refusals"]
            self.assertEqual((refused["path"], refused["stage"], refused["method"], refused["reason"]),
                             (CHANGE_TYPE, "entry", "POST", REASON + "route_outside_scope"))
            self.assertLessEqual(datetime.fromisoformat(result["started_at"]), datetime.fromisoformat(refused["at"]))
            row, = [row for row in result["requests"] if row["sequence"] == refused["sequence"]]
            self.assertEqual((row["outcome"], row["request_number"], row["at"]), ("not_sent", None, refused["at"]))
            self.assertEqual(fixture.database.read_bytes(), before)

    @unittest.skipUnless(os.environ.get("PMOS_LOCAL_UI_TEST") == "1", "local browser fixture is opt-in")
    @unittest.skipUnless(REGISTERED, "requires the merged Heilongjiang navigator")
    async def test_loopback_cold_initialization_preserves_http_protection(self):
        fixture = self.fixture(registered=True)
        with fixture.resources:
            async with self.loopback(fixture, "cold_rate_limited") as (page, wire, _, _):
                async def attach(_):
                    return SimpleNamespace(stop=lambda: asyncio.sleep(0)), page

                result = await self.run_evidence(fixture, attach, max_requests=6)
            self.assertEqual((result["outcome"], result["reason"], result["targets_sent"], result["block"]["reason"]),
                             ("pending", "observation_http_429", 0, "observation_http_429"), result)
            self.assertEqual(wire, [(urlsplit(FRAME).path, ("reserved", 1)), (ENTRY_CONFIG, ("reserved", 2)),
                                    (CHANGE_TYPE, ("reserved", 3))])

    @unittest.skipUnless(os.environ.get("PMOS_LOCAL_UI_TEST") == "1", "local browser fixture is opt-in")
    @unittest.skipUnless(REGISTERED, "requires the merged Heilongjiang navigator")
    async def test_loopback_cold_stop_during_expansion_does_not_expand_next_ancestor(self):
        fixture = self.fixture(registered=True)
        fixture.spec.source["menu_path"].insert(-1, "Subbranch")
        fixture.spec.save()
        with fixture.resources:
            async with self.loopback(fixture, "cold_hold_branch") as (page, wire, _, _):
                async def attach(_):
                    return SimpleNamespace(stop=lambda: asyncio.sleep(0)), page

                stopped = asyncio.Event()
                async with asyncio.TaskGroup() as group:
                    run = group.create_task(self.run_evidence(fixture, attach, max_requests=6, stopped=stopped))
                    try:
                        await page.wait_for_function("typeof boot !== 'undefined' && boot.expansions === 1", timeout=5000)
                    finally:
                        stopped.set()
                result = run.result()
                await page.wait_for_selector('body[data-stopped-branch="expanded"]', timeout=5000)
                self.assertEqual(await page.evaluate("boot"), {"ready": True, "clicks": 0, "expansions": 1})
            self.assertEqual((result["outcome"], result["reason"], result["targets_sent"], result["block"]),
                             ("pending", "production_interrupted", 0, None), result)
            self.assertEqual(wire, [(urlsplit(FRAME).path, ("reserved", 1)), (ENTRY_CONFIG, ("reserved", 2)),
                                    (CHANGE_TYPE, ("reserved", 3))])
