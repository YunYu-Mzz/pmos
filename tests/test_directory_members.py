"""Reviewed member anchors and formal native pagination on loopback."""
from contextlib import asynccontextmanager, closing
from copy import deepcopy
from hashlib import sha256
from http.server import BaseHTTPRequestHandler
import json
import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from pmos import periods, production_directory_empty as empty, production_directory_recollect as recollect
from pmos import production_ownership as ownership
from pmos.browser.sampling import guard_browser
from pmos.production_handoff import validate_scope
from pmos.province_registry import GateRegistration, registration
from pmos.sampling_decoders import load_decoder
from pmos.state import PAGE_CURSOR
import test_directory_empty as empty_fixtures
from test_directory_evidence import FRAME, HTML, REGISTERED, FixtureNavigator, digest, navigation_plan
from test_production_review import ReviewFixture

CONFIG, TARGET = ownership.MEMBER_CONFIGURATION, ownership.MEMBER_TARGET
SELECTOR = "synthetic-member"


def fixture_case(test, dataset):
    fixture = ReviewFixture(test, directory=True, dataset=dataset, target_path=TARGET, query_hook=True,
                            period=periods.today().isoformat(), budget=90)
    rules = registration("heilongjiang")
    if not REGISTERED:
        nav = rules.navigation_class.split(":")[0]
        module = SimpleNamespace(HeilongjiangNavigation=FixtureNavigator, navigation_plan=navigation_plan,
                                 same_route=lambda url, route, origin: url == origin + route)
        fixture.resources.enter_context(patch.dict("sys.modules", {nav: module}))
    fixture.resources.enter_context(patch.object(GateRegistration, "plan",
        new=lambda rules, spec: rules.navigation()[0].navigation_plan(spec)))
    spec = fixture.spec
    menu_sha = sha256(dataset.encode()).hexdigest()
    anchor = digest(SELECTOR)
    fixture.resources.enter_context(patch.dict(ownership.MEMBER_ANCHORS, {dataset: (menu_sha, anchor)}))
    spec.request["frame"] = FRAME
    spec.request["pagination"]["records"] = "data.list"
    spec.request["prepare"][0]["args"] = {"dataset": dataset, "title": "Report", "component": "marketShowQueryZHC",
        "documentPath": FRAME.split("#")[0], "route": FRAME.split("#")[1], "menuIdentitySha256": menu_sha,
        "queryText": "查 询", "periodKind": "snapshot", "preparePeriod": None, "preparePageSize": 20,
        "wirePageFields": ["pageInfo.pageNum", "pageInfo.pageSize"]}
    spec.source.update(menu_path=["综合披露", "Branch", "Report"], menu_identity_sha256=menu_sha,
        decoder_contract={"profile": "directory", "field_sets": [["guid", "memberType"]],
                          "reviewed_pagehelper_variant": True, "directory_ownership": {
            "mode": ownership.RESPONSE_PINNED, "query_model_sha256": anchor, "configuration_path": CONFIG,
            "configuration_column": {"array_path": "data", "field": "memberType"}, "member_record_key": "guid",
            "response": {"row_field": "memberType", "column_sha256": anchor},
            **({"empty_listing": ownership.CONFIGURED_ZERO} if dataset == "HL290" else {})}})
    spec.save()
    return fixture


class MemberContracts(unittest.TestCase):
    def test_member_anchor_is_exact_and_unique_across_tables(self):
        with closing(fixture_case(self, "HL289")) as fixture:
            rules = registration("heilongjiang")
            spec = validate_scope(fixture.province, [fixture.dataset])[fixture.dataset]
            pin = ownership.validate_pins(rules, {spec.id: spec})[spec.id]
            self.assertEqual((pin.response_sha256, pin.member_record_key), (digest(SELECTOR), "guid"))
            neighbor = deepcopy(spec)
            neighbor.id = "HL287"
            neighbor.source.update(menu_path=["综合披露", "Other"], menu_identity_sha256=ownership.MEMBER_ANCHORS["HL287"][0])
            specs = {spec.id: spec, neighbor.id: neighbor}
            with self.assertRaisesRegex(ValueError, ownership.CONTRACT_INVALID):
                ownership.validate_pins(rules, specs)
            # Even if both tables had been given the same anchor at registration,
            # complete scope validation must reject the duplicate digest.
            with patch.dict(ownership.MEMBER_ANCHORS, {neighbor.id: (neighbor.source["menu_identity_sha256"], pin.response_sha256)}):
                with self.assertRaisesRegex(ValueError, "production_directory_response_column_duplicate"):
                    ownership.validate_pins(rules, specs)


@unittest.skipUnless(os.environ.get("PMOS_LOCAL_UI_TEST") == "1", "local browser fixture is opt-in")
class MemberBrowser(unittest.IsolatedAsyncioTestCase):
    @asynccontextmanager
    async def browser(self, fixture, mode, *, total):
        from test_navigation_inspection_fixture import NavigationInspectionFixture

        sent = []
        html = HTML.replace("__MODE__", "formal_member_" + mode).replace("__MEMBER_MENU__", fixture.dataset).encode()

        class Site(BaseHTTPRequestHandler):
            def do_GET(self):
                self.reply(html, "text/html; charset=utf-8")

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if self.path == CONFIG:
                    sent.append((CONFIG, None))
                    payload = [{"memberType": "foreign" if mode == "foreign_config" else SELECTOR}]
                else:
                    assert self.path == TARGET and body["data"]["memberType"] == SELECTOR
                    page = body["pageInfo"]["pageNum"]
                    assert body["pageInfo"]["pageSize"] == 20
                    sent.append((TARGET, page))
                    payload = empty_fixtures.ZERO if total == 0 else self.members(page)
                self.reply(empty_fixtures.answer(payload), "application/json")

            def members(self, page):
                start = (page - 1) * 20
                end = min(total, start + 20)
                rows = [{"guid": f"member-{i}", "memberType": SELECTOR} for i in range(start, end)]
                if (page, mode) == (2, "duplicate"):
                    rows[0]["guid"] = "member-0"
                if (page, mode) == (2, "foreign_row"):
                    rows[-1]["memberType"] = "foreign"
                pages = (total + 19) // 20
                return {"pageNum": page, "pageSize": 20, "total": total, "list": rows, "pages": pages,
                        "size": len(rows), "startRow": start + 1, "endRow": end, "navigatePages": pages,
                        "navigateFirstPage": 1, "navigateLastPage": pages, "navigatepageNums": None,
                        "nextPage": page + 1 if page < pages else 0, "prePage": page - 1,
                        "hasNextPage": page < pages, "hasPreviousPage": page > 1,
                        "isFirstPage": page == 1, "isLastPage": page == pages}

            def reply(self, raw, media):
                self.send_response(200)
                self.send_header("Content-Type", media)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *args):
                pass

        async with NavigationInspectionFixture().browser_fixture(Site) as (page, origin):
            fixture.province.origin = origin
            await page.goto(origin + FRAME)
            yield page, sent

    def engine(self, fixture, page, run):
        decoder = load_decoder("heilongjiang") if REGISTERED else None
        return empty_fixtures.DirectoryEmptyBrowser.engine(self, fixture, page, run, target_path=TARGET, decoder=decoder)

    async def test_collect_804_rows_and_replay_finished_first_page_without_resending(self):
        with closing(fixture_case(self, "HL289")) as fixture:
            async with self.browser(fixture, "rows", total=804) as (page, sent):
                engine, gate = self.engine(fixture, page, "formal-members")
                async with guard_browser(page, gate), gate:
                    await engine.tick()
                    engine.state.remove(PAGE_CURSOR)
                    await engine.tick()  # Reuse page one from the formal spool.
                    self.assertEqual(sent, [(CONFIG, None), (TARGET, 1)])
                    for _ in range(40):
                        await engine.tick()
                        if fixture.dataset in engine.dataset_holds():
                            self.fail(engine.dataset_holds()[fixture.dataset])
                task = engine.ledger.task(fixture.dataset, fixture.period)
                self.assertEqual((task["status"], task["reason"]), ("saved", "pages=41,records=804"))
                self.assertEqual(sent, [(CONFIG, None)] + [(TARGET, i) for i in range(1, 42)])
                pages = engine.archive.records()
                self.assertEqual([row["records"] for row in pages], [20] * 40 + [4])
                first = None
                for number, row in enumerate(pages, 1):
                    attempt, = engine.ledger.db.execute("SELECT id FROM attempts WHERE scope=? AND outcome='success'",
                                                        (f"p{number:04}",))
                    first = first or attempt[0]
                    proof = ownership.wire_proof(engine.ledger, attempt[0], row["sha256"])
                    self.assertEqual(proof["query_pager"], {"page": number, "size": 20})
                    self.assertEqual(proof["member_type_sha256"], digest(SELECTOR))
                    self.assertEqual(proof["configuration_attempt_id"], first)
                self.assertIsNone(engine.state.blocked())

    async def test_configured_member_zero_is_proved_and_reused(self):
        with closing(fixture_case(self, "HL290")) as fixture:
            async with self.browser(fixture, "empty", total=0) as (page, sent):
                engine, gate = self.engine(fixture, page, "formal-members-zero")
                await empty_fixtures.DirectoryEmptyBrowser.collect(self, fixture, engine, gate, crash=True)
                task = engine.ledger.task(fixture.dataset, fixture.period)
                self.assertEqual((task["status"], task["reason"]), ("empty", empty.CONFIGURED_EMPTY))
                self.assertEqual(sent, [(CONFIG, None), (TARGET, 1)])

    async def test_wrong_wire_selector_and_duplicate_or_foreign_rows_do_not_settle(self):
        for mode, pages, reason in (("foreign_config", [], "unsent:" + ownership.PENDING),
                                    ("wire_mismatch", [], "unsent:" + ownership.PENDING),
                                    ("foreign_row", [1, 2], ownership.PENDING),
                                    ("duplicate", [1, 2], recollect.DRIFT)):
            with self.subTest(mode=mode), closing(fixture_case(self, "HL289")) as fixture:
                async with self.browser(fixture, mode, total=27) as (page, sent):
                    engine, gate = self.engine(fixture, page, mode)
                    async with guard_browser(page, gate), gate:
                        await engine.tick()
                        await engine.tick()
                    self.assertEqual(sent, [(CONFIG, None)] + [(TARGET, i) for i in pages])
                    self.assertEqual(engine.dataset_holds()[fixture.dataset]["reason"], reason)
                    self.assertNotEqual(engine.ledger.task(fixture.dataset, fixture.period)["status"], "saved")
                    self.assertIsNone(engine.state.blocked())

    async def test_new_mount_without_page_two_control_does_not_refetch_home(self):
        with closing(fixture_case(self, "HL289")) as fixture:
            async with self.browser(fixture, "rows", total=27) as (page, sent):
                engine, gate = self.engine(fixture, page, "before-restart")
                async with guard_browser(page, gate), gate:
                    await engine.tick()
                engine.release()
                engine, gate = self.engine(fixture, page, "after-restart")
                async with guard_browser(page, gate), gate:
                    await engine.tick()
                self.assertEqual(sent, [(CONFIG, None), (TARGET, 1), (CONFIG, None)])
                self.assertEqual(engine.ledger.last_attempt("collect")["outcome"], "not_sent")
                self.assertTrue(engine.ledger.consumed_identity(fixture.identity.key))
                self.assertIsNone(engine.state.blocked())
