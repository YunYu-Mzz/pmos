"""Exercise preparation and offline review with a private ledger and synthetic routes."""
import asyncio
from contextlib import ExitStack, closing, redirect_stderr, redirect_stdout
from copy import deepcopy
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from pmos import cli, production, production_review, queue_compat
from pmos.archive import Archive
from pmos.browser.observation import province_owner
from pmos.browser.production_component import LEGACY_COMPONENT_FACTS, PINNED_CALL, ProductionComponent
from pmos.browser.sampling import GUARD_FAILED, guard_browser
from pmos.browser.transport import _CHECK_JS, _COMPONENT_JS
from pmos.engine import collection_page_scope, task_identity
from pmos.ledger import CONSUMED_IDENTITY, LEGACY_DEFAULT_UNSENT_PAUSED, Ledger
from pmos.production_accounting import EMPTY_RESPONSE_SHA256, ProductionLog, initialize_accounting
from pmos.production_handoff import SOURCE
from pmos.production_review import RELEASE_LEGACY_DEFAULT
from pmos.province import Province
from pmos.province_registry import (GateRegistration, NAVIGATION_KEY, OPTION_CONTROL_CHANGED, OPTION_LIST_EMPTY_FAULT,
                                    OPTION_NOT_LISTED_FAULT, REQUEST_OUTSIDE_SCOPE, registration)
from pmos.spec import DatasetSpec
from pmos.state import StateStore
from observation_helpers import CDPSession, Page, Request, Response, Route
from sampling_helpers import DECODER
from test_production import ACCOUNT, CODE
from test_production_lifecycle import tree_sha


HL_REASON = "heilongjiang_query_button_not_unique"
JL_REASON = "jilin_native_date_picker_missing"
HL_TARGET = "/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport020"
DIRECTORY_TARGET = "/px-test/directory"
DIRECTORY_CONFIG = "/px-settlement-infpubquery/ipParameterConfiguration/getByConditionByPublishType"
DIRECTORY_PERIOD = "2026-11-24"
INITIAL_DEFAULT = "production_initial_default_not_sent"
PAGE_CLICK = "/px-common-gateway/px-gateway/GatewayConfig/pageClick"
OPTION_LIST = "/option-list"
PERIOD = "2026-11-20"
APPROVAL = "  同意复核这次合成故障。\n  "
PREPARE_SCRIPT = "args => true"
AUTH_REASON = "observation_business_unauthenticated"
RECOLLECT = "recollect-after-relogin"
ACK_APPROVAL = "  同意重登后解除这次合成阻断。\n  "


class ReviewFixture:
    def __init__(self, test, province_id="heilongjiang", *, periods=None, budget=30, scopes=None, directory=False,
                 dataset=None, target_path=None, query_hook=False, list_mount=False, period=None):
        self.resources = ExitStack()
        test.addCleanup(self.resources.close)
        root = Path(self.resources.enter_context(tempfile.TemporaryDirectory())).resolve()
        for setting in (patch.dict(os.environ, PMOS_DATA=str(root / "production")),
                        patch("pmos.browser.observation._province_lock_directory", return_value=root / "owners"),
                        patch.object(GateRegistration, "plan", autospec=True, side_effect=lambda _, spec: {
                            "dataset": spec.id, "binding": spec.request["prepare"][0].get("args", {}),
                            "entry": "/report/#/fixture",
                            **({"menu_sha256": "a" * 64} if query_hook or list_mount else {}),
                            **({"query_hook": True} if query_hook else {})}),
                        patch.object(GateRegistration, "same_route", autospec=True,
                                     side_effect=lambda _, url, expected, origin: url == origin + expected)):
            self.resources.enter_context(setting)
        self.profiles = root / "provinces"
        profile = self.profiles / province_id
        (profile / "datasets").mkdir(parents=True)
        (profile / "province.json").write_text(json.dumps({"id": province_id, "name": "合成正式省",
            "origin": "https://example.invalid", "release": {"mode": "production"},
            "policy": {"response_interval_seconds": 0.2, "request_timeout_seconds": 10}}))
        (profile / "scripts").mkdir()
        script = "heilongjiang_bind_query" if query_hook else "fixture_prepare"
        (profile / "scripts" / f"{script}.js").write_text(PREPARE_SCRIPT)
        jilin = province_id == "jilin"
        self.reason = JL_REASON if jilin else HL_REASON
        self.path = target_path or (DIRECTORY_TARGET if directory else "/sample-data" if jilin else HL_TARGET)
        self.period = period or (DIRECTORY_PERIOD if directory else PERIOD)
        request = {"transport": "component", "method": "POST", "path": self.path, "frame": "/report/#/fixture",
                   "component": "Fixture", "call": "query", "args": ["{date}", 1, 1],
                   "prepare": [{"script": script, "args": {"preparePeriod": "{date}"}}]}
        if directory:
            request["args"] = [None, 1, 20]
            request["prepare"][0]["args"]["preparePeriod"] = None
        if jilin or directory:
            request["pagination"] = {"page": "args.1", "first_page": 1, "page_size": 1,
                                     "records": "data.records", "total": "data.total"}
            if directory:
                request["pagination"]["page_size"] = 20
        else:
            request["prepare"][0]["args"]["dateOptionListPath"] = OPTION_LIST
        self.spec = DatasetSpec(dataset or ("HL080" if directory else "fixture" if jilin else "HL019"), "合成查询", "enabled",
            {"kind": "snapshot"} if directory else {"kind": "day", "start": "2026-01-01", "end": "today"}, request, {"kind": "json"},
            scopes=[{"station": "synthetic-A"}] if jilin else scopes or [],
            source={"decoder_contract": {"kind": "json", "shape": "mybatis_page"}})
        self.spec.save(profile / "datasets" / f"{self.spec.id}.json")
        self.province = Province.load(province_id, self.profiles)
        self.province.production_release = True
        self.dataset = self.spec.id
        self.scope = self.spec.scope_items()[0][0]
        page = 1 if "pagination" in request else None
        self.attempt_scope = collection_page_scope(self.scope, page) if page is not None else self.scope
        self.identity = task_identity(province_id, ACCOUNT, self.spec, self.period, self.scope, page=page)
        self.instance = self.province.instance()
        self.database = self.instance / "ledger.sqlite3"
        self.state = StateStore(self.instance / "state")
        self.worker = self.state.root / ".worker.lock"
        self.worker.touch(mode=0o600)
        self.clock = 22000.0
        with province_owner(province_id), closing(Ledger(self.database)) as ledger:
            initialize_accounting(ledger)
            queue_compat.import_sampling_shadow(ledger, [], province_id, ACCOUNT, snapshot_sha256="a" * 64)
            ledger.grant_handoff({"version": 1, "province": province_id, "account_alias": ACCOUNT,
                                  "legacy_owner": {"stopped_evidence": True}, "scope": [self.dataset],
                                  "snapshots": [{"source_id": SOURCE, "snapshot_sha256": "a" * 64}],
                                  "request_budget": budget, "code_sha": CODE, "approval": APPROVAL,
                                  "session": {}, "seeding": "legacy_pending_only"})
            ledger.seed(self.dataset, [self.period] if periods is None else periods, scope=self.scope)

    def add_options(self, *, dated=True):
        base = self.spec
        original = deepcopy(base.request)
        original["match_request_body"] = {"date": "{date}"}
        if not dated:
            original["prepare"][0]["args"].pop("dateOptionListPath")
        prepare = deepcopy(original["prepare"])
        prepare[0]["args"].update(prepareOptionValue="{scope[option]}", dateOptionValueField="name")
        self.spec = replace(base, request=original, keep_unscoped_legacy=True,
                            period={**base.period, "lag_days": 1},
                            scopes=[{"option": value} for value in ("synthetic A", "synthetic {B}", "synthetic C")],
                            scoped_request={"prepare": prepare, "match_request_body": {"date": "{date}", "option": "{scope[option]}"}},
                            source={**base.source, "scoped_decoder_contract": {**base.source["decoder_contract"], "strict_echo": True}})
        self.spec.save()
        return sorted(self.spec.scope_items())

    def close(self):
        self.resources.close()

    def historical_failure(self, *, identity_block=False, navigation=11, target_aborted=0):
        with closing(Ledger(self.database, clock=lambda: self.clock)) as ledger:
            for _ in range(7):
                ledger.not_sent(ledger.begin("keepalive"), "fixture_unsent")
            self.attempt = ledger.begin("collect", self.dataset, PERIOD, self.attempt_scope, identity=self.identity)
            log = ProductionLog(ledger, "review-fixture")
            log.attempt = self.attempt
            for sequence in range(1, navigation + 1):
                log.append({"event": "business_request", "sequence": sequence, "method": "POST", "path": PAGE_CLICK})
                self.clock += 0.2
                log.append({"event": "business_response", "sequence": sequence, "outcome": "finished", "http_status": 200})
            for sequence in range(navigation + 1, navigation + target_aborted + 1):
                log.append({"event": "business_aborted", "sequence": sequence, "method": "POST", "path": self.path,
                            "reason": "production_navigation_default_not_sent"})
            ledger.finish(self.attempt, "failed", reason=self.reason)
        self.state.block(self.reason, category="local", dataset=self.dataset, keepalive_allowed=False)
        if identity_block:
            self.state.clear_block(self.reason)
            self.state.block("consumed_identity_requires_review", category="unknown", dataset=self.dataset, keepalive_allowed=False)
        return self.attempt

    def invoke(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        load = Province.load
        with (redirect_stdout(out), redirect_stderr(err), patch.object(cli, "PROVINCES", self.profiles),
              patch.object(cli, "province_ids", return_value=[self.province.id]),
              patch.object(cli, "_adapting_code_revision", return_value=(CODE, "release")),
              patch.object(Province, "load", side_effect=lambda name: load(name, self.profiles)),
              patch.object(cli, "_production_page", side_effect=AssertionError("browser_attachment")),
              patch.object(Province, "browser_config", side_effect=AssertionError("browser_config_read"))):
            code = cli.main([self.province.id, *argv])
        return code, out.getvalue(), err.getvalue()

    def review(self, decision, approval=APPROVAL):
        return self.invoke("review-attempt", str(self.attempt), "--decision", decision, "--approval", approval)

    def review_unsent(self):
        return self.invoke("review-unsent-attempt", str(self.attempt), "--approval", APPROVAL)

    def ack(self, reason=AUTH_REASON):
        return self.invoke("ack", reason, "--approval", ACK_APPROVAL)


class ProductionRouteFixture(unittest.IsolatedAsyncioTestCase):
    async def bind(self, fixture, *, default=False, run="prep-fixture", navigation_probe=True):
        started = time.monotonic()
        engine = production.ProductionEngine(fixture.province, ACCOUNT, DECODER,
                                             clock=lambda: fixture.clock + (time.monotonic() - started))
        self.addCleanup(engine.release)
        engine.state.set_control(collect=True)
        page = Page()
        page.url = fixture.province.origin + fixture.spec.request["frame"]
        page.page = page
        page.is_closed = lambda: False
        page.wait_for_function = AsyncMock(return_value=SimpleNamespace(dispose=AsyncMock()))
        gate = production.ProductionGate(page, engine, ProductionLog(engine.ledger, run), asyncio.Event(),
                                         dataset_paths={fixture.path}, background_paths=(), telemetry_paths=())
        behavior = SimpleNamespace(error=fixture.reason, status=200, business=0, login=None, navigation_status=200, sent=[],
                                   preparation_path=None, preparation_status=200, preparation_business=0,
                                   preparation_date=None, preparation_data=[], preparation_error=None,
                                   preparation_extras=(), navigation_list=None,
                                   target_payload=None, preparation_defaults=0, component_wire=None,
                                   leaf_wire=None, prepare_callback=None, last_prepare=None, last_request=None)

        async def wire(path, status=200, business=0, *, payload=None, body=None, finish_error=None, frame=None):
            page_number = 1 if fixture.spec.request.get("pagination") else None
            data = {"records": [{"value": 3}], "total": 1, "current": page_number} if business == 0 else None
            answer = Response(status=status, payload=payload or {"status": business, "data": data}, error=finish_error)
            answer.headers = {"content-type": "application/json"}
            request = Request(fixture.province.origin + path, response=answer, body=body)
            request.post_data_json = body
            request.frame = frame or page
            route = Route(request, before=lambda: behavior.sent.append(path))
            await page.context.handler(route)
            return route

        behavior.wire = wire

        evaluate = page.evaluate

        async def fixture_evaluate(script, argument=None):
            if script == PREPARE_SCRIPT:
                behavior.last_prepare = argument
                if behavior.prepare_callback:
                    behavior.prepare_callback(argument)
                if behavior.preparation_path:
                    body = {"date": behavior.preparation_date or argument["preparePeriod"]}
                    for extra in behavior.preparation_extras:
                        await wire(behavior.preparation_path, body=body, **extra)
                    await wire(behavior.preparation_path, status=behavior.preparation_status,
                               payload={"status": behavior.preparation_business, "data": behavior.preparation_data},
                               body=body, finish_error=behavior.preparation_error)
                for _ in range(behavior.preparation_defaults):
                    await wire(fixture.path)
                if behavior.error:
                    raise RuntimeError(f"Frame.evaluate: Error: {behavior.error}")
            elif script == _CHECK_JS:
                return True
            elif script in (_COMPONENT_JS, PINNED_CALL):
                if behavior.component_wire:
                    await behavior.component_wire()
                else:
                    await wire(fixture.path, status=behavior.status, business=behavior.business, payload=behavior.target_payload)
                if behavior.login == "route":
                    page.url = fixture.province.origin + "/login"
                elif behavior.login:
                    page.flags[behavior.login] = True
            else:
                return await evaluate(script, argument)

        async def select_frame(request):
            behavior.last_request = request
            async with gate.navigation("leaf", request):
                if navigation_probe:
                    await wire(PAGE_CLICK, status=behavior.navigation_status)
                if behavior.navigation_list is not None:
                    await wire(OPTION_LIST, payload={"status": 0, "data": behavior.navigation_list, "fixture": "leaf"},
                               body={"date": fixture.period})
                if default:
                    await wire(fixture.path)
                if behavior.leaf_wire:
                    await behavior.leaf_wire()
            return page

        page.evaluate = fixture_evaluate
        native = ProductionComponent(page, fixture.province, gate)
        native.select_frame = select_frame
        engine.transport = production.ProductionTransport(native, gate)
        return engine, gate, behavior


class ProductionOptionListTests(ProductionRouteFixture):
    async def bind_empty_list(self, fixture, *, run="option-list-fixture"):
        engine, gate, behavior = await self.bind(fixture, run=run)
        engine.policy = replace(engine.policy, response_interval_seconds=0)
        gate.interval = 0
        behavior.preparation_path = OPTION_LIST
        behavior.error = OPTION_LIST_EMPTY_FAULT
        return engine, gate, behavior

    async def test_only_the_empty_option_period_is_deferred_and_next_period_is_saved(self):
        next_period = "2026-11-19"
        fixture = ReviewFixture(self, periods=[PERIOD, next_period])
        engine, gate, behavior = await self.bind_empty_list(fixture)
        ledger = engine.ledger
        async with gate:
            await engine.tick()
            attempt = ledger.last_attempt("collect")
            task = ledger.task(fixture.dataset, PERIOD)
            self.assertEqual((task["status"], task["reason"], task["artifact_sha256"]), ("deferred", "option_list_empty", None))
            self.assertEqual((attempt["period"], attempt["outcome"], attempt["reason"]),
                             (PERIOD, "not_sent", OPTION_LIST_EMPTY_FAULT))
            self.assertFalse(ledger.consumed_identity(fixture.identity.key))
            receipt, = ledger.db.execute("SELECT * FROM production_option_list_deferrals")
            self.assertEqual(receipt["attempt_id"], attempt["id"])
            digest = hashlib.sha256(json.dumps({"status": 0, "data": []}).encode()).hexdigest()
            self.assertEqual(receipt["response_sha256"], digest)
            self.assertEqual(json.loads((fixture.instance / "evidence" / digest).read_bytes()), {"status": 0, "data": []})
            self.assertEqual(behavior.sent, [PAGE_CLICK, OPTION_LIST])
            self.assertEqual(ledger.attempts_since_handoff(), 2)
            self.assertEqual(engine.dataset_holds(), {})
            self.assertIsNone(engine.state.read("unsent_streaks"))
            self.assertIsNone(engine.state.blocked())
            # Even after a daily seed, the deferred date is still waiting for review.
            engine._seeded_on = None
            behavior.error = None
            behavior.preparation_data = [{"name": "fixture"}]
            await engine.tick()
            self.assertEqual(ledger.task(fixture.dataset, PERIOD)["status"], "deferred")
            self.assertEqual(ledger.task(fixture.dataset, next_period)["status"], "saved")
            self.assertEqual(behavior.sent, [PAGE_CLICK, OPTION_LIST, PAGE_CLICK, OPTION_LIST, fixture.path])
            await engine.tick()
            self.assertEqual(engine.state.read("status")["phase"], "waiting_task_review")

    async def test_preparation_empty_list_binds_after_a_navigation_list(self):
        for navigation in ([], [{"name": "navigation-only"}]):
            with self.subTest(navigation=navigation):
                fixture = ReviewFixture(self)
                try:
                    engine, gate, behavior = await self.bind_empty_list(fixture)
                    behavior.navigation_list = navigation
                    async with gate:
                        await engine.tick()
                    ledger = engine.ledger
                    attempt = ledger.last_attempt("collect")
                    task = ledger.task(fixture.dataset, PERIOD)
                    self.assertEqual((task["status"], task["reason"]), ("deferred", "option_list_empty"))
                    self.assertEqual((attempt["outcome"], attempt["reason"]), ("not_sent", OPTION_LIST_EMPTY_FAULT))
                    self.assertFalse(ledger.consumed_identity(fixture.identity.key))
                    self.assertEqual(behavior.last_prepare["preparePeriod"], PERIOD)
                    self.assertEqual(behavior.sent, [PAGE_CLICK, OPTION_LIST, OPTION_LIST])
                    self.assertEqual(ledger.attempts_since_handoff(), 3)
                    receipt, = ledger.db.execute("SELECT * FROM production_option_list_deferrals")
                    raw = json.dumps({"status": 0, "data": []}).encode()
                    self.assertEqual((receipt["request_run"], receipt["request_sequence"], receipt["response_sha256"]),
                                     ("option-list-fixture", 3, hashlib.sha256(raw).hexdigest()))
                    self.assertEqual((fixture.instance / "evidence" / receipt["response_sha256"]).read_bytes(), raw)
                    engine.release()
                    fixture.attempt = attempt["id"]
                    code, output, err = fixture.review("retry")
                    self.assertEqual((code, err), (0, ""))
                    self.assertEqual(json.loads(output)["reviewed"]["reason"], "option_list_empty")
                finally:
                    fixture.close()

    async def test_last_of_multiple_preparation_lists_is_bound_and_all_are_checked(self):
        fixture = ReviewFixture(self)
        engine, gate, behavior = await self.bind_empty_list(fixture)
        behavior.preparation_extras = ({"payload": {"status": 0, "data": [], "fixture": "first"}},)
        async with gate:
            await engine.tick()
        receipt, = engine.ledger.db.execute("SELECT * FROM production_option_list_deferrals")
        expected = hashlib.sha256(json.dumps({"status": 0, "data": []}).encode()).hexdigest()
        self.assertEqual((receipt["request_sequence"], receipt["response_sha256"]), (3, expected))
        rows = engine.ledger.db.execute(
            "SELECT sequence,outcome,http_status,ended_at FROM production_requests WHERE path=? ORDER BY sequence",
            (OPTION_LIST,)).fetchall()
        self.assertEqual([(row["sequence"], row["outcome"], row["http_status"], row["ended_at"] is not None)
                          for row in rows], [(2, "finished", 200, True), (3, "finished", 200, True)])

    async def test_multiple_preparation_lists_refuse_a_non_200_or_superseded_empty_list(self):
        for first_status, last_data in ((201, []), (200, [{"name": "fixture"}])):
            with self.subTest(first_status=first_status, last_data=last_data):
                fixture = ReviewFixture(self)
                try:
                    engine, gate, behavior = await self.bind_empty_list(fixture)
                    behavior.preparation_extras = ({"status": first_status, "payload": {"status": 0, "data": []}},)
                    behavior.preparation_data = last_data
                    async with gate:
                        await engine.tick()
                    self.assertEqual(engine.ledger.task(fixture.dataset, PERIOD)["status"], "pending")
                    self.assertEqual(engine.dataset_holds()[fixture.dataset]["reason"], "unsent:" + OPTION_LIST_EMPTY_FAULT)
                    self.assertEqual(behavior.sent, [PAGE_CLICK, OPTION_LIST, OPTION_LIST])
                finally:
                    fixture.close()

    async def test_settlement_requires_the_preparation_journal_body_sha(self):
        fixture = ReviewFixture(self)
        engine, gate, behavior = await self.bind_empty_list(fixture)
        behavior.navigation_list = []
        append = gate.log.append

        def wrong_sha(record):
            if record["event"] == "production_option_list_evidence":
                record = {**record, "response_sha256": "a" * 64}
            append(record)

        with patch.object(gate.log, "append", side_effect=wrong_sha):
            async with gate:
                await engine.tick()
        self.assertEqual(engine.ledger.task(fixture.dataset, PERIOD)["status"], "pending")
        self.assertEqual(engine.dataset_holds()[fixture.dataset]["reason"], "unsent:" + OPTION_LIST_EMPTY_FAULT)
        self.assertFalse(engine.ledger._table_exists("production_option_list_deferrals"))

    async def test_navigation_empty_list_does_not_override_a_nonempty_preparation_list(self):
        fixture = ReviewFixture(self)
        engine, gate, behavior = await self.bind_empty_list(fixture)
        behavior.navigation_list = []
        behavior.preparation_data = [{"name": "fixture"}]
        behavior.error = None
        async with gate:
            await engine.tick()
        task = engine.ledger.task(fixture.dataset, PERIOD)
        self.assertEqual(task["status"], "saved")
        self.assertFalse(engine.ledger._table_exists("production_option_list_deferrals"))
        self.assertEqual(behavior.sent, [PAGE_CLICK, OPTION_LIST, OPTION_LIST, fixture.path])

    async def test_hl061_single_preparation_list_still_defers(self):
        fixture = ReviewFixture(self, dataset="HL061")
        engine, gate, behavior = await self.bind_empty_list(fixture)
        async with gate:
            await engine.tick()
        self.assertEqual(engine.ledger.task(fixture.dataset, PERIOD)["reason"], "option_list_empty")
        self.assertEqual(behavior.sent, [PAGE_CLICK, OPTION_LIST])

    async def test_only_the_registered_threshold_holds_the_dataset(self):
        periods = [(date.fromisoformat(PERIOD) - timedelta(days=i)).isoformat() for i in range(31)]
        fixture = ReviewFixture(self, periods=periods, budget=100)
        engine, gate, behavior = await self.bind_empty_list(fixture)
        async with gate:
            for _ in range(29):
                await engine.tick()
                self.assertEqual(engine.dataset_holds(), {})
            await engine.tick()
            hold = engine.dataset_holds()[fixture.dataset]
            self.assertEqual((hold["reason"], hold["status"], hold["streak"]), ("option_list_empty_streak", "paused", 30))
            self.assertNotIn("until", hold)
            await engine.tick()
            self.assertEqual(engine.ledger.summary()[fixture.dataset], {"deferred": 30, "pending": 1})
            self.assertEqual(behavior.sent, [PAGE_CLICK, OPTION_LIST] * 30)
            self.assertIsNone(engine.state.blocked())
            self.assertIsNone(engine.state.read("unsent_streaks"))

    async def test_saved_or_verified_empty_period_resets_the_streak(self):
        empty = {"status": 0, "data": {"records": [], "total": 0, "current": None}}
        for payload, final_state in ((None, "saved"), (empty, "empty")):
            with self.subTest(settlement=final_state):
                periods = [PERIOD, "2026-11-19", "2026-11-18"]
                fixture = ReviewFixture(self, periods=periods)
                try:
                    engine, gate, behavior = await self.bind_empty_list(fixture)
                    engine.gate_registration = replace(engine.gate_registration, production_option_list_empty_limit=2)
                    async with gate:
                        await engine.tick()
                        behavior.error, behavior.target_payload = None, payload
                        behavior.preparation_data = [{"name": "fixture"}]
                        await engine.tick()
                        self.assertEqual(engine.ledger.task(fixture.dataset, periods[1])["status"], final_state)
                        behavior.error, behavior.preparation_data = OPTION_LIST_EMPTY_FAULT, []
                        await engine.tick()
                    self.assertEqual(engine.dataset_holds(), {})
                    self.assertEqual([r[0] for r in engine.ledger.db.execute(
                        "SELECT in_streak FROM production_option_list_deferrals ORDER BY attempt_id")], [0, 1])
                finally:
                    fixture.close()

    async def test_retry_reopens_the_current_deferral_and_keeps_the_attempt_and_charge(self):
        fixture = ReviewFixture(self, scopes=[{"station": "synthetic-A"}, {"station": "synthetic-B"}])
        engine, gate, _ = await self.bind_empty_list(fixture)
        other_scope = fixture.spec.scope_items()[1][0]
        async with gate:
            await engine.tick()
            attempt = dict(engine.ledger.last_attempt("collect"))
            engine.ledger.seed(fixture.dataset, [PERIOD], scope=other_scope)
            await engine.tick()
        digest = engine.ledger.db.execute("SELECT response_sha256 FROM production_option_list_deferrals").fetchone()[0]
        fixture.attempt = attempt["id"]
        engine.release()
        self.assertEqual(fixture.review("isolated")[0], 2)
        body_path = fixture.instance / "evidence" / digest
        raw = body_path.read_bytes()
        body_path.write_bytes(raw + b"\n")
        self.assertEqual(fixture.review("retry"), (2, "", "error: review_request_evidence_mismatch\n"))
        body_path.write_bytes(raw)
        journal = fixture.instance / "evidence/production_requests.jsonl"
        records = [event for event in map(json.loads, journal.read_text().splitlines())
                   if (event.get("official_attempt_id"), event["event"]) != (fixture.attempt, "production_option_list_evidence")]
        journal.write_text("".join(json.dumps(event) + "\n" for event in records))
        self.assertEqual(fixture.review("retry"), (2, "", "error: review_request_evidence_mismatch\n"))
        # Older receipts had the single completed wire and original body, with no dated journal event.
        for event in records:
            if event.get("official_attempt_id") == fixture.attempt:
                event.pop("option_list_period", None)
        journal.write_text("".join(json.dumps(event) + "\n" for event in records))
        code, out, err = fixture.review("retry")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out)["reviewed"]["reason"], "option_list_empty")
        with closing(Ledger(fixture.database, read_only=True)) as ledger:
            task = ledger.task(fixture.dataset, PERIOD, fixture.scope)
            self.assertEqual((task["status"], task["reason"], task["attempts"]), ("pending", None, 1))
            self.assertEqual(ledger.task(fixture.dataset, PERIOD, other_scope)["status"], "deferred")
            self.assertEqual(dict(ledger.db.execute("SELECT * FROM attempts WHERE id=?", (fixture.attempt,)).fetchone()), attempt)
            self.assertEqual(ledger.attempts_since_handoff(), 4)
            self.assertFalse(ledger.consumed_identity(fixture.identity.key))
            self.assertIsNone(ledger.db.execute("SELECT 1 FROM released_attempts").fetchone())
        fixture.clock += 1
        engine, gate, _ = await self.bind_empty_list(fixture, run="option-list-repeat")
        async with gate:
            await engine.tick()
        current = engine.ledger.last_attempt("collect")["id"]
        engine.release()
        code, out, err = fixture.review("retry")
        self.assertEqual((code, err), (0, ""))
        self.assertTrue(json.loads(out)["already_reviewed"])
        with closing(Ledger(fixture.database, read_only=True)) as ledger:
            self.assertEqual(ledger.task(fixture.dataset, PERIOD, fixture.scope)["status"], "deferred")
            self.assertEqual(ledger.attempts_since_handoff(), 6)
        self.assertEqual([event["streak"] for event in map(json.loads, (fixture.state.root / "events.jsonl").read_text().splitlines())
                          if event["phase"] == "option_list_deferred"], [1, 1, 1])
        fixture.attempt = current
        self.assertEqual(fixture.review("retry")[0], 0)

    async def test_empty_list_fault_without_exact_response_uses_the_old_hold(self):
        for overrides in ({"preparation_path": None}, {"preparation_path": "/other-list"},
                          {"preparation_date": "2026-11-19"}, {"preparation_status": 201},
                          {"preparation_data": [{"name": "fixture"}]}):
            with self.subTest(overrides=overrides):
                fixture = ReviewFixture(self)
                try:
                    engine, gate, behavior = await self.bind_empty_list(fixture)
                    vars(behavior).update(overrides)
                    async with gate:
                        await engine.tick()
                    self.assertEqual(engine.ledger.task(fixture.dataset, PERIOD)["status"], "pending")
                    self.assertEqual(engine.dataset_holds()[fixture.dataset]["reason"], "unsent:" + OPTION_LIST_EMPTY_FAULT)
                    self.assertFalse(engine.ledger._table_exists("production_option_list_deferrals"))
                finally:
                    fixture.close()

    async def test_list_protection_and_incomplete_response_still_block(self):
        cases = [(status, 0, None, f"observation_http_{status}") for status in (401, 403, 412, 429)]
        cases += [(200, 401, None, "observation_business_unauthenticated"),
                  (200, 0, "incomplete", "observation_unknown_request")]
        for status, business, finish_error, reason in cases:
            with self.subTest(reason=reason):
                fixture = ReviewFixture(self)
                try:
                    engine, gate, behavior = await self.bind_empty_list(fixture)
                    behavior.navigation_list = []
                    behavior.preparation_extras = ({"payload": {"status": 0, "data": []}},)
                    behavior.preparation_status, behavior.preparation_business = status, business
                    behavior.preparation_error = finish_error
                    async with gate:
                        await engine.tick()
                    self.assertEqual(engine.ledger.last_attempt("collect")["reason"], reason)
                    self.assertEqual(engine.state.blocked()["reason"], reason)
                    self.assertEqual(engine.ledger.task(fixture.dataset, PERIOD)["status"], "pending")
                    self.assertEqual(behavior.sent, [PAGE_CLICK, OPTION_LIST, OPTION_LIST, OPTION_LIST])
                finally:
                    fixture.close()


class ProductionScopedOptionsTests(ProductionRouteFixture):
    async def bind_scoped(self, fixture, *, run="scoped-list-fixture"):
        engine, gate, behavior = await self.bind(fixture, run=run, navigation_probe=False)
        engine.policy = replace(engine.policy, response_interval_seconds=0)
        gate.interval = 0
        behavior.preparation_path = OPTION_LIST

        async def target():
            args = behavior.last_prepare
            body = {"date": args["preparePeriod"]}
            if "prepareOptionValue" in args:
                body["option"] = args["prepareOptionValue"]
            return await behavior.wire(fixture.path, body=body)

        behavior.component_wire = target
        return engine, gate, behavior

    async def test_annual_backfill_keeps_329_legacy_rows_and_only_approved_options_grow(self):
        from pmos.browser.sampling import _matches

        today = date(2026, 11, 26)
        periods = [(today - timedelta(days=i)).isoformat() for i in range(1, 330)]
        fixture = ReviewFixture(self, periods=periods, dataset="HL042")
        saved, empty, pending = periods[:3]
        with closing(Ledger(fixture.database)) as ledger:
            ledger.settle_task(fixture.dataset, saved, "saved", sha256="a" * 64)
            ledger.settle_task(fixture.dataset, empty, "empty", reason="verified_empty")
            other = replace(fixture.spec, id="HL002", path=fixture.spec.path.with_name("HL002.json"))
            other.save()
            handoff = ledger.handoff()
            ledger.extend_scope(handoff["scope"] + [other.id], handoff["seeded"], APPROVAL)
            ledger.seed(other.id, [saved])
            before_handoff = ledger.handoff()
            history = [tuple(row) for row in ledger.db.execute("SELECT * FROM tasks ORDER BY dataset,period,scope")]
        options = fixture.add_options(dated=False)
        self.assertEqual(len(periods), 329)
        self.assertEqual(fixture.spec.build(pending, {})["match_request_body"], {"date": pending})
        self.assertNotIn("prepareOptionValue", fixture.spec.build(pending, {})["prepare"][0]["args"])
        args = ("backfill-scopes", "--datasets", fixture.dataset)
        with patch("pmos.periods.today", return_value=today):
            original = tree_sha(fixture.instance)
            code, out, err = fixture.invoke(*args, "--dry-run")
            self.assertEqual((code, err), (0, ""))
            dataset = json.loads(out)["datasets"][fixture.dataset]
            self.assertEqual((dataset["first_period"], dataset["last_period"], dataset["new_tasks"]),
                             ("2026-01-01", saved, 987))
            self.assertEqual(fixture.invoke(*args)[2], "error: approval_required\n")
            with fixture.worker.open("rb") as stream:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertEqual(fixture.invoke(*args, "--approval", APPROVAL)[2],
                                 "error: production_instance_worker_owned\n")
            self.assertEqual(tree_sha(fixture.instance), original)
            code, out, err = fixture.invoke(*args, "--approval", APPROVAL)
            self.assertEqual((code, err), (0, ""))
            receipt_sha = json.loads(out)["receipt_sha256"]
            with closing(Ledger(fixture.database, read_only=True)) as ledger:
                receipt, = ledger.db.execute("SELECT receipt_json,receipt_sha256 FROM production_scope_backfills")
                self.assertEqual(hashlib.sha256(receipt["receipt_json"].encode()).hexdigest(), receipt_sha)
                self.assertEqual(json.loads(receipt["receipt_json"])["approval"], APPROVAL)
                self.assertEqual(ledger.handoff(), before_handoff)
                self.assertEqual([tuple(row) for row in ledger.db.execute(
                    "SELECT * FROM tasks WHERE scope='' ORDER BY dataset,period,scope")], history)
                for key, _ in options:
                    self.assertEqual(ledger.db.execute("SELECT COUNT(*) FROM tasks WHERE dataset=? AND scope=? AND status='pending'",
                                                       (fixture.dataset, key)).fetchone()[0], 329)
            before_repeat = tree_sha(fixture.instance)
            self.assertEqual(json.loads(fixture.invoke(*args, "--approval", APPROVAL)[1])["new_tasks"], 0)
            self.assertEqual(tree_sha(fixture.instance), before_repeat)

        engine, gate, behavior = await self.bind_scoped(fixture)
        behavior.error = None
        behavior.preparation_path = None
        spec = fixture.province.datasets()[fixture.dataset]
        legacy = task_identity(fixture.province.id, ACCOUNT, fixture.spec, pending)
        decode = unittest.mock.Mock(wraps=DECODER.decode)
        engine.decoder = SimpleNamespace(decode=decode)
        gate.page.reload = AsyncMock()
        async with gate:
            for key, values in options:
                await engine.collect(spec, pending, key)
                target = behavior.last_request
                option = values["option"]
                self.assertEqual(target["_pmos_period_matcher"], {"date": pending, "option": option})
                self.assertEqual(behavior.last_prepare["prepareOptionValue"], option)
                def matches(body):
                    return _matches(SimpleNamespace(url=fixture.province.origin + fixture.path, method="POST", post_data_json=body),
                                    gate.page, gate.page, target)
                self.assertTrue(matches({"date": pending, "option": option}))
                self.assertFalse(matches({"date": pending}))
                self.assertFalse(matches({"date": pending, "option": option + " "}))
                self.assertTrue(decode.call_args.args[1]["strict_echo"])
                self.assertEqual(decode.call_args.args[1]["_pmos_scope"], values)
                self.assertEqual(engine.ledger.task(fixture.dataset, pending, key)["status"], "saved")
            gate.page.reload.assert_not_awaited()
            await engine.collect(spec, pending)
            gate.page.reload.assert_awaited_once()
            self.assertEqual(engine.ledger.task(fixture.dataset, pending)["status"], "saved")
            self.assertEqual(behavior.last_request["_pmos_period_matcher"], {"date": pending})
            self.assertNotIn("prepareOptionValue", behavior.last_request[NAVIGATION_KEY]["binding"])
            self.assertNotIn("strict_echo", decode.call_args.args[1])
            self.assertTrue(engine.ledger.consumed_identity(legacy.key))
        records = [row for row in engine.archive.records(fixture.dataset) if row["period"] == pending]
        self.assertEqual({row["scope"] for row in records}, {"", *(key for key, _ in options)})
        self.assertEqual(len({row["path"] for row in records}), 4)  # Same synthetic bytes, separate archive slots.
        self.assertEqual(engine.ledger.task(fixture.dataset, empty)["status"], "empty")
        # A later spec edit cannot seed a newly declared option without its own receipt.
        spec.scopes.append({"option": "unapproved"})
        spec.save()
        with patch("pmos.engine.today", return_value=today + timedelta(days=1)):
            engine.seed()
        rows = engine.ledger.db.execute("SELECT scope FROM tasks WHERE dataset=? AND period=?", (fixture.dataset, today.isoformat()))
        self.assertEqual({row[0] for row in rows}, {key for key, _ in options})
        self.assertEqual(engine.ledger.db.execute("SELECT COUNT(*) FROM tasks WHERE dataset=?", (other.id,)).fetchone()[0], 1)
        stats = production.production_status(fixture.instance, fixture.province.datasets())["tasks_by_scope"][fixture.dataset]
        self.assertEqual(stats[""], {"empty": 1, "pending": 326, "saved": 2})
        self.assertTrue(all(stats[key] == {"pending": 329, "saved": 1} for key, _ in options))

    def seed_scoped(self, fixture, periods):
        options = fixture.add_options()
        with closing(Ledger(fixture.database)) as ledger:
            for scope, _ in options:
                ledger.seed(fixture.dataset, periods, scope)
        return options

    async def test_missing_option_defers_only_that_task_and_review_checks_date_and_sha(self):
        fixture = ReviewFixture(self, periods=[], dataset="HL051")
        ((missing, _), (other, matching), (third, _)) = self.seed_scoped(fixture, [PERIOD])
        engine, gate, behavior = await self.bind_scoped(fixture)
        behavior.error = OPTION_CONTROL_CHANGED  # Existing province binding does not differentiate its control errors.
        behavior.preparation_data = [{"name": matching["option"]}]
        ledger = engine.ledger
        async with gate:
            await engine.tick()
            attempt = dict(ledger.last_attempt("collect"))
            self.assertEqual((attempt["scope"], attempt["outcome"], attempt["reason"]), (missing, "not_sent", OPTION_NOT_LISTED_FAULT))
            self.assertEqual(ledger.task(fixture.dataset, PERIOD, missing)["reason"], "option_not_listed")
            self.assertEqual(ledger.task(fixture.dataset, PERIOD, other)["status"], "pending")
            self.assertEqual(behavior.sent, [OPTION_LIST])
            self.assertFalse(ledger.consumed_identity(task_identity(fixture.province.id, ACCOUNT, fixture.spec, PERIOD, missing).key))
            self.assertEqual(ledger.reopen_deferred(fixture.clock + 86400), 0)
            behavior.error = None
            await engine.tick()
            self.assertEqual(ledger.task(fixture.dataset, PERIOD, other)["status"], "saved")
        self.assertEqual(ledger.task(fixture.dataset, PERIOD, third)["status"], "pending")
        self.assertIsNone(engine.state.read("unsent_streaks"))
        self.assertEqual(engine.dataset_holds(), {})
        self.assertIsNone(engine.state.blocked())
        receipt, = ledger.db.execute("SELECT * FROM production_option_list_deferrals")
        self.assertEqual((receipt["attempt_id"], receipt["request_run"], receipt["request_sequence"], receipt["in_streak"]),
                         (attempt["id"], "scoped-list-fixture", 1, 1))
        raw = fixture.instance / "evidence" / receipt["response_sha256"]
        self.assertEqual(json.loads(raw.read_bytes()), {"status": 0, "data": [{"name": matching["option"]}]})
        self.assertEqual(ledger.attempts_since_handoff(), 3)
        engine.release()
        fixture.attempt = attempt["id"]
        journal = fixture.instance / "evidence/production_requests.jsonl"
        original = journal.read_text()
        journal.write_text(original.replace('"request_period": "2026-11-20"', '"request_period": "2026-11-19"'))
        self.assertEqual(fixture.review("retry"), (2, "", "error: review_request_evidence_mismatch\n"))
        journal.write_text(original)
        raw_body = raw.read_bytes()
        raw.write_bytes(raw_body + b"\n")
        self.assertEqual(fixture.review("retry"), (2, "", "error: review_request_evidence_mismatch\n"))
        raw.write_bytes(raw_body)
        code, output, err = fixture.review("retry")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(output)["reviewed"]["reason"], "option_not_listed")
        with closing(Ledger(fixture.database, read_only=True)) as ledger:
            self.assertEqual(ledger.task(fixture.dataset, PERIOD, missing)["status"], "pending")
            self.assertEqual(ledger.task(fixture.dataset, PERIOD, other)["status"], "saved")
            self.assertEqual(ledger.attempts_since_handoff(), 3)
            self.assertEqual(dict(ledger.db.execute("SELECT * FROM attempts WHERE id=?", (attempt["id"],)).fetchone()), attempt)

    async def test_missing_option_binds_the_preparation_list_after_navigation(self):
        fixture = ReviewFixture(self, periods=[], dataset="HL051")
        ((missing, missing_value), (_, matching), _) = self.seed_scoped(fixture, [PERIOD])
        engine, gate, behavior = await self.bind_scoped(fixture)
        behavior.navigation_list = [{"name": missing_value["option"]}]
        behavior.error = OPTION_CONTROL_CHANGED
        behavior.preparation_data = [{"name": matching["option"]}]
        async with gate:
            await engine.tick()
        attempt = engine.ledger.last_attempt("collect")
        receipt, = engine.ledger.db.execute("SELECT * FROM production_option_list_deferrals")
        self.assertEqual((attempt["scope"], receipt["request_sequence"]), (missing, 2))
        self.assertEqual(engine.ledger.task(fixture.dataset, PERIOD, missing)["reason"], "option_not_listed")
        self.assertEqual(behavior.sent, [OPTION_LIST, OPTION_LIST])
        self.assertEqual(json.loads((fixture.instance / "evidence" / receipt["response_sha256"]).read_bytes())["data"],
                         behavior.preparation_data)
        engine.release()
        fixture.attempt = attempt["id"]
        code, output, err = fixture.review("retry")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(output)["reviewed"]["reason"], "option_not_listed")

    async def test_30_distinct_missing_dates_pause_only_the_option_and_review_can_probe_it(self):
        fixture = ReviewFixture(self, periods=[], budget=200, dataset="HL052")
        periods = [(date.fromisoformat(PERIOD) - timedelta(days=i)).isoformat() for i in range(31)]
        (missing, missing_values), (sibling, sibling_values), (_, third_values) = self.seed_scoped(fixture, periods)
        engine, gate, behavior = await self.bind_scoped(fixture)
        ledger = engine.ledger
        def prepare(args):
            value = args["prepareOptionValue"]
            behavior.preparation_data = [{"name": values["option"]} for values in (sibling_values, third_values)]
            behavior.error = OPTION_NOT_LISTED_FAULT if value == missing_values["option"] else None

        behavior.prepare_callback = prepare
        async with gate:
            for _ in range(87):  # 29 periods, each with one miss and two successful siblings.
                await engine.tick()
            self.assertFalse(ledger._table_exists("production_option_scope_holds"))
            await engine.tick()
            held, = ledger.db.execute("SELECT * FROM production_option_scope_holds")
            self.assertEqual((held["dataset"], held["scope"]), (fixture.dataset, missing))
            fixture.attempt = held["attempt_id"]
            for _ in range(4):
                await engine.tick()
            self.assertEqual(ledger.task(fixture.dataset, periods[-1], sibling)["status"], "saved")
            self.assertEqual(ledger.task(fixture.dataset, periods[-1], missing)["status"], "pending")
            self.assertEqual(engine.dataset_holds(), {})
            self.assertIsNone(engine.state.read("unsent_streaks"))
            await engine.tick()
            self.assertEqual(engine.state.read("status")["phase"], "waiting_task_review")
        self.assertIsNone(engine.state.blocked())
        stopped_at = engine.clock()
        engine.release()
        self.assertEqual(fixture.review("retry")[0], 0)
        fixture.clock = stopped_at + 1
        engine, gate, behavior = await self.bind_scoped(fixture, run="scoped-list-retry")
        behavior.error = None
        behavior.preparation_data = [{"name": missing_values["option"]}]
        async with gate:
            await engine.tick()
            self.assertEqual(engine.ledger.task(fixture.dataset, periods[-2], missing)["status"], "saved")
            self.assertIsNone(engine.ledger.db.execute("SELECT 1 FROM production_option_scope_holds").fetchone())
            self.assertEqual(engine._next_pending_task(fixture.spec, None)["scope"], missing)

    async def test_missing_option_requires_an_exact_complete_list_and_preserves_protection(self):
        for overrides, expected in (
            ({"preparation_date": "2026-11-19"}, "hold"),
            ({"preparation_data": [{"unexpected": "other"}]}, "hold"),
            ({"preparation_data": [{"name": "other"}, {"name": "other"}]}, "hold"),
            ({"preparation_data": None}, "hold"),  # Replace with a list containing the exact requested option.
            ({"preparation_status": 429}, "observation_http_429"),
            ({"preparation_error": "incomplete"}, "observation_unknown_request"),
            ({"preparation_data": [], "error": OPTION_LIST_EMPTY_FAULT}, "option_list_empty"),
        ):
            with self.subTest(overrides=overrides):
                fixture = ReviewFixture(self, periods=[], dataset="HL051")
                try:
                    (key, values), *_ = self.seed_scoped(fixture, [PERIOD])
                    engine, gate, behavior = await self.bind_scoped(fixture)
                    behavior.error = OPTION_CONTROL_CHANGED
                    behavior.preparation_data = [{"name": "other"}]
                    vars(behavior).update(overrides)
                    if behavior.preparation_data is None:
                        behavior.preparation_data = [{"name": values["option"]}]
                    async with gate:
                        await engine.tick()
                    task = engine.ledger.task(fixture.dataset, PERIOD, key)
                    if expected == "option_list_empty":
                        self.assertEqual((task["status"], task["reason"]), ("deferred", expected))
                    else:
                        self.assertEqual(task["status"], "pending")
                        self.assertFalse(engine.ledger._table_exists("production_option_list_deferrals"))
                        if expected == "hold":
                            self.assertIsNone(engine.state.blocked())
                            self.assertEqual(engine.dataset_holds()[fixture.dataset]["reason"], "unsent:" + OPTION_CONTROL_CHANGED)
                        else:
                            self.assertEqual(engine.state.blocked()["reason"], expected)
                    self.assertEqual(behavior.sent, [OPTION_LIST])
                finally:
                    fixture.close()


class ProductionPreparationTests(ProductionRouteFixture):
    async def test_heilongjiang_option_prepare_faults_are_unsent_after_a_finished_list(self):
        for reason in ("heilongjiang_query_option_list_not_confirmed", "heilongjiang_query_option_control_changed",
                       "heilongjiang_query_view_changed"):
            with self.subTest(reason=reason):
                fixture = ReviewFixture(self)
                try:
                    engine, gate, behavior = await self.bind(fixture)
                    behavior.preparation_path = OPTION_LIST
                    behavior.error = reason
                    async with gate:
                        await engine.tick()
                    attempt = engine.ledger.last_attempt("collect")
                    self.assertEqual((attempt["outcome"], attempt["reason"]), ("not_sent", reason))
                    self.assertFalse(engine.ledger.consumed_identity(fixture.identity.key))
                    self.assertEqual(engine.ledger.task(fixture.dataset, PERIOD)["status"], "pending")
                    self.assertEqual(behavior.sent, [PAGE_CLICK, OPTION_LIST])
                    self.assertIsNone(engine.state.blocked())
                    hold, = engine.dataset_holds().values()
                    self.assertEqual(hold["reason"], "unsent:" + reason)
                finally:
                    fixture.close()

    async def test_heilongjiang_target_start_timeout_is_unsent_and_rejects_a_late_target(self):
        fixture = ReviewFixture(self)
        engine, gate, behavior = await self.bind(fixture)
        gate.navigation_registration = replace(gate.navigation_registration,
                                               production_target_start_timeout_seconds=0.03)
        gate.interval = 0
        engine.policy = replace(engine.policy, response_interval_seconds=0)
        native = engine.transport.native
        late = {}

        async def invoke(request):
            await native.select_frame(request)

            async def send_late_target():
                await asyncio.sleep(0.06)
                answer = Response(status=200, payload={"status": 0, "data": {"records": [], "total": 0}})
                answer.headers = {"content-type": "application/json"}
                target = Request(fixture.province.origin + fixture.path, response=answer)
                target.frame = gate.page
                route = Route(target, before=lambda: behavior.sent.append(fixture.path))
                late["route"] = route
                await gate.page.context.handler(route)

            late["task"] = asyncio.create_task(send_late_target())

        native.invoke = invoke
        async with gate:
            await asyncio.wait_for(engine.tick(), 2)
            attempt = engine.ledger.last_attempt("collect")
            self.assertEqual((attempt["outcome"], attempt["reason"]), ("not_sent", "production_target_not_sent"))
            self.assertIsNone(engine.state.blocked())
            self.assertEqual(engine.ledger.task(fixture.dataset, PERIOD)["status"], "pending")
            self.assertFalse(gate.target_sent)
            await late["task"]
        self.assertEqual(late["route"].continue_calls, 0)
        self.assertEqual(late["route"].abort_calls, 1)
        self.assertNotIn(fixture.path, behavior.sent)

    async def test_heilongjiang_target_started_before_limit_keeps_the_normal_response_timeout(self):
        fixture = ReviewFixture(self)
        engine, gate, behavior = await self.bind(fixture)
        gate.navigation_registration = replace(gate.navigation_registration,
                                               production_target_start_timeout_seconds=0.03)
        gate.interval = 0
        engine.policy = replace(engine.policy, response_interval_seconds=0)
        native = engine.transport.native

        async def invoke(request):
            frame = await native.select_frame(request)
            gate.expect(frame, request)
            answer = Response(status=200, payload={"status": 0,
                                                    "data": {"records": [{"value": 1}], "total": 1, "current": None}},
                              hold=True)
            answer.headers = {"content-type": "application/json"}
            target = Request(fixture.province.origin + fixture.path, response=answer)
            target.frame = gate.page
            route = Route(target, before=lambda: behavior.sent.append(fixture.path))

            async def serve():
                await gate.page.context.handler(route)

            async def release():
                await asyncio.sleep(0.08)
                answer.ended.set()

            asyncio.create_task(serve())
            asyncio.create_task(release())

        native.invoke = invoke
        async with gate:
            await asyncio.wait_for(engine.tick(), 2)
        attempt = engine.ledger.last_attempt("collect")
        self.assertEqual(attempt["outcome"], "success")
        self.assertIsNone(engine.state.blocked())
        self.assertEqual(engine.ledger.task(fixture.dataset, PERIOD)["status"], "saved")
        self.assertIn(fixture.path, behavior.sent)

    async def test_heilongjiang_preparation_failure_cools_down_and_same_task_runs_again(self):
        fixture = ReviewFixture(self)
        engine, gate, behavior = await self.bind(fixture)
        async with gate:
            await engine.tick()
            attempt = engine.ledger.last_attempt("collect")
            self.assertEqual((attempt["outcome"], attempt["reason"]), ("not_sent", HL_REASON))
            self.assertFalse(engine.ledger.consumed_identity(fixture.identity.key))
            self.assertFalse(engine.ledger.consumed(fixture.dataset, PERIOD))
            self.assertEqual(engine.ledger.task(fixture.dataset, PERIOD)["status"], "pending")
            self.assertEqual(engine.ledger.attempts_since_handoff(), 1)
            self.assertEqual(behavior.sent, [PAGE_CLICK])
            self.assertIsNone(engine.state.blocked())
            hold, = engine.dataset_holds().values()
            self.assertEqual((hold["reason"], hold["streak"]), ("unsent:" + HL_REASON, 1))
            await engine.tick()
            self.assertEqual(engine.ledger.last_attempt("collect")["id"], attempt["id"])
            fixture.clock = hold["until"] + 1
            behavior.error = None
            await engine.tick()
        self.assertEqual(behavior.sent, [PAGE_CLICK, PAGE_CLICK, fixture.path])
        self.assertEqual(engine.ledger.task(fixture.dataset, PERIOD)["status"], "saved")

    async def test_heilongjiang_sent_target_failure_remains_consumed(self):
        fixture = ReviewFixture(self)
        engine, gate, behavior = await self.bind(fixture)
        behavior.error, behavior.status = None, 403
        async with gate:
            await engine.tick()
        self.assertIn(fixture.path, behavior.sent)
        self.assertEqual(engine.ledger.last_attempt("collect")["outcome"], "failed")
        self.assertTrue(engine.ledger.consumed_identity(fixture.identity.key))
        self.assertEqual(engine.state.blocked()["reason"], "observation_http_403")

    async def test_jilin_default_query_prevents_unsent_even_before_explicit_target(self):
        fixture = ReviewFixture(self, "jilin")
        engine, gate, behavior = await self.bind(fixture, default=True)
        async with gate:
            await engine.tick()
        self.assertFalse(gate.target_sent)
        self.assertIn(fixture.path, behavior.sent)
        self.assertEqual(engine.ledger.last_attempt("collect")["outcome"], "failed")
        self.assertEqual(engine.state.blocked()["reason"], JL_REASON)

    async def test_jilin_scope_rejection_requires_the_explicit_abort_and_no_target_send(self):
        for evidence in ("explicit_abort", "missing_abort", "sent_default"):
            with self.subTest(evidence=evidence):
                fixture = ReviewFixture(self, "jilin")
                engine, gate, behavior = await self.bind(fixture, default=evidence == "sent_default")
                behavior.error = None
                select_frame = engine.transport.native.select_frame
                append = gate.log.append

                async def bind_period(request):
                    frame = await select_frame(request)
                    request["match_request_body"] = {"date": PERIOD}
                    return frame

                def record(event):
                    if not (evidence == "missing_abort" and event["event"] == "business_aborted"):
                        append(event)

                engine.transport.native.select_frame = bind_period
                try:
                    with patch.object(gate.log, "append", side_effect=record):
                        async with gate:
                            await engine.tick()
                            self.assertEqual(gate.closed, evidence != "explicit_abort")
                    attempt = engine.ledger.last_attempt("collect")
                    self.assertEqual(attempt["reason"], REQUEST_OUTSIDE_SCOPE)
                    self.assertFalse(gate.target_sent)
                    if evidence == "explicit_abort":
                        self.assertEqual(attempt["outcome"], "not_sent")
                        self.assertEqual(engine.dataset_holds()[fixture.dataset]["streak"], 1)
                        self.assertIsNone(engine.state.blocked())
                        self.assertFalse(engine.ledger.consumed_identity(fixture.identity.key))
                    else:
                        self.assertEqual(attempt["outcome"], "failed")
                        self.assertTrue(engine.ledger.consumed_identity(fixture.identity.key))
                        self.assertEqual(engine.state.blocked()["reason"], REQUEST_OUTSIDE_SCOPE)
                        self.assertEqual(engine.dataset_holds(), {})
                finally:
                    engine.release()
                    fixture.close()


class ProductionLegacyDefaultTests(ProductionRouteFixture):
    hl030_target = "/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport031"

    async def _legacy_fixture(self, dataset="HL030", **kwargs):
        fixture = ReviewFixture(self, dataset=dataset, **kwargs)
        fixture.add_options(dated=False)
        engine, gate, behavior = await self.bind(fixture)
        engine.policy = replace(engine.policy, response_interval_seconds=0)
        gate.interval = 0
        gate.page.is_detached = lambda: False
        return fixture, engine, gate, behavior

    def diagnostics(self, fixture):
        journal = fixture.instance / "evidence/production_requests.jsonl"
        return [event for line in journal.read_text().splitlines()
                if (event := json.loads(line))["event"].startswith("production_legacy_default_")]

    def attach_entry_observer(self, gate):
        page = gate.page
        page.main_frame = page
        session = CDPSession(page)
        send = session.send

        async def cdp(method, params=None):
            if method == "Page.getFrameTree":
                return {"frameTree": {"frame": {"id": "main", "loaderId": "old", "url": page.url}}}
            return await send(method, params)

        session.send = cdp

    def use_native_entry(self, engine, gate):
        native = engine.transport.native
        select_frame = native.select_frame

        async def select(request):
            entry = gate.origin + request[NAVIGATION_KEY]["entry"]
            if gate.page.url != entry:
                async with gate.navigation("entry", request):
                    await gate.open_entry(gate.page, entry)
            return await select_frame(request)

        native.select_frame = select

    async def test_legacy_default_reload_and_goto_get_the_same_registered_wait(self):
        for same_entry in (True, False):
            with self.subTest(same_entry=same_entry):
                fixture, engine, gate, behavior = await self._legacy_fixture(target_path=self.hl030_target)
                try:
                    gate.timeout = 180
                    self.attach_entry_observer(gate)
                    self.use_native_entry(engine, gate)
                    page = gate.page
                    entry = page.url
                    if not same_entry:
                        page.url = gate.origin + "/previous/#/fixture"

                    async def goto(url, **_):
                        page.url = url

                    async def send_target():
                        await behavior.wire(fixture.path, body={"date": fixture.period})

                    page.reload, page.goto = AsyncMock(), AsyncMock(side_effect=goto)
                    behavior.error, behavior.component_wire = None, send_target
                    async with guard_browser(page, gate), gate, asyncio.timeout(2):
                        with (patch.object(production.EntryRemount, "reload", autospec=True) as reload,
                              patch.object(gate, "wait_operation", wraps=gate.wait_operation) as wait):
                            reload.return_value = None
                            await engine.tick()
                        self.assertEqual(wait.await_args.kwargs["extra_preparation_seconds"], 430)
                        self.assertEqual(engine.transport._target_start_timeout(), 120)
                        if same_entry:
                            reload.assert_awaited_once()
                            self.assertEqual(reload.await_args.args[1:4], (page, 600, 600))
                            page.goto.assert_not_awaited()
                        else:
                            reload.assert_not_awaited()
                            page.reload.assert_not_awaited()
                            page.goto.assert_awaited_once_with(entry, wait_until="domcontentloaded", timeout=600_000)

                    attempt = engine.ledger.last_attempt("collect")
                    self.assertEqual((attempt["scope"], attempt["outcome"]), ("", "success"))
                    self.assertEqual(behavior.sent, [PAGE_CLICK, fixture.path])
                finally:
                    engine.release()
                    fixture.close()

    async def test_legacy_entry_timeout_records_only_pending_owned_scripts_before_drain(self):
        for same_entry in (True, False):
            with self.subTest(same_entry=same_entry):
                fixture, engine, gate, behavior = await self._legacy_fixture(target_path=self.hl030_target)
                try:
                    gate.timeout = .02
                    gate.navigation_registration = replace(gate.navigation_registration,
                                                           production_legacy_default_remount_max_seconds=.12)
                    self.attach_entry_observer(gate)
                    self.use_native_entry(engine, gate)
                    page = gate.page
                    entry = page.url
                    if not same_entry:
                        page.url = gate.origin + "/previous/#/fixture"
                    child = SimpleNamespace(page=page)
                    requests = []

                    def start(path, *, frame=page, kind="script", origin=gate.origin):
                        request = Request(origin + path, resource_type=kind, method="GET",
                                          body={"private_body": "do not retain"})
                        request.frame = frame
                        requests.append(request)
                        page.context.emit("request", request)
                        return request

                    async def drain_after_timeout(request):
                        await asyncio.sleep(.002)
                        page.context.emit("requestfailed", request)

                    async def load_entry(*, wait_until, timeout):
                        self.assertEqual(wait_until, "domcontentloaded")
                        page.url = entry
                        # No byte-progress receipts. The portal is still loading
                        # when it reaches the old request timeout.
                        first = start("/portal/js/private_file.js?private_query=hidden#private_fragment")
                        await asyncio.sleep(.04)
                        self.assertFalse(gate.closed)
                        start("/report/js/private_child.js", frame=child)
                        start("/portal/js/another.js")
                        start("/static;private_parameter/js/private_file.js")
                        finished = start("/finished/js/bundle.js")
                        failed = start("/failed/js/bundle.js")
                        start("/stylesheet/css/styles.css", kind="stylesheet")
                        start("/other/page/bundle.js", frame=SimpleNamespace(page=object()))
                        start("/external/js/bundle.js", origin="https://other.invalid")
                        page.context.emit("requestfinished", finished)
                        page.context.emit("requestfailed", failed)
                        if same_entry:
                            self.assertAlmostEqual(timeout, 1120)
                            await asyncio.Future()  # The managed reload supplies the deadline.
                        else:
                            self.assertAlmostEqual(timeout, 120)
                            await asyncio.sleep(timeout / 1000 - .04)
                            gate._spawn(drain_after_timeout(first))
                            raise TimeoutError("private browser error")

                    async def goto(url, **kwargs):
                        self.assertEqual(url, entry)
                        await load_entry(**kwargs)

                    page.reload, page.goto = AsyncMock(side_effect=load_entry), AsyncMock(side_effect=goto)
                    async with guard_browser(page, gate), gate, asyncio.timeout(2):
                        await engine.tick()

                    attempt = engine.ledger.last_attempt("collect")
                    self.assertEqual((attempt["outcome"], attempt["reason"]), ("not_sent", production.TARGET_NOT_SENT))
                    self.assertEqual(behavior.sent, [])
                    self.assertEqual(engine.ledger.attempts_since_handoff(), 0)
                    self.assertIsNone(engine.state.blocked())
                    failure, = [event for event in self.diagnostics(fixture)
                                if event["event"] == "production_legacy_default_target_not_sent"]
                    self.assertEqual((failure["official_attempt_id"], failure["unplanned_requests"]), (attempt["id"], 0))
                    self.assertEqual(failure["pending_static_scripts"], 4)
                    self.assertEqual(failure["pending_static_path_prefixes"], ["/portal/js/…", "/report/js/…", "/…"])
                    for private in ("body", "query", "private_", "hidden", "another.js", "https://"):
                        self.assertNotIn(private, json.dumps(failure))
                finally:
                    engine.release()
                    fixture.close()

    async def test_other_remounts_keep_their_existing_browser_timeouts(self):
        for province, event, timeout, maximum in (
                ("heilongjiang", "production_option_list_retry_remount", 180, 360),
                ("heilongjiang", "production_directory_default_remount", 180, 360),
                ("heilongjiang", "production_directory_configuration_remount", 180, 360),
                ("jilin", production.LEGACY_DEFAULT_REMOUNT, 45, None)):
            with self.subTest(province=province, event=event):
                fixture = ReviewFixture(self, province)
                try:
                    engine, gate, _ = await self.bind(fixture)
                    gate.timeout = timeout
                    self.attach_entry_observer(gate)
                    page = gate.page
                    entry = fixture.spec.request["frame"]
                    request = {**fixture.spec.request, NAVIGATION_KEY: {"dataset": fixture.dataset, "entry": entry}}
                    page.reload, page.goto = AsyncMock(), AsyncMock()
                    gate.attempt = gate.log.attempt = 1
                    # Even if another branch from the same province is in use,
                    # the general entry timer must not pick up the legacy cap.
                    rules = registration(province)
                    if event == production.LEGACY_DEFAULT_REMOUNT:
                        gate.legacy_default_remount = production.LegacyDefaultRemountTrace(
                            1, frozenset({fixture.path}), entry_max_seconds=rules.production_legacy_default_remount_max_seconds)
                    async with guard_browser(page, gate), gate, asyncio.timeout(2):
                        await engine.transport._remount_entry(request, event)
                        page.url = gate.origin + "/previous"
                        async with gate.navigation("entry", request):
                            await gate.open_entry(page, gate.origin + entry)
                    page.reload.assert_awaited_once()
                    browser_timeout = timeout if maximum is None else maximum + 1
                    self.assertAlmostEqual(page.reload.await_args.kwargs["timeout"], browser_timeout * 1000)
                    page.goto.assert_awaited_once_with(gate.origin + entry, wait_until="domcontentloaded", timeout=timeout * 1000)
                finally:
                    engine.release()
                    fixture.close()

    async def test_hl030_remounts_before_querying_the_legacy_default_after_a_channel(self):
        fixture, engine, gate, behavior = await self._legacy_fixture(target_path=self.hl030_target)
        # Model a page that retains both channel fields until its entry reloads.
        fields = {"corridor": "synthetic corridor", "dataType": "synthetic type"}
        templates = {key: "{scope[" + key + "]}" for key in fields}
        request = deepcopy(fixture.spec.request)
        request["match_request_body"]["mdate"] = "{date}"
        prepare = deepcopy(request["prepare"])
        prepare[0]["args"]["prepareChannelScope"] = templates
        spec = replace(fixture.spec, request=request, scopes=[fields], scoped_request={
            "prepare": prepare, "match_request_body": {**request["match_request_body"], **templates}})
        spec.save()
        scope, _ = spec.scope_items()[0]
        engine.ledger.seed(fixture.dataset, [fixture.period], scope=scope)
        selected, bodies = {}, []
        gate.page.reload = AsyncMock(side_effect=lambda **_: selected.clear())
        behavior.prepare_callback = lambda args: selected.update(args.get("prepareChannelScope", {}))

        async def send_target():
            body = {"date": fixture.period, "mdate": fixture.period, **selected}
            bodies.append(body)
            await behavior.wire(fixture.path, body=body)

        behavior.component_wire = send_target
        behavior.error = None
        async with gate:
            await asyncio.wait_for(engine.collect(spec, fixture.period, scope), 2)
            self.assertTrue(behavior.last_request["_production_static_option"])
            self.assertEqual(selected, fields)
            gate.page.reload.assert_not_awaited()
            await asyncio.wait_for(engine.collect(spec, fixture.period, ""), 2)

        attempt = engine.ledger.last_attempt("collect")
        self.assertEqual((attempt["scope"], attempt["outcome"]), ("", "success"))
        gate.page.reload.assert_awaited_once()
        dates = {"date": fixture.period, "mdate": fixture.period}
        self.assertEqual(bodies, [{**dates, **fields}, dates])
        diagnostics = self.diagnostics(fixture)
        self.assertEqual([event["event"] for event in diagnostics], [
            "production_legacy_default_remount", "production_legacy_default_remount_returned",
            "production_legacy_default_invoke_started", "production_legacy_default_invoke_finished",
        ])
        self.assertTrue(all(event["official_attempt_id"] == attempt["id"] for event in diagnostics))

    async def test_hl060_legacy_default_keeps_the_remount_path(self):
        fixture, engine, gate, behavior = await self._legacy_fixture("HL060")
        gate.page.reload = AsyncMock()

        async def send_target():
            await behavior.wire(fixture.path, body={"date": fixture.period})

        behavior.component_wire = send_target
        behavior.error = None
        async with gate:
            await asyncio.wait_for(engine.tick(), 2)

        attempt = engine.ledger.last_attempt("collect")
        self.assertEqual((attempt["outcome"], attempt["reason"]), ("success", None))
        self.assertEqual(gate.page.reload.await_count, 1)
        self.assertEqual([event["event"] for event in self.diagnostics(fixture)], [
            "production_legacy_default_remount", "production_legacy_default_remount_returned",
            "production_legacy_default_invoke_started", "production_legacy_default_invoke_finished",
        ])
        engine.release()
        fixture.close()

    async def test_hl030_remount_failures_defer_with_only_completed_auxiliary_requests(self):
        # Synthetic traffic modeled on #32614 and #32108. The latter had eight
        # extra requests after the leaf stage, including the member form calls.
        target = self.hl030_target
        tree = "/px-common-authcenter/auth/v2/menu/tree"
        dialog = "/px-service-omemberregister-sncyh/powerUser/showSelfDisciplineDialog"
        page_view = "/px-gateway/GatewayConfig/recordPageViews"
        entry_start = (
            "/px-common-authority/marketMapping/selectByCondition", "/px-common-habit/user/menu/default",
            "/px-common-mpush/message/log/queryByUserId", "/px-common-authcenter/sys/user/currentUser/get",
            tree, dialog, tree, tree,
        )
        entry_checks = ("/px-common-authcenter/auth/v2/isRegisterCsg",
                        "/px-common-authcenter/pxSysUserMembersType/queryMembersType")
        leaf_paths = (page_view, target + "CorridorList", target + "DataTypeList")
        member_paths = (
            page_view, "/px-service-omemberregister/getApplication/queryMarketId",
            "/px-service-imembershare/configRegister/queryConfigByCode",
            "/px-service-omemberregister/members-formal/queryThisMembersId",
            "/px-service-imembershare/configRegister/queryConfigByCode",
            "/px-service-imembershare/configRegister/queryValueByCodeNotErrorInfo",
            "/px-service-omemberregister/MmMouldController/queryNewMouldEdition", page_view,
        )
        for incident, late_paths in ((32614, ()), (32108, member_paths)):
            with self.subTest(incident=incident):
                entry_paths = entry_start + (entry_checks[::-1] if late_paths else entry_checks)
                fixture, engine, gate, behavior = await self._legacy_fixture(target_path=target)
                try:
                    gate.navigation_registration = replace(gate.navigation_registration,
                                                           production_target_start_timeout_seconds=.01)

                    async def reload_entry(**_):
                        for path in entry_paths:
                            await behavior.wire(path, business=303 if path == dialog else 0)

                    async def load_leaf():
                        for path in (*leaf_paths, target):
                            await behavior.wire(path)

                    async def late_requests_without_target():
                        for path in late_paths:
                            await behavior.wire(path + "?sensitive_query_value=fixture", body={"sensitive_body_value": "fixture"})

                    gate.page.reload = AsyncMock(side_effect=reload_entry)
                    behavior.leaf_wire, behavior.component_wire = load_leaf, late_requests_without_target
                    behavior.error = None
                    async with gate:
                        await asyncio.wait_for(engine.tick(), 2)
                        self.assertEqual(gate.browser_guard_redirects, 0)
                        self.assertIsNone(gate.failed_request)
                        self.assertIsNone(gate.error)

                    attempt = engine.ledger.last_attempt("collect")
                    self.assertEqual((attempt["outcome"], attempt["reason"]), ("not_sent", production.TARGET_NOT_SENT))
                    ledger_rows = engine.ledger.db.execute(
                        "SELECT path,outcome,charged,http_status,reason FROM production_requests WHERE attempt_id=? ORDER BY sequence",
                        (attempt["id"],)).fetchall()
                    self.assertEqual([tuple(row) for row in ledger_rows], [
                        *((path, "finished", 1, 200, None) for path in (*entry_paths, PAGE_CLICK, *leaf_paths)),
                        (target, "not_sent", 0, None, "production_navigation_default_not_sent"),
                        *((path, "finished", 1, 200, None) for path in late_paths),
                    ])
                    task = engine.ledger.task(fixture.dataset, fixture.period, "")
                    self.assertEqual((task["status"], task["reason"]),
                                     ("deferred", production.LEGACY_DEFAULT_UNSENT_DEFERRED))
                    self.assertFalse(engine.ledger.consumed_identity(fixture.identity.key))
                    self.assertIsNone(engine.state.read("unsent_streaks"))
                    self.assertEqual(engine.dataset_holds(), {})
                    diagnostics = self.diagnostics(fixture)
                    self.assertEqual([event["event"] for event in diagnostics], [
                        "production_legacy_default_remount", "production_legacy_default_remount_returned",
                        "production_legacy_default_invoke_started", "production_legacy_default_invoke_finished",
                        "production_legacy_default_target_not_sent",
                    ])
                    remount, _, finished, unsent = diagnostics[1:]
                    self.assertEqual([event["stage"] for event in diagnostics[1:]], ["entry", "invoke", "invoke", "target_start"])
                    self.assertTrue(all(event["official_attempt_id"] == attempt["id"] for event in diagnostics))
                    self.assertEqual({key: remount[key] for key in ("closed", "refusal", "same_route", "report_frame_exists", "report_frame_unique")},
                                     dict(closed=False, refusal=False, same_route=True, report_frame_exists=True, report_frame_unique=True))
                    self.assertEqual((finished["outcome"], finished["fault_code"]), ("returned", None))
                    self.assertEqual(unsent["unplanned_requests"], len(late_paths))
                    self.assertEqual(unsent["unplanned_path_prefixes"], [
                        "/px-gateway/GatewayConfig/…", "/px-service-imembershare/configRegister/…",
                        "/px-service-omemberregister/MmMouldController/…", "/px-service-omemberregister/getApplication/…",
                        "/px-service-omemberregister/members-formal/…",
                    ] if late_paths else [])
                    if late_paths:
                        self.assertIs(type(unsent["first_unplanned_ms"]), int)
                        self.assertGreaterEqual(unsent["first_unplanned_ms"], 0)
                    else:
                        self.assertIsNone(unsent["first_unplanned_ms"])
                    encoded = json.dumps(diagnostics)
                    for private in ("sensitive_query_value", "sensitive_body_value", "queryMarketId", "queryConfigByCode"):
                        self.assertNotIn(private, encoded)
                finally:
                    engine.release()
                    fixture.close()

    async def test_legacy_default_preparation_failure_records_only_safe_facts(self):
        for reason in ("heilongjiang_query_component_missing", "prepare_step_timeout"):
            with self.subTest(reason=reason):
                fixture, engine, gate, behavior = await self._legacy_fixture()
                gate.page.reload = AsyncMock()
                behavior.error = reason
                evaluate = gate.page.evaluate

                async def with_component_snapshot(script, args=None):
                    if script == PREPARE_SCRIPT and reason == "prepare_step_timeout":
                        raise TimeoutError("private browser error")
                    if script == LEGACY_COMPONENT_FACTS:
                        return {"mount_ready": False, "visible_target_component_count": 0,
                                "component_view_id_matches_menu": False,
                                "body": {"secret": "raw_body"}, "query": "raw_query", "menu": "raw_menu",
                                "visible_view_component_counts": {"PrivateName": 1}}
                    return await evaluate(script, args)

                gate.page.evaluate = with_component_snapshot
                try:
                    async with gate:
                        await engine.tick()
                    attempt = engine.ledger.last_attempt("collect")
                    self.assertEqual((attempt["outcome"], attempt["reason"]), ("not_sent", reason))
                    _, _, _, finished, failed = self.diagnostics(fixture)
                    self.assertEqual((finished["event"], finished["outcome"], finished["fault_code"]),
                                     ("production_legacy_default_invoke_finished", "failed", reason))
                    expected = {"at": failed["at"], "run": "prep-fixture", "official_attempt_id": attempt["id"],
                                "event": "production_legacy_default_preparation_failed", "stage": "prepare_component",
                                "fault_code": reason, "mount_ready": False, "model_checked": False,
                                "menu_matches_view": False, "component_view_id_matches_menu": False,
                                "visible_target_component_count": 0, "report_frame_exists": True,
                                "report_frame_unique": True}
                    if reason == "prepare_step_timeout":
                        expected.update(pending_static_scripts=0, pending_static_path_prefixes=[])
                    self.assertEqual(failed, expected)
                finally:
                    engine.release()
                    fixture.close()

    async def test_legacy_default_unsent_pauses_only_the_item_and_requires_review(self):
        fixture, engine, gate, behavior = await self._legacy_fixture()
        gate.page.reload = AsyncMock()
        gate.navigation_registration = replace(gate.navigation_registration,
                                               production_target_start_timeout_seconds=.01)
        begin_operation = gate.begin_operation

        def begin_with_allowed_navigation_status(*args, **kwargs):
            begin_operation(*args, **kwargs)
            # HL030's entry emits the registered 303 business status. It is
            # tolerated navigation traffic, not a protection failure.
            gate._navigation_status_count = 1

        gate.begin_operation = begin_with_allowed_navigation_status
        behavior.component_wire = lambda: asyncio.sleep(0)
        behavior.error = None
        streaks = {fixture.dataset: 1, "another_table": 2}
        engine.state.write("unsent_streaks", streaks)
        option_scope, _ = fixture.spec.scope_items()[0]
        ledger = engine.ledger
        async with gate:
            for day in range(3):
                if day:
                    fixture.clock += 86400
                    engine._seeded_on = None
                await asyncio.wait_for(engine.tick(), 2)
                task = ledger.task(fixture.dataset, fixture.period, "")
                reason = production.LEGACY_DEFAULT_UNSENT_DEFERRED if day < 2 else LEGACY_DEFAULT_UNSENT_PAUSED
                self.assertEqual((task["status"], task["reason"]), ("deferred", reason))
                self.assertEqual(engine.state.read("unsent_streaks"), streaks)
                self.assertEqual(engine.dataset_holds(), {})

            self.assertEqual([event["event"] for event in self.diagnostics(fixture)], [
                "production_legacy_default_remount", "production_legacy_default_remount_returned",
                "production_legacy_default_invoke_started", "production_legacy_default_invoke_finished",
                "production_legacy_default_target_not_sent",
            ])  # Days 2 and 3 did not remount.
            attempts = ledger.db.execute("SELECT id,outcome,reason FROM attempts WHERE dataset=? ORDER BY id",
                                         (fixture.dataset,)).fetchall()
            self.assertEqual([(row["outcome"], row["reason"]) for row in attempts], [
                ("not_sent", production.TARGET_NOT_SENT), ("not_sent", production.TARGET_NOT_SENT),
                ("not_sent", production.TARGET_NOT_SENT),
            ])
            fixture.attempt = attempts[-1]["id"]
            state_events = map(json.loads, (engine.state.root / "events.jsonl").read_text().splitlines())
            escalation, = [event for event in state_events if event["phase"] == "production_legacy_default_unsent_escalated"]
            self.assertEqual((escalation["alert"], escalation["streak"], escalation["scope"], escalation["attempt"]),
                             (True, 3, "", fixture.attempt))
            self.assertNotIn("next_beijing_date", escalation)

            async def send_scoped_target():
                request = behavior.last_request
                if not request.get("_production_legacy_default"):
                    await behavior.wire(fixture.path, body=dict(request["match_request_body"]))

            behavior.component_wire = send_scoped_target
            ledger.seed(fixture.dataset, [fixture.period], scope=option_scope)
            await asyncio.wait_for(engine.tick(), 2)
            self.assertEqual(ledger.task(fixture.dataset, fixture.period, option_scope)["status"], "saved")
            fixture.clock += 86400
            self.assertEqual(ledger.reopen_deferred(engine.clock()), 0)
            self.assertEqual(ledger.task(fixture.dataset, fixture.period)["reason"], LEGACY_DEFAULT_UNSENT_PAUSED)
            self.assertIsNone(engine.state.blocked())
            self.assertEqual(engine.dataset_holds(), {})

        engine.release()
        self.assertEqual(fixture.review(RELEASE_LEGACY_DEFAULT, approval=" "), (2, "", "error: approval_required\n"))
        code, output, error = fixture.invoke("review-attempt", str(attempts[0]["id"]), "--decision", RELEASE_LEGACY_DEFAULT,
                                             "--approval", APPROVAL)
        self.assertEqual((code, output, error), (2, "", "error: review_attempt_not_latest\n"))
        code, output, error = fixture.review(RELEASE_LEGACY_DEFAULT)
        self.assertEqual((code, error), (0, ""))
        reviewed = json.loads(output)["reviewed"]
        self.assertEqual((reviewed["attempt"], reviewed["dataset"], reviewed["period"], reviewed["scope"]),
                         (fixture.attempt, fixture.dataset, fixture.period, ""))
        with closing(Ledger(fixture.database, read_only=True)) as ledger:
            task = ledger.task(fixture.dataset, fixture.period)
            self.assertEqual((task["status"], task["reason"], task["attempts"]), ("pending", None, 3))
            self.assertEqual(ledger.task(fixture.dataset, fixture.period, option_scope)["status"], "saved")
            receipt, = ledger.db.execute("SELECT * FROM production_attempt_reviews")
            self.assertEqual((receipt["attempt_id"], receipt["decision"], receipt["approval"]),
                             (fixture.attempt, RELEASE_LEGACY_DEFAULT, APPROVAL))
            self.assertEqual(json.loads(receipt["details_json"]), reviewed)
            self.assertFalse(ledger.consumed_identity(fixture.identity.key))
            self.assertEqual(ledger.db.execute("SELECT COUNT(*) FROM released_attempts").fetchone()[0], 0)
            self.assertEqual(ledger.attempts_since_handoff(), 5)  # Four leaf calls plus the channel query.

    async def test_legacy_default_site_protection_does_not_qualify_for_deferral(self):
        fixture, engine, gate, behavior = await self._legacy_fixture()
        gate.page.reload = AsyncMock()
        behavior.error = None
        behavior.component_wire = lambda: behavior.wire("/px-fixture/side/request", status=429)
        async with gate:
            await engine.tick()
        self.assertEqual(engine.state.blocked()["reason"], "observation_http_429")
        self.assertIsNone(engine.state.read(production.LEGACY_DEFAULT_RETRY_STATE))
        task = engine.ledger.task(fixture.dataset, fixture.period)
        self.assertEqual((task["status"], task["reason"]), ("pending", None))

    async def test_legacy_default_rules_do_not_change_unregistered_tables(self):
        for province, dataset in (("jilin", "fixture"), ("heilongjiang", "HL060")):
            with self.subTest(province=province), closing(ReviewFixture(self, province, dataset=dataset)) as fixture:
                if province == "heilongjiang":
                    fixture.add_options(dated=False)
                engine, gate, behavior = await self.bind(fixture)
                gate.page.reload = AsyncMock()
                gate.page.is_detached = lambda: False
                gate.navigation_registration = replace(gate.navigation_registration, production_target_start_timeout_seconds=.01)
                behavior.component_wire = lambda: asyncio.sleep(0)
                behavior.error = None
                async with gate:
                    await asyncio.wait_for(engine.tick(), 2)
                self.assertEqual(engine.dataset_holds()[dataset]["reason"], "unsent:production_target_not_sent")
                self.assertIsNone(engine.state.read(production.LEGACY_DEFAULT_RETRY_STATE))
                if province == "jilin":
                    self.assertEqual(self.diagnostics(fixture), [])
                else:
                    attempt = engine.ledger.last_attempt("collect")
                    engine.release()
                    fixture.attempt = attempt["id"]
                    self.assertEqual(fixture.review(RELEASE_LEGACY_DEFAULT),
                                     (2, "", "error: reviewable_legacy_default_attempt_required\n"))

    async def test_legacy_default_unsent_does_not_stop_another_scope(self):
        fixture, engine, gate, behavior = await self._legacy_fixture()
        option_scope, _ = fixture.spec.scope_items()[0]
        engine.ledger.seed(fixture.dataset, [fixture.period], scope=option_scope)
        gate.navigation_registration = replace(gate.navigation_registration,
                                               production_target_start_timeout_seconds=.01)

        async def send_scoped_target():
            request = behavior.last_request
            if not request.get("_production_legacy_default"):
                await behavior.wire(fixture.path, body=dict(request["match_request_body"]))

        behavior.component_wire = send_scoped_target
        behavior.error = None
        async with gate:
            await asyncio.wait_for(engine.tick(), 2)
            await asyncio.wait_for(engine.tick(), 2)

        self.assertEqual(engine.ledger.task(fixture.dataset, fixture.period, "")["reason"],
                         "production_legacy_default_unsent_deferred")
        self.assertEqual(engine.ledger.task(fixture.dataset, fixture.period, option_scope)["status"], "saved")
        self.assertIsNone(engine.state.read("unsent_streaks"))
        self.assertIsNone(engine.state.read("dataset_holds"))
        engine.release()
        fixture.close()



class ProductionDirectoryTests(ProductionRouteFixture):
    async def bind_directory(self, fixture):
        engine, gate, behavior = await self.bind(fixture, navigation_probe=False)
        engine.policy = replace(engine.policy, response_interval_seconds=0)
        gate.interval = 0
        behavior.error = None
        behavior.preparation_path = DIRECTORY_CONFIG
        return engine, gate, behavior

    def evidence(self, fixture, event):
        journal = fixture.instance / "evidence/production_requests.jsonl"
        return [entry for entry in map(json.loads, journal.read_text().splitlines()) if entry["event"] == event]

    async def test_configuration_then_two_defaults_then_the_explicit_query(self):
        fixture = ReviewFixture(self, directory=True)
        engine, gate, behavior = await self.bind_directory(fixture)
        behavior.preparation_defaults = 2
        async with gate:
            await engine.tick()
            self.assertFalse(gate.closed)
        self.assertEqual(behavior.sent, [DIRECTORY_CONFIG, DIRECTORY_TARGET])
        self.assertEqual(engine.ledger.task(fixture.dataset, fixture.period)["status"], "saved")
        self.assertEqual(engine.ledger.attempts_since_handoff(), 2)
        self.assertIsNone(fixture.state.blocked())
        aborted = self.evidence(fixture, "business_aborted")
        self.assertEqual([(e["sequence"], e["path"], e["reason"], e["outcome"]) for e in aborted],
                         [(i, DIRECTORY_TARGET, INITIAL_DEFAULT, "not_sent") for i in (2, 3)])
        fields = ("operation_phase", "frame_matches", "sequence", "target_selected")
        rejections = self.evidence(fixture, "production_dataset_request_rejected")
        self.assertEqual([tuple(e[key] for key in fields) for e in rejections],
                         [("preparation", None, 2, False), ("preparation", None, 3, False)])

    async def test_duplicate_while_the_selected_target_waits_requires_both_aborts(self):
        for missing_abort in (False, True):
            with self.subTest(missing_abort=missing_abort), closing(ReviewFixture(self, directory=True)) as fixture:
                engine, gate, behavior = await self.bind_directory(fixture)
                append = gate.log.append

                def log(event):
                    if not (missing_abort and event["event"] == "business_aborted" and event["sequence"] == 2):
                        append(event)

                async def pair():
                    async with gate._serial:
                        selected = asyncio.create_task(behavior.wire(DIRECTORY_TARGET))
                        await asyncio.sleep(0)
                        self.assertEqual(gate.target_sequence, 2)
                        self.assertFalse(gate.target_sent)
                        duplicate = await behavior.wire(DIRECTORY_TARGET)
                    self.assertEqual((await selected).abort_calls, 1)
                    self.assertEqual(duplicate.abort_calls, 1)

                behavior.component_wire = pair
                try:
                    with patch.object(gate.log, "append", side_effect=log):
                        async with gate:
                            await engine.tick()
                            self.assertEqual(gate.closed, missing_abort)
                    attempt = engine.ledger.last_attempt("collect")
                    self.assertEqual(attempt["reason"], REQUEST_OUTSIDE_SCOPE)
                    self.assertEqual(attempt["outcome"], "failed" if missing_abort else "not_sent")
                    self.assertEqual(engine.ledger.consumed_identity(fixture.identity.key), missing_abort)
                    self.assertEqual(behavior.sent, [DIRECTORY_CONFIG])
                    self.assertEqual(engine.ledger.attempts_since_handoff(), 1)
                    self.assertEqual(engine.ledger.task(fixture.dataset, fixture.period)["status"], "pending")
                    if missing_abort:
                        self.assertEqual(fixture.state.blocked()["reason"], REQUEST_OUTSIDE_SCOPE)
                    else:
                        self.assertIsNone(fixture.state.blocked())
                        self.assertEqual(engine.dataset_holds()[fixture.dataset]["streak"], 1)
                    rejection, = self.evidence(fixture, "production_dataset_request_rejected")
                    self.assertEqual((rejection["operation_phase"], rejection["frame_matches"],
                                      rejection["sequence"], rejection["target_selected"]), ("call", True, 3, True))
                finally:
                    engine.release()

    async def test_duplicate_after_target_send_keeps_the_existing_scope_stop(self):
        fixture = ReviewFixture(self, directory=True)
        engine, gate, behavior = await self.bind_directory(fixture)

        async def pair():
            await behavior.wire(DIRECTORY_TARGET)
            await behavior.wire(DIRECTORY_TARGET)

        behavior.component_wire = pair
        async with gate:
            await engine.tick()
            self.assertTrue(gate.closed)
            self.assertEqual(gate.reason, REQUEST_OUTSIDE_SCOPE)
        self.assertEqual(behavior.sent, [DIRECTORY_CONFIG, DIRECTORY_TARGET])
        self.assertTrue(engine.ledger.consumed_identity(fixture.identity.key))
        self.assertEqual(engine.ledger.last_attempt("collect")["outcome"], "success")
        abort, = self.evidence(fixture, "business_aborted")
        self.assertEqual((abort["sequence"], abort["reason"]), (3, REQUEST_OUTSIDE_SCOPE))

    async def test_configuration_429_still_blocks_the_province(self):
        fixture = ReviewFixture(self, directory=True)
        engine, gate, behavior = await self.bind_directory(fixture)
        behavior.preparation_status = 429
        behavior.preparation_defaults = 2
        async with gate:
            await engine.tick()
        self.assertEqual(behavior.sent, [DIRECTORY_CONFIG])
        self.assertEqual(engine.ledger.last_attempt("collect")["outcome"], "failed")
        self.assertEqual(fixture.state.blocked()["reason"], "observation_http_429")


class ProductionUnsentReviewTests(ProductionRouteFixture):
    def failed_attempt(self, fixture, *, auxiliary_path=DIRECTORY_CONFIG, http=200, complete=True, business="0"):
        fixture.clock = time.time() - 12
        with closing(Ledger(fixture.database, clock=lambda: fixture.clock)) as ledger:
            if fixture.dataset == "HL080":
                ledger.not_sent(ledger.begin("keepalive"), "fixture_unsent")
                ledger.db.execute("UPDATE sqlite_sequence SET seq=12230 WHERE name='attempts'")
            fixture.attempt = ledger.begin("collect", fixture.dataset, fixture.period, fixture.attempt_scope,
                                           identity=fixture.identity)
            log = ProductionLog(ledger, "historical-unsent")
            log.attempt = fixture.attempt
            log.append({"event": "business_request", "sequence": 590, "method": "POST", "path": auxiliary_path})
            fixture.clock += 0.2
            log.append({"event": "business_response", "sequence": 590, "outcome": "finished", "http_status": http,
                        "business_status": business, "headers_received": True, "finish_confirmed": True,
                        "response_complete": complete, "stage": "classify"})
            log.append({"event": "observation_stopped", "reason": REQUEST_OUTSIDE_SCOPE, "needs_review": False})
            for sequence in (591, 592):
                log.append({"event": "business_aborted", "sequence": sequence, "method": "POST", "path": fixture.path,
                            "reason": REQUEST_OUTSIDE_SCOPE, "outcome": "not_sent"})
            ledger.finish(fixture.attempt, "failed", reason=REQUEST_OUTSIDE_SCOPE)
        fixture.state.block(REQUEST_OUTSIDE_SCOPE, category="unknown", dataset=fixture.dataset, keepalive_allowed=False)

    def assert_refused(self, fixture, reason):
        before = tree_sha(fixture.instance)
        self.assertEqual(fixture.review_unsent(), (2, "", f"error: {reason}\n"))
        self.assertEqual(tree_sha(fixture.instance), before)

    async def test_12231_releases_consumed_identity_and_original_block_without_refunding_budget(self):
        fixture = ReviewFixture(self, directory=True)
        self.failed_attempt(fixture)
        self.assertEqual(fixture.attempt, 12231)
        fixture.state.clear_block(REQUEST_OUTSIDE_SCOPE)
        fixture.clock += 1
        engine, gate, behavior = await self.bind(fixture, run="before-review", navigation_probe=False)
        async with gate:
            await engine.tick()
        self.assertEqual(behavior.sent, [])
        self.assertEqual(fixture.state.blocked()["reason"], CONSUMED_IDENTITY)
        # Exercise the older consumed block without identity fields, using the prior unknown block.
        fixture.state.remove("page_cursor")
        other_hold = {"reason": "manual_pause", "status": "paused"}
        fixture.state.write("dataset_holds", {fixture.dataset: {"reason": CONSUMED_IDENTITY, "status": "paused",
                                                                 "attempt": fixture.attempt}, "HL081": other_hold})
        ledger = engine.ledger
        attempts = list(map(tuple, ledger.db.execute("SELECT * FROM attempts ORDER BY id")))
        requests = list(map(tuple, ledger.db.execute("SELECT * FROM production_requests ORDER BY sequence")))
        task = dict(ledger.task(fixture.dataset, fixture.period))
        journal = fixture.instance / "evidence/production_requests.jsonl"
        original_journal = journal.read_bytes()
        ledger.db.execute("""CREATE TABLE production_attempt_reviews (
            attempt_id INTEGER PRIMARY KEY REFERENCES attempts(id),
            decision TEXT NOT NULL CHECK(decision IN ('retry','isolated','recollect-after-relogin')),
            approval TEXT NOT NULL, reviewed_at TEXT NOT NULL,
            details_json TEXT NOT NULL, block_json TEXT NOT NULL)""")
        engine.release()

        code, output, error = fixture.review_unsent()
        self.assertEqual((code, error), (0, ""))
        result = json.loads(output)
        self.assertEqual(result["block_cleared"], CONSUMED_IDENTITY)
        self.assertTrue(result["hold_released"])
        self.assertEqual(fixture.state.read("dataset_holds"), {"HL081": other_hold})
        self.assertIsNone(fixture.state.blocked())
        review = result["reviewed"]
        self.assertEqual((review["target_not_sent"], review["navigation_requests"]), (2, 1))
        self.assertEqual(journal.read_bytes(), original_journal)
        with closing(Ledger(fixture.database, read_only=True, immutable=True)) as ledger:
            self.assertFalse(ledger.consumed_identity(fixture.identity.key))
            self.assertEqual(ledger.attempts_since_handoff(), 1)
            self.assertEqual(list(map(tuple, ledger.db.execute("SELECT * FROM production_requests ORDER BY sequence"))), requests)
            self.assertEqual(list(map(tuple, ledger.db.execute("SELECT * FROM attempts ORDER BY id"))), attempts)
            self.assertEqual(dict(ledger.task(fixture.dataset, fixture.period)), task)
            self.assertEqual(tuple(ledger.db.execute("SELECT decision,approval FROM production_attempt_reviews").fetchone()),
                             ("release-unsent", APPROVAL))
        code, output, error = fixture.review_unsent()
        self.assertEqual((code, error), (0, ""))
        self.assertTrue(json.loads(output)["already_reviewed"])

        fixture.clock += 1
        engine, gate, behavior = await self.bind(fixture, run="after-review", navigation_probe=False)
        behavior.error = None
        async with gate:
            await engine.tick()
        self.assertEqual(behavior.sent, [DIRECTORY_TARGET])
        self.assertEqual(engine.ledger.task(fixture.dataset, fixture.period)["status"], "saved")
        self.assertEqual(engine.ledger.attempts_since_handoff(), 2)

    def test_jilin_can_review_and_only_the_attributable_state_is_cleared(self):
        fixture = ReviewFixture(self, "jilin")
        self.failed_attempt(fixture)
        unrelated_hold = {"reason": CONSUMED_IDENTITY, "status": "paused", "attempt": fixture.attempt + 1}
        fixture.state.write("dataset_holds", {fixture.dataset: unrelated_hold})
        code, output, error = fixture.review_unsent()
        self.assertEqual((code, error), (0, ""))
        result = json.loads(output)
        self.assertEqual(result["block_cleared"], REQUEST_OUTSIDE_SCOPE)
        self.assertFalse(result["hold_released"])
        self.assertEqual(fixture.state.read("dataset_holds")[fixture.dataset], unrelated_hold)
        self.assertFalse(production.registration("jilin").production_suppress_initial_defaults)

    def test_refuses_sent_targets_incomplete_or_non_200_auxiliaries_and_protections(self):
        cases = ({"auxiliary_path": DIRECTORY_TARGET}, {"complete": False}, {"http": 201}, {"http": 302},
                 {"http": 401}, {"http": 403}, {"http": 412}, {"http": 429}, {"business": "40302"})
        for evidence in cases:
            with self.subTest(evidence=evidence), closing(ReviewFixture(self, directory=True)) as fixture:
                self.failed_attempt(fixture, **evidence)
                self.assert_refused(fixture, "review_request_evidence_mismatch")

    def test_refuses_an_unsettled_request_running_worker_or_newer_attempt(self):
        fixture = ReviewFixture(self, directory=True)
        self.failed_attempt(fixture)
        with fixture.worker.open("rb") as descriptor:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assert_refused(fixture, "production_instance_worker_owned")
        with closing(Ledger(fixture.database)) as ledger:
            ledger.db.execute("UPDATE production_requests SET outcome='pending',ended_at=NULL WHERE sequence=590")
            self.assert_refused(fixture, "production_unsettled_requires_review")
            ledger.db.execute("UPDATE production_requests SET outcome='finished',ended_at=started_at WHERE sequence=590")
            ledger.db.execute("INSERT INTO attempts(kind,dataset,period,scope,started_at,finished_at,outcome) "
                              "SELECT kind,dataset,period,scope,finished_at,finished_at,'not_sent' FROM attempts WHERE id=?",
                              (fixture.attempt,))
            ledger.db.execute("INSERT INTO attempt_identities SELECT attempt_id+1,identity_key,identity_json "
                              "FROM attempt_identities WHERE attempt_id=?", (fixture.attempt,))
            self.assert_refused(fixture, "review_attempt_not_latest")

    def test_refuses_mismatched_journal_or_site_protection_even_if_ledger_is_clean(self):
        fixture = ReviewFixture(self, directory=True)
        self.failed_attempt(fixture)
        journal = fixture.instance / "evidence/production_requests.jsonl"
        events = list(map(json.loads, journal.read_text().splitlines()))
        for records in (events[:1] + events[2:],
                        [{**events[0], "official_attempt_id": fixture.attempt - 1}, *events[1:]],
                        [{**events[0], "run": "wrong-run"}, *events[1:]],
                        [*events, events[0]],
                        [*events, {**events[2], "reason": "observation_captcha", "needs_review": True}]):
            journal.write_text("".join(json.dumps(event) + "\n" for event in records))
            self.assert_refused(fixture, "review_request_evidence_mismatch")


class ProductionEntryGuardReviewTests(ProductionRouteFixture):
    def historical_entry_failure(self, fixture, number, *, path="/", trigger="heilongjiang_portal_reentry"):
        fixture.clock = time.time() - 0.5
        fields = {"dataset": fixture.dataset, "stage": "entry", "navigation_stage": "entry"}
        with closing(Ledger(fixture.database, clock=lambda: fixture.clock)) as ledger:
            ledger.not_sent(ledger.begin("keepalive"), "fixture_unsent")
            ledger.db.execute("UPDATE sqlite_sequence SET seq=? WHERE name='attempts'", (number - 1,))
            fixture.attempt = ledger.begin("collect", fixture.dataset, fixture.period, fixture.attempt_scope,
                                           identity=fixture.identity)
            log = ProductionLog(ledger, "historical-entry-guard")
            log.attempt = fixture.attempt
            log.append({"event": "production_navigation_intent", **fields})
            log.append({"event": trigger, **fields})
            for action in ("request", "response"):
                log.append({"event": action, "category": "static", "path": path, **fields,
                            **({"method": "GET"} if action == "request" else {"http_status": 200})})
            log.append({"event": "observation_stopped", "reason": GUARD_FAILED, "needs_review": True,
                        "source": "browser_guard", **fields})
            log.append({"event": GUARD_FAILED, "guard_phase": "allow", "cdp_method": "Fetch.continueRequest",
                        "request_id": "fixture-private-cdp-id", "error_type": "Error", "stop_reason": None,
                        "stop_sequence": None, **fields})
            log.append({"event": "response", "category": "static", "path": "/late.js", "http_status": 200, **fields})
            ledger.finish(fixture.attempt, "failed", reason=GUARD_FAILED)
        return log.path

    def assert_refused(self, fixture, reason):
        before = tree_sha(fixture.instance)
        self.assertEqual(fixture.review_unsent(), (2, "", f"error: {reason}\n"))
        self.assertEqual(tree_sha(fixture.instance), before)

    async def test_26986_releases_one_scoped_identity_then_resident_collects_it(self):
        fixture = ReviewFixture(self, dataset="HL022", period="2026-11-23",
                                scopes=[{"choice": "fixture-one"}, {"choice": "fixture-two"}])
        journal = self.historical_entry_failure(fixture, 26986)
        original_journal = journal.read_bytes()
        other_scope = fixture.spec.scope_items()[1][0]
        other_identity = task_identity(fixture.province.id, ACCOUNT, fixture.spec, fixture.period, other_scope)
        with closing(Ledger(fixture.database)) as ledger:
            ledger.seed(fixture.dataset, [fixture.period], scope=other_scope)
            sibling = ledger.begin("collect", fixture.dataset, fixture.period, other_scope, identity=other_identity)
            ledger.finish(sibling, "failed", reason=GUARD_FAILED)
            ledger.settle_task(fixture.dataset, fixture.period, "failed", scope=other_scope, reason=GUARD_FAILED)
            old_attempts = list(map(tuple, ledger.db.execute("SELECT * FROM attempts ORDER BY id")))
        engine, gate, behavior = await self.bind(fixture, run="before-entry-review", navigation_probe=False)
        async with gate:
            await engine.tick()
        self.assertEqual(behavior.sent, [])
        self.assertEqual(fixture.state.blocked()["reason"], CONSUMED_IDENTITY)
        engine.release()

        hold_reason = "consumed_identity_review_26986"
        code, _, error = fixture.invoke("hold-dataset", fixture.dataset, "--reason", hold_reason, "--approval", APPROVAL)
        self.assertEqual((code, error), (0, ""))
        holds, block = fixture.state.read("dataset_holds"), fixture.state.blocked()
        # The offline command records the release, and leaves operator state to its own commands.
        for repeated in (False, True):
            code, output, error = fixture.review_unsent()
            self.assertEqual((code, error), (0, ""))
            result = json.loads(output)
            self.assertEqual(result["already_reviewed"], repeated)
            self.assertIsNone(result["block_cleared"])
            self.assertFalse(result["hold_released"])
            self.assertNotIn("fixture-private-cdp-id", output)
        receipt = result["reviewed"]
        self.assertEqual((receipt["attempt"], receipt["dataset"], receipt["period"], receipt["scope"], receipt["identity_key"]),
                         (26986, fixture.dataset, fixture.period, fixture.scope, fixture.identity.key))
        proof = receipt["entry_guard"]
        self.assertEqual((proof["production_request_rows"], proof["stop_line"], proof["failure_line"], proof["error_category"]),
                         (0, 5, 6, None))
        self.assertRegex(proof["attempt_events_sha256"], r"\A[0-9a-f]{64}\Z")
        self.assertEqual(fixture.state.read("dataset_holds"), holds)
        self.assertEqual(fixture.state.blocked(), block)
        self.assertTrue(journal.read_bytes().startswith(original_journal))
        with closing(Ledger(fixture.database, read_only=True, immutable=True)) as ledger:
            self.assertEqual(list(map(tuple, ledger.db.execute("SELECT * FROM attempts ORDER BY id"))), old_attempts)
            self.assertEqual(list(map(tuple, ledger.db.execute("SELECT attempt_id FROM released_attempts"))), [(26986,)])
            self.assertEqual(ledger.db.execute("SELECT COUNT(*) FROM production_attempt_reviews").fetchone()[0], 1)
            self.assertEqual(ledger.attempts_since_handoff(), 0)
            self.assertFalse(ledger.consumed_identity(fixture.identity.key))
            self.assertTrue(ledger.consumed_identity(other_identity.key))

        self.assertEqual(fixture.ack(CONSUMED_IDENTITY)[0], 0)
        self.assertEqual(fixture.invoke("release-hold", fixture.dataset, "--reason", hold_reason, "--approval", APPROVAL)[0], 0)
        fixture.clock += 2
        engine, gate, behavior = await self.bind(fixture, run="after-entry-review", navigation_probe=False)
        behavior.error = None
        async with gate:
            await engine.tick()
        self.assertEqual(behavior.sent, [fixture.path])
        self.assertIsNone(fixture.state.blocked())
        self.assertEqual(engine.ledger.task(fixture.dataset, fixture.period, fixture.scope)["status"], "saved")
        self.assertEqual(engine.ledger.task(fixture.dataset, fixture.period, other_scope)["status"], "failed")

    def test_other_entry_remounts_have_the_same_legacy_review_path(self):
        for dataset, period, number, path, trigger in (
                ("HL060", "2026-02-11", 27479, "/", "production_legacy_default_remount"),
                ("HL179", "2026-11-24", 27482, "/pxf-settlement-outnetpub/", "production_directory_configuration_remount")):
            with self.subTest(dataset=dataset), closing(ReviewFixture(
                    self, dataset=dataset, period=period, directory=dataset == "HL179")) as fixture:
                self.historical_entry_failure(fixture, number, path=path, trigger=trigger)
                code, output, error = fixture.review_unsent()
                self.assertEqual((code, error), (0, ""))
                receipt = json.loads(output)["reviewed"]
                self.assertEqual((receipt["attempt"], receipt["entry_guard"]["production_request_rows"],
                                  receipt["entry_guard"]["error_category"]), (number, 0, None))

    def test_refuses_any_request_ledger_row(self):
        fixture = ReviewFixture(self, dataset="HL022")
        self.historical_entry_failure(fixture, 26986)
        with closing(Ledger(fixture.database, clock=lambda: fixture.clock)) as ledger:
            log = ProductionLog(ledger, "historical-entry-guard")
            log.attempt = fixture.attempt
            log.append({"event": "business_request", "sequence": 1, "method": "POST", "path": PAGE_CLICK})
            self.assert_refused(fixture, "production_unsettled_requires_review")
            log.append({"event": "business_response", "sequence": 1, "outcome": "finished", "http_status": 200})
            self.assert_refused(fixture, "review_entry_guard_requests_present")

    def test_refuses_matching_original(self):
        fixture = ReviewFixture(self, dataset="HL022")
        self.historical_entry_failure(fixture, 26986)
        Archive(fixture.instance / "responses", fixture.province.id).store(
            fixture.dataset, fixture.period, b"fixture only", ".bin", scope=f"attempt_{fixture.attempt}")
        self.assert_refused(fixture, "review_attempt_original_exists")

    def test_refuses_conflicting_journal_evidence_even_with_zero_request_rows(self):
        fixture = ReviewFixture(self, dataset="HL022")
        journal = self.historical_entry_failure(fixture, 26986)
        events = list(map(json.loads, journal.read_text().splitlines()))
        stop, guard, late = events[-3:]
        cases = [(4, stop | {"reason": "observation_unknown_request"}, "review_entry_guard_stop_mismatch"),
                 (4, stop | {"source": "request_handler"}, "review_entry_guard_stop_mismatch"),
                 (5, guard | {"stage": "leaf", "navigation_stage": "leaf"}, "review_entry_guard_stage_mismatch"),
                 (5, guard | {"cdp_method": "Fetch.failRequest"}, "review_entry_guard_method_mismatch"),
                 (5, guard | {"error_category": "session_closed"}, "review_entry_guard_error_category"),
                 (5, guard | {"at": "invalid"}, "review_request_evidence_mismatch"),
                 (6, late | {"event": "business_request", "path": fixture.path}, "review_entry_guard_target_request"),
                 (6, late | {"event": "business_request", "path": PAGE_CLICK}, "review_entry_guard_business_request"),
                 (6, late | {"category": "other"}, "review_entry_guard_route_unknown"),
                 (6, stop, "review_entry_guard_stop_mismatch")]
        cases.extend((6, late | {"http_status": status}, "review_entry_guard_site_protection") for status in (401, 403, 412, 429))
        cases.extend((6, stop | {"reason": reason}, "review_entry_guard_site_protection")
                     for reason in ("observation_captcha", "observation_rate_limited"))
        for index, event, reason in cases:
            with self.subTest(event=event):
                changed = [*events[:index], event, *events[index + 1:]]
                journal.write_text("".join(json.dumps(record) + "\n" for record in changed))
                self.assert_refused(fixture, reason)


class EntryReloadReviewTests(unittest.TestCase):
    decision = "release-entry-reload"
    auxiliary = "/px-service-imembershare/configRegister/queryConfigByCode"

    def interrupted(self, fixture, *, cancelled=False, charge_path=None):
        fixture.attempt = 27809
        start = datetime(2026, 11, 26, 15, 28, 31, tzinfo=timezone.utc)
        now = start.timestamp()
        navigation = "b" * 32
        reason = production.CANCELLED_BY_NAVIGATION if cancelled else "observation_unknown_request"
        with closing(Ledger(fixture.database, clock=lambda: now)) as ledger:
            ledger.not_sent(ledger.begin("probe"), "fixture_setup")
            ledger.db.execute("UPDATE sqlite_sequence SET seq=27808 WHERE name='attempts'")
            ledger.begin("collect", fixture.dataset, fixture.period, fixture.attempt_scope, identity=fixture.identity)
            log = ProductionLog(ledger, "entry-reload-review")
            log.attempt = fixture.attempt

            def record(offset, name, **fields):
                nonlocal now
                moment = start + timedelta(milliseconds=offset)
                now = moment.timestamp()
                log.append({"at": moment.isoformat(timespec="milliseconds"), "event": name, **fields})

            record(954, "request", category="background", method="POST", path="/px-gateway/systemTime/getSystemTime")
            record(1042, "business_request", path=charge_path or self.auxiliary, method="POST", sequence=35)
            record(1087, "production_navigation_intent", navigation_stage="entry",
                   **({"navigation_id": navigation} if cancelled else {}))
            record(1088, "production_directory_configuration_remount", navigation_stage="entry")
            record(1359, "observation_stopped", reason="sampling_browser_guard_request_gone", needs_review=False)
            for index in range(11):
                record(1364 + index, "business_aborted", path="/fixture/other", method="POST", sequence=36 + index,
                       outcome="not_sent", reason="sampling_browser_guard_request_gone")
            if cancelled:
                record(1380, "production_entry_navigation_committed", navigation_stage="entry", navigation_id=navigation)
                record(1381, "business_response", sequence=35, outcome=reason, reason=reason, response_complete=False,
                       navigation_cancellation={"navigation_id": navigation, "signal": "network_canceled", "target": False})
                record(1382, "observation_stopped", reason=reason, needs_review=False)
                ledger.finish(fixture.attempt, "failed", reason=reason)
                ledger.settle_task(fixture.dataset, fixture.period, "failed", scope=fixture.scope, reason=f"{reason}:27809")
            else:
                record(1390, "response", category="background", http_status=200, business_status="0",
                       path="/px-gateway/systemTime/getSystemTime")
                record(181042, "observation_stopped", reason=reason, needs_review=True)
                record(181043, "business_response", sequence=35, outcome="unknown", reason=reason, response_complete=False)
                ledger.finish(fixture.attempt, "unknown", reason=reason)
        return log.path

    def test_27809_releases_only_its_page_and_keeps_the_charged_request_and_hold(self):
        fixture = ReviewFixture(self, directory=True, dataset="HL250")
        journal = self.interrupted(fixture)
        fixture.state.block("observation_unknown_request", category="unknown", keepalive_allowed=False)
        hold_reason = "unknown_request_review_27809"
        self.assertEqual(fixture.invoke("hold-dataset", fixture.dataset, "--reason", hold_reason, "--approval", APPROVAL)[0], 0)
        self.assertEqual(fixture.ack("observation_unknown_request")[0], 0)
        hold = fixture.state.read("dataset_holds")
        with closing(Ledger(fixture.database)) as ledger:
            other = task_identity(fixture.province.id, ACCOUNT, fixture.spec, fixture.period, fixture.scope, page=2)
            sibling = ledger.begin("collect", fixture.dataset, fixture.period, collection_page_scope(fixture.scope, 2), identity=other)
            ledger.finish(sibling, "failed", reason="fixture_other_page")
            requests = list(map(tuple, ledger.db.execute("SELECT * FROM production_requests ORDER BY sequence")))
            budget = ledger.attempts_since_handoff()
        before = journal.read_bytes()
        for repeated in (False, True):
            code, output, error = fixture.review(self.decision)
            self.assertEqual((code, error), (0, ""))
            result = json.loads(output)
            self.assertIsNone(result["block_cleared"])
            self.assertEqual(result["already_reviewed"], repeated)
        proof = result["reviewed"]["entry_reload"]
        self.assertEqual((proof["entry_intent_line"], proof["sequence"], proof["charged"], proof["request_rows"], proof["target_sent"]),
                         (3, 35, 1, 12, 0))
        self.assertEqual(result["reviewed"]["identity_key"], fixture.identity.key)
        self.assertEqual(fixture.state.read("dataset_holds"), hold)
        self.assertEqual(journal.read_bytes(), before)
        with closing(Ledger(fixture.database, read_only=True, immutable=True)) as ledger:
            self.assertFalse(ledger.consumed_identity(fixture.identity.key))
            self.assertTrue(ledger.consumed_identity(other.key))
            self.assertEqual(ledger.attempts_since_handoff(), budget)
            self.assertEqual(list(map(tuple, ledger.db.execute("SELECT * FROM production_requests ORDER BY sequence"))), requests)
            self.assertEqual(ledger.db.execute("SELECT outcome FROM attempts WHERE id=27809").fetchone()[0], "unknown")

    def test_confirmed_non_target_cancellation_can_be_reviewed(self):
        fixture = ReviewFixture(self, directory=True, dataset="HL250")
        self.interrupted(fixture, cancelled=True)
        code, output, error = fixture.review(self.decision)
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(json.loads(output)["reviewed"]["entry_reload"]["signal"], "network_canceled")
        with closing(Ledger(fixture.database, read_only=True, immutable=True)) as ledger:
            task = ledger.task(fixture.dataset, fixture.period, fixture.scope)
            self.assertEqual((task["status"], task["reason"], task["attempts"]), ("pending", None, 1))

    def test_refuses_missing_timing_untracked_business_protection_or_another_charge(self):
        fixture = ReviewFixture(self, directory=True, dataset="HL250")
        journal = self.interrupted(fixture)
        records = list(map(json.loads, journal.read_text().splitlines()))
        prior = records[2]["at"]
        later = records[4]["at"]
        for events in (records[:2] + records[3:],
                       [*records[:2], {**records[2], "at": records[1]["at"]}, *records[3:]],
                       [*records[:2], {**records[2], "at": later, "navigation_stage": "leaf"}, *records[3:]],
                       [{**records[0], "http_status": 429}, *records[1:]],
                       [*records, {**records[-1], "event": "untracked_business_response", "at": prior}],
                       [*records, records[1]]):
            journal.write_text("".join(json.dumps(event) + "\n" for event in events))
            self.assert_refused(fixture)
        journal.write_text("".join(json.dumps(event) + "\n" for event in records))
        with closing(Ledger(fixture.database)) as ledger:
            ledger.db.execute("UPDATE production_requests SET charged=1 WHERE sequence=46")
        self.assert_refused(fixture)

    def test_refuses_a_charged_target(self):
        fixture = ReviewFixture(self, directory=True, dataset="HL250")
        self.interrupted(fixture, charge_path=fixture.path)
        self.assert_refused(fixture)

    def assert_refused(self, fixture):
        before = tree_sha(fixture.instance)
        self.assertEqual(fixture.review(self.decision), (2, "", "error: review_request_evidence_mismatch\n"))
        self.assertEqual(tree_sha(fixture.instance), before)


class ProductionReviewTests(unittest.TestCase):
    def invoke(self, fixture, decision="retry", approval=APPROVAL):
        return fixture.review(decision, approval)

    def assert_refused(self, fixture, reason):
        before = tree_sha(fixture.instance)
        self.assertEqual(self.invoke(fixture), (2, "", f"error: {reason}\n"))
        self.assertEqual(tree_sha(fixture.instance), before)

    def test_retry_releases_attempt_8_and_keeps_every_request_and_budget(self):
        fixture = ReviewFixture(self)
        self.assertEqual(fixture.historical_failure(identity_block=True), 8)
        fixture.state.set_control(stop_all=True)
        with closing(Ledger(fixture.database, read_only=True, immutable=True)) as ledger:
            requests = [tuple(row) for row in ledger.db.execute("SELECT * FROM production_requests ORDER BY sequence")]
            attempt = tuple(ledger.last_attempt("collect"))
            self.assertTrue(ledger.consumed_identity(fixture.identity.key))
        code, out, err = self.invoke(fixture)
        self.assertEqual((code, err), (0, ""))
        result = json.loads(out)
        self.assertEqual(result["reviewed"]["navigation_requests"], 11)
        self.assertEqual(result["block_cleared"], "consumed_identity_requires_review")
        self.assertTrue(fixture.state.control()["stop_all"])
        self.assertIsNone(fixture.state.blocked())
        with closing(Ledger(fixture.database, read_only=True, immutable=True)) as ledger:
            self.assertFalse(ledger.consumed_identity(fixture.identity.key))
            self.assertFalse(ledger.consumed(fixture.dataset, PERIOD))
            self.assertEqual(ledger.task(fixture.dataset, PERIOD)["status"], "pending")
            self.assertEqual(ledger.attempts_since_handoff(), 11)
            self.assertEqual([tuple(row) for row in ledger.db.execute("SELECT * FROM production_requests ORDER BY sequence")], requests)
            self.assertEqual(tuple(ledger.last_attempt("collect")), attempt)
            receipt = ledger.db.execute("SELECT attempt_id,decision,approval FROM production_attempt_reviews").fetchone()
            self.assertEqual(tuple(receipt), (8, "retry", APPROVAL))

    def test_jilin_isolates_paged_scope_and_retains_consume_record(self):
        fixture = ReviewFixture(self, "jilin")
        fixture.historical_failure(navigation=1, target_aborted=2)
        code, out, err = self.invoke(fixture, "isolated")
        self.assertEqual((code, err), (0, ""))
        result = json.loads(out)
        self.assertEqual(result["block_cleared"], JL_REASON)
        self.assertEqual(result["reviewed"]["target_not_sent"], 2)
        self.assertEqual(fixture.state.read("isolated_items"), [result["reviewed"]])
        with closing(Ledger(fixture.database, read_only=True, immutable=True)) as ledger:
            task = ledger.task(fixture.dataset, PERIOD, fixture.scope)
            self.assertEqual((task["status"], task["reason"]), ("failed", "isolated:" + JL_REASON))
            self.assertTrue(ledger.consumed_identity(fixture.identity.key))
            self.assertEqual(ledger.attempts_since_handoff(), 1)

    def test_refuses_sent_or_uncertain_target_without_mutating_instance(self):
        fixture = ReviewFixture(self)
        fixture.historical_failure()
        for outcome, path, http in (("finished", fixture.path, 200), ("unknown", PAGE_CLICK, None)):
            with self.subTest(outcome=outcome), closing(Ledger(fixture.database)) as ledger:
                ledger.db.execute("UPDATE production_requests SET outcome=?,path=?,http_status=? WHERE sequence=1",
                                  (outcome, path, http))
                self.assert_refused(fixture, "review_request_evidence_mismatch")

    def test_refuses_originals_even_without_manifest(self):
        fixture = ReviewFixture(self)
        fixture.historical_failure()
        for archive in ("responses", "quarantine", "original"):
            with self.subTest(archive=archive):
                record = Archive(fixture.instance / archive, fixture.province.id).store(
                    fixture.dataset, PERIOD, b"fixture only", ".bin",
                    scope=fixture.attempt_scope if archive == "original" else f"attempt_{fixture.attempt}")
                self.assert_refused(fixture, "review_attempt_original_exists")
                (fixture.instance / archive / "manifest.jsonl").unlink()
                self.assert_refused(fixture, "review_attempt_original_exists")
                (fixture.instance / archive / record["path"]).unlink()

    def test_locks_and_unrelated_block(self):
        fixture = ReviewFixture(self)
        fixture.historical_failure()
        with province_owner(fixture.province.id):
            self.assert_refused(fixture, "province_browser_already_owned")
        with fixture.worker.open("rb") as descriptor:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assert_refused(fixture, "production_instance_worker_owned")
        fixture.state.clear_block(HL_REASON)
        block = fixture.state.block("observation_http_401", category="auth", dataset=fixture.dataset, http_status=401)
        code, out, err = self.invoke(fixture)
        self.assertEqual((code, err), (0, ""))
        self.assertIsNone(json.loads(out)["block_cleared"])
        self.assertEqual(fixture.state.blocked(), block)

    def test_sqlite_receipt_allows_cleaning_up_same_block_after_interruption(self):
        fixture = ReviewFixture(self)
        fixture.historical_failure()
        with patch.object(StateStore, "clear_block", side_effect=OSError("fixture")):
            self.assertEqual(self.invoke(fixture), (2, "", "error: production_local_io_failed\n"))
        self.assertEqual(fixture.state.blocked()["reason"], HL_REASON)
        code, out, err = self.invoke(fixture)
        self.assertEqual((code, err), (0, ""))
        self.assertTrue(json.loads(out)["already_reviewed"])
        self.assertIsNone(fixture.state.blocked())


class ProductionAuthReviewTests(ProductionRouteFixture):
    async def run_query(self, fixture, *, run="first", status=200, business=401, login=None, navigation_status=200):
        fixture.clock = time.time()
        with province_owner(fixture.province.id):
            engine, gate, behavior = await self.bind(fixture, run=run)
            behavior.error, behavior.status, behavior.business = None, status, business
            behavior.login, behavior.navigation_status = login, navigation_status
            engine.acquire()
            try:
                async with gate:
                    await engine.tick()
                attempt = engine.ledger.last_attempt("collect")
                fixture.attempt = attempt["id"]
                return dict(attempt), behavior.sent
            finally:
                engine.release()

    def accepted(self, result):
        code, output, error = result
        self.assertEqual((code, error), (0, ""))
        return json.loads(output)

    def assert_auth_refused(self, fixture, reason):
        before = tree_sha(fixture.instance)
        self.assertEqual(fixture.review(RECOLLECT), (2, "", f"error: {reason}\n"))
        self.assertEqual(tree_sha(fixture.instance), before)

    def navigation_auth_failure(self, fixture, *, target_sent=False, business="401", stage="entry",
                                path="/px-common-habit/user/menu/default"):
        fixture.clock = time.time()
        with closing(Ledger(fixture.database, clock=lambda: fixture.clock)) as ledger:
            ledger.not_sent(ledger.begin("keepalive"), "fixture_unsent")
            fixture.attempt = ledger.begin("collect", fixture.dataset, fixture.period, fixture.attempt_scope,
                                           identity=fixture.identity)
            log = ProductionLog(ledger, "navigation-auth-fixture")
            log.attempt = fixture.attempt

            def event(name, sequence=None, **fields):
                value = {"event": name, **fields}
                if sequence is not None:
                    value["sequence"] = sequence
                log.append(value)
                fixture.clock += .1

            event("business_request", 1, method="POST", path=PAGE_CLICK, navigation_stage=stage, stage=stage)
            event("production_navigation_response", path=PAGE_CLICK, http_status=200,
                  navigation_stage=stage, stage=stage, sha256="a" * 64)
            event("business_response", 1, outcome="finished", http_status=200, reason=None,
                  business_status="0", headers_received=True, finish_confirmed=True, response_complete=True,
                  response_ended=fixture.clock, stage="classify", navigation_stage=stage)
            event("business_request", 2, method="POST", path=path, navigation_stage=stage, stage=stage)
            event("production_navigation_response", path=path, http_status=200,
                  navigation_stage=stage, stage=stage, sha256="b" * 64)
            event("business_response", 2, outcome="stopped", http_status=200,
                  reason="observation_business_denied", business_status=business,
                  headers_received=True, finish_confirmed=True, response_complete=True,
                  response_ended=fixture.clock, stage="classify", navigation_stage=stage)
            event("observation_stopped", reason="observation_business_denied", needs_review=True,
                  source="page_guard", navigation_stage=None)
            if target_sent:
                event("business_request", 3, method="POST", path=fixture.path)
                event("business_response", 3, outcome="finished", http_status=200, reason=None,
                      business_status="0", headers_received=True, finish_confirmed=True, response_complete=True,
                      response_ended=fixture.clock, stage="classify")
            else:
                event("business_aborted", 3, method="POST", path=fixture.path,
                      reason="production_initial_default_not_sent", outcome="not_sent")
            ledger.finish(fixture.attempt, "failed", http_status=200, business_status=business,
                          reason="observation_business_denied")
        # ProductionGate writes the block before the stop event. Use a small
        # timestamp cushion to mirror that ordering in this offline fixture.
        fixture.state.write("block", {"reason": "observation_business_denied", "at":
                                      (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),
                                      "category": "permission", "keepalive_allowed": False})

    def real_navigation_auth_failure(self, fixture, *, target_path=None):
        """Mirror HL060 #31198: the guard stops before a late 401 response."""
        fixture.clock = time.time()
        target_path = target_path or fixture.path
        paths = [
            "/px-common-authority/marketMapping/selectByCondition",
            "/px-common-habit/user/menu/default",
            "/px-common-mpush/message/log/queryByUserId",
            "/px-common-authcenter/sys/user/currentUser/get",
            "/px-common-authcenter/auth/v2/menu/tree",
            "/px-service-omemberregister-sncyh/powerUser/showSelfDisciplineDialog",
            "/px-common-authcenter/auth/v2/menu/tree",
            "/px-common-authcenter/auth/v2/menu/tree",
            "/px-common-authcenter/auth/v2/isRegisterCsg",
        ]
        with closing(Ledger(fixture.database, clock=lambda: fixture.clock)) as ledger:
            ledger.not_sent(ledger.begin("keepalive"), "fixture_unsent")
            fixture.attempt = ledger.begin("collect", fixture.dataset, fixture.period, fixture.attempt_scope,
                                           identity=fixture.identity)
            log = ProductionLog(ledger, "real-navigation-auth-fixture")
            log.attempt = fixture.attempt

            def event(name, sequence=None, **fields):
                value = {"event": name, **fields}
                if sequence is not None:
                    value["sequence"] = sequence
                log.append(value)

            def response(sequence, *, outcome="finished", reason=None, business_status="0",
                         http_status=200, navigation_stage="entry"):
                fields = {"outcome": outcome, "http_status": http_status, "reason": reason,
                          "business_status": business_status, "headers_received": True,
                          "finish_confirmed": True, "response_complete": True,
                          "response_ended": time.time(), "stage": "classify"}
                if navigation_stage is not None:
                    fields["navigation_stage"] = navigation_stage
                event("business_response", sequence, **fields)

            event("business_request", 1, method="POST", path=paths[0], stage="entry", navigation_stage="entry")
            response(1)
            event("business_request", 2, method="POST", path=paths[1], stage="entry", navigation_stage="entry")
            event("observation_stopped", reason="observation_business_denied", needs_review=True,
                  source="page_guard", navigation_stage="entry")
            for sequence, path in enumerate(paths[2:], 3):
                event("business_aborted", sequence, method="POST", path=path,
                      reason="observation_business_denied", outcome="not_sent")
            response(2, outcome="stopped", reason="observation_business_denied", business_status="401",
                     navigation_stage=None)
            ledger.finish(fixture.attempt, "failed", reason="observation_business_denied")
        fixture.state.write("block", {"reason": "observation_business_denied", "at":
                                      (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),
                                      "category": "permission", "keepalive_allowed": False})

    async def test_attempt_10_uses_historical_evidence_and_preserves_old_review_and_charges(self):
        fixture = ReviewFixture(self)
        self.assertEqual(fixture.historical_failure(), 8)
        with closing(Ledger(fixture.database)) as ledger:
            ledger.db.execute("""CREATE TABLE production_attempt_reviews (
                attempt_id INTEGER PRIMARY KEY REFERENCES attempts(id),
                decision TEXT NOT NULL CHECK(decision IN ('retry','isolated')),
                approval TEXT NOT NULL, reviewed_at TEXT NOT NULL,
                details_json TEXT NOT NULL, block_json TEXT NOT NULL)""")
            ledger.not_sent(ledger.begin("keepalive"), "fixture_unsent")
        self.accepted(fixture.review("retry"))
        attempt, sent = await self.run_query(fixture)
        self.assertEqual((attempt["id"], attempt["outcome"], attempt["reason"], attempt["http_status"],
                          attempt["business_status"], sent), (10, "failed", AUTH_REASON, None, None, [PAGE_CLICK, fixture.path]))
        old_block = {key: value for key, value in fixture.state.blocked().items()
                     if key not in ("attempt", "request_run", "request_sequence")}
        fixture.state.write("block", old_block)
        fixture.state.set_control(stop_all=True)
        with closing(Ledger(fixture.database, read_only=True, immutable=True)) as ledger:
            requests = list(map(tuple, ledger.db.execute("SELECT * FROM production_requests ORDER BY run,sequence")))
            old_receipt = tuple(ledger.db.execute("SELECT * FROM production_attempt_reviews").fetchone())
            self.assertTrue(ledger.consumed_identity(fixture.identity.key))
        result = self.accepted(fixture.review(RECOLLECT))
        self.assertEqual(result["block_cleared"], AUTH_REASON)
        self.assertEqual((result["reviewed"]["target"]["http_status"], result["reviewed"]["target"]["business_status"]),
                         (200, "401"))
        self.assertIsNone(fixture.state.blocked())
        self.assertTrue(fixture.state.control()["stop_all"])
        with closing(Ledger(fixture.database, read_only=True, immutable=True)) as ledger:
            self.assertFalse(ledger.consumed_identity(fixture.identity.key))
            self.assertFalse(ledger.consumed(fixture.dataset, PERIOD))
            self.assertEqual(dict(ledger.last_attempt("collect")), attempt)
            self.assertEqual(list(map(tuple, ledger.db.execute("SELECT * FROM production_requests ORDER BY run,sequence"))), requests)
            self.assertEqual(ledger.attempts_since_handoff(), 13)
            old, new = ledger.db.execute("SELECT * FROM production_attempt_reviews ORDER BY attempt_id").fetchall()
            self.assertEqual(tuple(old), old_receipt)
            self.assertEqual((new["attempt_id"], new["decision"], new["approval"], json.loads(new["block_json"])),
                             (10, RECOLLECT, APPROVAL, old_block))

    async def test_ack_releases_once_and_the_next_worker_schedules_the_same_identity(self):
        fixture = ReviewFixture(self)
        first, sent = await self.run_query(fixture)
        self.assertIn(fixture.path, sent)
        result = self.accepted(fixture.ack())
        self.assertEqual(result["cleared"]["attempt"], first["id"])
        self.assertEqual(result["reviewed"]["identity_key"], fixture.identity.key)
        self.assertIsNone(fixture.state.blocked())
        await asyncio.sleep(0.21)
        second, sent = await self.run_query(fixture, run="second")
        self.assertIn(fixture.path, sent)
        self.assertEqual((second["id"], second["dataset"], second["period"], second["scope"], second["reason"]),
                         (first["id"] + 1, first["dataset"], first["period"], first["scope"], AUTH_REASON))
        self.assertNotIn("reviewed", self.accepted(fixture.ack()))
        self.assertIsNone(fixture.state.blocked())
        with closing(Ledger(fixture.database, read_only=True, immutable=True)) as ledger:
            self.assertTrue(ledger.consumed_identity(fixture.identity.key))
            self.assertEqual(ledger.attempts_since_handoff(), 4)
            receipts = list(map(tuple, ledger.db.execute("SELECT attempt_id,decision,approval FROM production_attempt_reviews")))
            self.assertEqual(receipts, [(first["id"], RECOLLECT, ACK_APPROVAL)])
        self.assert_auth_refused(fixture, "review_auth_identity_already_retried")

    async def test_non_auth_business_codes_http_protections_and_page_protections_remain_consumed(self):
        cases = [(200, 5000, None, "observation_unexpected_business_status"),
                 (412, 0, None, "observation_http_412"), (429, 0, None, "observation_http_429"),
                 (200, 0, "captcha", "observation_captcha"), (200, 0, "frequent", "observation_rate_limited")]
        for http, business, login, reason in cases:
            with self.subTest(reason=reason), closing(ReviewFixture(self)) as fixture:
                attempt, _ = await self.run_query(fixture, status=http, business=business, login=login)
                self.assertEqual((attempt["outcome"], attempt["reason"]), ("failed", reason))
                self.assert_auth_refused(fixture, "reviewable_auth_attempt_required")
                if fixture.state.blocked() is not None:
                    self.assertNotIn("reviewed", self.accepted(fixture.ack(reason)))
                with closing(Ledger(fixture.database, read_only=True, immutable=True)) as ledger:
                    self.assertTrue(ledger.consumed_identity(fixture.identity.key))

    async def test_a_response_original_prevents_manual_and_automatic_release(self):
        fixture = ReviewFixture(self)
        await self.run_query(fixture)
        Archive(fixture.instance / "responses", fixture.province.id).store(
            fixture.dataset, PERIOD, b"fixture only", ".bin", scope=f"attempt_{fixture.attempt}")
        self.assert_auth_refused(fixture, "review_attempt_original_exists")
        self.assertNotIn("reviewed", self.accepted(fixture.ack()))
        with closing(Ledger(fixture.database, read_only=True, immutable=True)) as ledger:
            self.assertTrue(ledger.consumed_identity(fixture.identity.key))

    async def test_http_auth_errors_and_post_response_login_page_signals_can_be_reviewed(self):
        cases = [(401, None, "observation_http_401"), (403, None, "observation_http_403"),
                 (200, "route", "observation_login_route"), (200, "login_form", "observation_login_form")]
        for http, login, reason in cases:
            with self.subTest(reason=reason), closing(ReviewFixture(self)) as fixture:
                attempt, _ = await self.run_query(fixture, status=http, business=0, login=login)
                self.assertEqual(attempt["reason"], reason)
                result = self.accepted(fixture.review(RECOLLECT))
                self.assertEqual(result["block_cleared"], reason)
                self.assertEqual(result["reviewed"]["target"]["http_status"], http)

    def test_navigation_business_401_can_be_reviewed_after_relogin(self):
        fixture = ReviewFixture(self)
        self.navigation_auth_failure(fixture)
        code, output, error = fixture.review(RECOLLECT)
        self.assertEqual((code, error), (0, ""))
        result = json.loads(output)
        reviewed = result["reviewed"]
        self.assertEqual((reviewed["navigation_path"], reviewed["business_status"],
                          reviewed["target_not_sent"], reviewed["reviewed_at"][:10]),
                         ("/px-common-habit/user/menu/default", "401",
                          {"target_rows": 0, "target_aborted": 1}, reviewed["at"][:10]))
        with closing(Ledger(fixture.database, read_only=True, immutable=True)) as ledger:
            self.assertFalse(ledger.consumed_identity(fixture.identity.key))

    def test_navigation_auth_review_rejects_target_send_and_permission_codes(self):
        for target_sent, business in ((True, "401"), (False, "403"), (False, "40302")):
            with self.subTest(target_sent=target_sent, business=business), closing(ReviewFixture(self)) as fixture:
                self.navigation_auth_failure(fixture, target_sent=target_sent, business=business)
                self.assert_auth_refused(fixture, "review_request_evidence_mismatch")
                with closing(Ledger(fixture.database, read_only=True, immutable=True)) as ledger:
                    self.assertTrue(ledger.consumed_identity(fixture.identity.key))

    def test_navigation_auth_review_rejects_unregistered_path(self):
        fixture = ReviewFixture(self)
        self.navigation_auth_failure(fixture, path="/px-common-habit/user/unregistered")
        self.assert_auth_refused(fixture, "review_request_evidence_mismatch")
        with closing(Ledger(fixture.database, read_only=True, immutable=True)) as ledger:
            self.assertTrue(ledger.consumed_identity(fixture.identity.key))

    def test_ack_navigation_business_401_reviews_and_clears_the_same_block(self):
        fixture = ReviewFixture(self)
        self.navigation_auth_failure(fixture)
        result = self.accepted(fixture.ack("observation_business_denied"))
        self.assertEqual(result["reviewed"]["navigation_path"], "/px-common-habit/user/menu/default")
        self.assertEqual(result["reviewed"]["business_status"], "401")
        self.assertIsNone(fixture.state.blocked())

    def test_ack_navigation_denial_with_unproven_shape_does_not_release_identity(self):
        fixture = ReviewFixture(self)
        self.navigation_auth_failure(fixture, stage="unknown")
        result = self.accepted(fixture.ack("observation_business_denied"))
        self.assertNotIn("reviewed", result)
        with closing(Ledger(fixture.database, read_only=True, immutable=True)) as ledger:
            self.assertTrue(ledger.consumed_identity(fixture.identity.key))

    def test_real_hl060_shape_reviews_with_zero_target_rows(self):
        fixture = ReviewFixture(self)
        self.real_navigation_auth_failure(fixture)
        result = self.accepted(fixture.review(RECOLLECT))
        reviewed = result["reviewed"]
        self.assertEqual(reviewed["target_not_sent"], {"target_rows": 0, "target_aborted": 0})
        self.assertEqual(reviewed["navigation_requests"], 2)
        self.assertEqual(reviewed["navigation_stage"], "entry")
        self.assertIn("reviewed_at", reviewed)
        self.assertNotIn("relogin_confirmed_at", reviewed)

    def test_real_hl060_shape_ack_reviews_and_releases_identity(self):
        fixture = ReviewFixture(self)
        self.real_navigation_auth_failure(fixture)
        result = self.accepted(fixture.ack("observation_business_denied"))
        self.assertEqual(result["reviewed"]["target_not_sent"], {"target_rows": 0, "target_aborted": 0})
        self.assertIsNone(fixture.state.blocked())

    async def test_ack_of_a_later_idle_block_does_not_release_the_old_attempt(self):
        fixture = ReviewFixture(self)
        await self.run_query(fixture)
        fixture.state.clear_block(AUTH_REASON)
        log_path = fixture.instance / "evidence/production_requests.jsonl"
        stop = next(event for line in log_path.read_text().splitlines()
                    if (event := json.loads(line))["event"] == "observation_stopped")
        with log_path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({**stop, "run": "later", "official_attempt_id": None}) + "\n")
        fixture.state.write("block", {"reason": AUTH_REASON, "category": "auth", "keepalive_allowed": False, "at": stop["at"]})
        self.assertNotIn("reviewed", self.accepted(fixture.ack()))
        with closing(Ledger(fixture.database, read_only=True, immutable=True)) as ledger:
            self.assertTrue(ledger.consumed_identity(fixture.identity.key))

    async def test_both_locks_must_be_free_before_review_or_auth_ack(self):
        fixture = ReviewFixture(self)
        await self.run_query(fixture)
        with province_owner(fixture.province.id):
            self.assert_auth_refused(fixture, "province_browser_already_owned")
            self.assertEqual(fixture.ack(), (2, "", "error: province_browser_already_owned\n"))
        with fixture.worker.open("rb") as descriptor:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assert_auth_refused(fixture, "production_instance_worker_owned")
            self.assertEqual(fixture.ack(), (2, "", "error: production_instance_worker_owned\n"))
        self.assertEqual(fixture.state.blocked()["reason"], AUTH_REASON)

    async def test_jilin_existing_auth_receipt_spends_the_same_identity_allowance(self):
        fixture = ReviewFixture(self, "jilin")
        first, _ = await self.run_query(fixture)
        entry = self.accepted(fixture.review(RECOLLECT))["reviewed"]
        with closing(Ledger(fixture.database)) as ledger:
            ledger.db.execute("CREATE TABLE jilin_attempt_reviews(attempt_id INTEGER PRIMARY KEY, entry_json TEXT, approval TEXT)")
            ledger.db.execute("INSERT INTO jilin_attempt_reviews VALUES(?,?,?)", (first["id"], json.dumps(entry), APPROVAL))
            ledger.db.execute("DELETE FROM production_attempt_reviews")
        await asyncio.sleep(0.21)
        second, _ = await self.run_query(fixture, run="second")
        self.assertEqual((second["id"], second["reason"]), (first["id"] + 1, AUTH_REASON))
        self.assert_auth_refused(fixture, "review_auth_identity_already_retried")


class ProductionEmptyResponseReviewTests(unittest.TestCase):
    target = "/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport023"
    hl024_target = "/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport025"
    decision = "retry-empty-response"
    reason = "observation_business_json_invalid"

    def _record_empty_target(self, log, target, sequence, *, business_status=None, target_bytes=0):
        log.append({"event": "business_request", "sequence": sequence, "method": "POST", "path": target})
        log.append({"event": "observation_stopped", "reason": self.reason, "needs_review": False,
                    "source": "request_handler"})
        log.append({"event": "business_response", "sequence": sequence, "outcome": "stopped", "http_status": 200,
                    "reason": self.reason, "business_status": business_status, "headers_received": True,
                    "finish_confirmed": True, "response_complete": True, "failure": None,
                    "stage": "parse", "data_shape": {"type": "binary", "bytes": target_bytes}})
        log.append({"event": "component_period_matched", "sequence": sequence, "source_sha256": EMPTY_RESPONSE_SHA256})

    def _failure(self, fixture, *, target=None, business_status=None, target_bytes=0, run="empty-response-review"):
        target = target or self.target
        with closing(Ledger(fixture.database, clock=lambda: fixture.clock)) as ledger:
            attempt = ledger.begin("collect", fixture.dataset, fixture.period, fixture.attempt_scope,
                                   identity=fixture.identity)
            log = ProductionLog(ledger, run)
            log.attempt = attempt
            log.append({"event": "business_request", "sequence": 1, "method": "POST", "path": PAGE_CLICK})
            log.append({"event": "business_response", "sequence": 1, "outcome": "finished", "http_status": 200,
                        "reason": None, "business_status": "0", "headers_received": True,
                        "finish_confirmed": True, "response_complete": True, "failure": None})
            self._record_empty_target(log, target, 2, business_status=business_status, target_bytes=target_bytes)
            ledger.finish(attempt, "failed", http_status=200, business_status=business_status, reason=self.reason)
            ledger.settle_task(fixture.dataset, fixture.period, "failed", scope=fixture.scope,
                               reason="isolated:" + self.reason)
        fixture.attempt = attempt
        fixture.state.block("consumed_identity_requires_review", category="unknown", dataset=fixture.dataset,
                            attempt=attempt, keepalive_allowed=False)
        return attempt

    def _hl024_fixture(self):
        fixture = ReviewFixture(self, dataset="HL024", target_path=self.hl024_target, period="2026-11-21",
                                scopes=[{"name": "synthetic node"}])
        fixture.spec = replace(fixture.spec, keep_unscoped_legacy=True,
                               request={**fixture.spec.request, "match_request_body": {"date": "{date}"}},
                               scoped_request={"match_request_body": {"date": "{date}", "name": "{scope[name]}"}})
        fixture.spec.save()
        return fixture

    def _hl024_failure(self, fixture, *, defaults=(INITIAL_DEFAULT,), rejection_note=True, background_http=200):
        # #36695 had a pending scoped task, one rejected default, a charged
        # target and ordinary background traffic. All data here is synthetic.
        with closing(Ledger(fixture.database, clock=lambda: fixture.clock)) as ledger:
            attempt = ledger.begin("collect", fixture.dataset, fixture.period, fixture.attempt_scope,
                                   identity=fixture.identity)
            log = ProductionLog(ledger, "hl024-empty-fixture")
            log.attempt = attempt
            for seq, reason in enumerate(defaults, 1):
                if rejection_note:
                    log.append({"event": "production_dataset_request_rejected", "sequence": seq, "reason": reason,
                                "operation_phase": "preparation", "target_selected": False})
                log.append({"event": "business_aborted", "sequence": seq, "method": "POST", "path": fixture.path,
                            "outcome": "not_sent", "reason": reason})
            self._record_empty_target(log, fixture.path, len(defaults) + 1)
            for index in range(3):
                token = {"path": "/px-common-authcenter/sso/token", "category": "background"}
                log.append({"event": "request", "method": "POST", **token})
                log.append({"event": "response", "outcome": "finished", "http_status": background_http if index == 0 else 200,
                            "business_status": "0", **token})
            log.append({"event": "request", "path": "/px-gateway/exception/sendError", "method": "POST",
                        "category": "telemetry", "outcome": "not_sent", "reason": "page_telemetry_suppressed"})
            fixture.clock += .9
            ledger.finish(attempt, "failed", http_status=200, reason=self.reason)
        fixture.attempt = attempt
        return attempt

    def _review(self, fixture):
        code, output, error = fixture.invoke("review-attempt", str(fixture.attempt), "--decision", self.decision,
                                             "--approval", APPROVAL)
        self.assertEqual((code, error), (0, ""))
        return json.loads(output)

    def test_registered_empty_response_releases_one_identity_and_reopens_task(self):
        fixture = ReviewFixture(self, dataset="HL022", target_path=self.target, period="2026-11-27")
        attempt = self._failure(fixture)
        result = self._review(fixture)
        reviewed = result["reviewed"]
        self.assertEqual(reviewed["empty_response"], {"path": self.target, "bytes": 0,
                         "source_sha256": EMPTY_RESPONSE_SHA256, "run": "empty-response-review",
                         "sequence": 2, "request_line": 3, "response_line": 5, "period_match_line": 6})
        self.assertEqual(reviewed["reviewed_at"], reviewed["at"])
        self.assertEqual(result["block_cleared"], "consumed_identity_requires_review")
        with closing(Ledger(fixture.database, read_only=True, immutable=True)) as ledger:
            task = ledger.task(fixture.dataset, fixture.period, fixture.scope)
            self.assertEqual((task["status"], task["reason"]), ("pending", None))
            self.assertFalse(ledger.consumed_identity(fixture.identity.key))
            self.assertEqual(tuple(ledger.db.execute(
                "SELECT outcome,charged,http_status,reason FROM production_requests WHERE attempt_id=? AND path=?",
                (attempt, self.target)).fetchone()), ("stopped", 1, 200, self.reason))
            self.assertEqual(tuple(ledger.db.execute(
                "SELECT decision,approval FROM production_attempt_reviews WHERE attempt_id=?", (attempt,)).fetchone()),
                             (self.decision, APPROVAL))

    def test_hl024_reviews_the_charged_target_and_keeps_the_table_hold_separate(self):
        fixture = self._hl024_fixture()
        attempt = self._hl024_failure(fixture)
        fixture.state.write("dataset_holds", {fixture.dataset: {"status": "paused", "reason": self.reason}})
        result = self._review(fixture)
        reviewed = result["reviewed"]
        self.assertEqual((reviewed["attempt"], reviewed["dataset"], reviewed["scope"]),
                         (attempt, fixture.dataset, fixture.scope))
        proof = reviewed["empty_response"]
        self.assertEqual((proof["path"], proof["sequence"], proof["bytes"], proof["source_sha256"]),
                         (fixture.path, 2, 0, EMPTY_RESPONSE_SHA256))
        with closing(Ledger(fixture.database, read_only=True, immutable=True)) as ledger:
            task = ledger.task(fixture.dataset, fixture.period, fixture.scope)
            self.assertEqual((task["status"], task["reason"], task["attempts"]), ("pending", None, 0))
            self.assertFalse(ledger.consumed_identity(fixture.identity.key))
            self.assertEqual(ledger.attempts_since_handoff(), 1)
            self.assertEqual([tuple(row) for row in ledger.db.execute(
                "SELECT outcome,charged,http_status,reason FROM production_requests WHERE attempt_id=? ORDER BY sequence",
                (attempt,))], [("not_sent", 0, None, INITIAL_DEFAULT), ("stopped", 1, 200, self.reason)])
        self.assertEqual(fixture.state.read("dataset_holds")[fixture.dataset]["reason"], self.reason)
        code, output, error = fixture.invoke("release-hold", fixture.dataset, "--reason", self.reason,
                                              "--approval", APPROVAL)
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(json.loads(output)["released"], [fixture.dataset])

    def test_multiple_default_aborts_can_be_proved_without_rejection_notes(self):
        fixture = self._hl024_fixture()
        self._hl024_failure(fixture, defaults=("production_navigation_default_not_sent", INITIAL_DEFAULT),
                            rejection_note=False)
        self.assertEqual(self._review(fixture)["reviewed"]["empty_response"]["sequence"], 3)

    def test_refuses_wrong_or_unmatched_hl024_default_abort_evidence(self):
        cases = ("two_charged", "late_abort", "wrong_reason", "charged_abort", "missing_abort", "duplicate_abort",
                 "late_abort_event", "http_412", "http_429")
        for case in cases:
            with self.subTest(case=case), closing(self._hl024_fixture()) as fixture:
                attempt = self._hl024_failure(
                    fixture, defaults=("production_unrelated_abort" if case == "wrong_reason" else INITIAL_DEFAULT,),
                    background_http=int(case[5:]) if case.startswith("http_") else 200)
                if case in ("two_charged", "late_abort", "charged_abort"):
                    with closing(Ledger(fixture.database, clock=lambda: fixture.clock)) as ledger:
                        log = ProductionLog(ledger, "hl024-empty-fixture")
                        log.attempt = attempt
                        if case == "two_charged":
                            log.append({"event": "business_request", "sequence": 3, "method": "POST", "path": fixture.path})
                            log.append({"event": "business_response", "sequence": 3, "outcome": "finished", "http_status": 200,
                                        "headers_received": True, "finish_confirmed": True, "response_complete": True})
                        elif case == "late_abort":
                            log.append({"event": "business_aborted", "sequence": 3, "method": "POST", "path": fixture.path,
                                        "outcome": "not_sent", "reason": "production_navigation_default_not_sent"})
                        else:
                            ledger.db.execute("UPDATE production_requests SET charged=1 WHERE attempt_id=? AND sequence=1",
                                              (attempt,))
                if case in ("missing_abort", "duplicate_abort", "late_abort_event"):
                    journal = fixture.instance / "evidence/production_requests.jsonl"
                    lines = journal.read_text().splitlines(keepends=True)
                    abort_index = next(i for i, line in enumerate(lines) if json.loads(line)["event"] == "business_aborted")
                    abort = lines.pop(abort_index)
                    if case == "duplicate_abort":
                        lines[abort_index:abort_index] = [abort, abort]
                    elif case == "late_abort_event":
                        lines.append(abort)
                    journal.write_text("".join(lines))
                code, output, error = fixture.review(self.decision)
                self.assertEqual((code, output, error), (2, "", "error: review_request_evidence_mismatch\n"))
                with closing(Ledger(fixture.database, read_only=True, immutable=True)) as ledger:
                    self.assertTrue(ledger.consumed_identity(fixture.identity.key))
                    self.assertFalse(ledger._table_exists("production_attempt_reviews"))

    def test_rejects_every_changed_fact_and_preserves_the_instance(self):
        cases = ("bytes", "business", "protection", "unregistered", "wrong_path", "original")
        for case in cases:
            with self.subTest(case=case):
                dataset = "HL019" if case == "unregistered" else "HL022"
                target = self.hl024_target if case == "wrong_path" else self.target
                with closing(ReviewFixture(self, dataset=dataset, target_path=self.target, period="2026-11-27")) as fixture:
                    attempt = self._failure(fixture, target=target,
                                            business_status="500" if case == "business" else None,
                                            target_bytes=1 if case == "bytes" else 0)
                    if case == "protection":
                        path = fixture.instance / "evidence/production_requests.jsonl"
                        records = [json.loads(line) for line in path.read_text().splitlines()]
                        records[1]["http_status"] = 412
                        path.write_text("".join(json.dumps(record) + "\n" for record in records))
                    elif case == "original":
                        Archive(fixture.instance / "responses", fixture.province.id).store(
                            fixture.dataset, fixture.period, b"original", ".bin", scope=f"attempt_{attempt}")
                    code, output, error = fixture.invoke("review-attempt", str(attempt), "--decision", self.decision,
                                                         "--approval", APPROVAL)
                    self.assertEqual((code, output), (2, ""))
                    expected = {"business": "reviewable_empty_response_attempt_required",
                                "unregistered": "review_empty_response_target_unregistered",
                                "original": "review_attempt_original_exists"}
                    self.assertEqual(error, f"error: {expected.get(case, 'review_request_evidence_mismatch')}\n")
                    with closing(Ledger(fixture.database, read_only=True, immutable=True)) as ledger:
                        self.assertIsNone(ledger.db.execute(
                            "SELECT 1 FROM sqlite_master WHERE name='production_attempt_reviews'").fetchone())
                        self.assertTrue(ledger.consumed_identity(fixture.identity.key))

    def test_startup_requires_every_registered_spec_even_outside_the_handoff_scope(self):
        fixture = self._hl024_fixture()
        registered = production.registration(fixture.province.id).production_empty_response_retry_datasets
        missing = "HL062"
        for dataset in registered - {fixture.dataset, missing}:
            replace(fixture.spec, id=dataset, path=fixture.spec.path.with_name(f"{dataset}.json")).save()
        attach = AsyncMock(side_effect=AssertionError("browser_attachment"))

        async def start():
            with self.assertRaisesRegex(ValueError, "^production_empty_response_retry_dataset_missing:HL062$"):
                await production.accept(fixture.province, {"scope": [fixture.dataset]},
                                        attach=attach, stopped=asyncio.Event())

        asyncio.run(start())
        attach.assert_not_awaited()

    def test_jilin_and_second_review_do_not_release_an_identity_twice(self):
        with closing(ReviewFixture(self, dataset="HL022", target_path=self.target, period="2026-11-27")) as fixture:
            attempt = self._failure(fixture)
            self._review(fixture)
            code, output, error = fixture.invoke("review-attempt", str(attempt), "--decision", self.decision,
                                                 "--approval", APPROVAL)
            self.assertEqual((code, error), (0, ""))
            self.assertTrue(json.loads(output)["already_reviewed"])
            second = self._failure(fixture, run="empty-response-review-2")
            code, output, error = fixture.invoke("review-attempt", str(second), "--decision", self.decision,
                                                 "--approval", APPROVAL)
            self.assertEqual((code, output), (2, ""))
            self.assertEqual(error, "error: review_empty_response_identity_already_retried\n")
        with closing(ReviewFixture(self, "jilin", dataset="HL022", target_path="/sample-data", period="2026-11-27")) as jilin:
            self._failure(jilin, target="/sample-data")
            from pmos.production_review import review_attempt
            with self.assertRaisesRegex(ValueError, "production_review_decision_unsupported"):
                review_attempt(jilin.province, jilin.attempt, decision=self.decision, approval=APPROVAL)


class ProductionEmptyResponseAutoRetryTests(unittest.TestCase):
    """GATE-92: the worker re-queues one proven 0-byte answer itself, once per identity."""
    target = ProductionEmptyResponseReviewTests.target
    decision = ProductionEmptyResponseReviewTests.decision
    reason = ProductionEmptyResponseReviewTests.reason
    _record_empty_target = ProductionEmptyResponseReviewTests._record_empty_target

    def _failure(self, fixture, *, run, target_bytes=0):
        with closing(Ledger(fixture.database, clock=lambda: fixture.clock)) as ledger:
            attempt = ledger.begin("collect", fixture.dataset, fixture.period, fixture.attempt_scope,
                                   identity=fixture.identity)
            log = ProductionLog(ledger, run)
            log.attempt = attempt
            self._record_empty_target(log, self.target, 1, target_bytes=target_bytes)
            fixture.clock += 1
            ledger.finish(attempt, "failed", http_status=200, reason=self.reason)
        return attempt

    def _engine(self, fixture, per_hour=None):
        engine = production.ProductionEngine(fixture.province, ACCOUNT, SimpleNamespace(decode=None),
                                             clock=lambda: fixture.clock)
        engine.acquire()
        self.addCleanup(engine.release)
        if per_hour is not None:
            engine.gate_registration = replace(engine.gate_registration,
                                               production_empty_response_auto_retry_per_hour=per_hour)
        return engine

    def _isolate(self, engine, fixture):
        fault = production.Fault(self.reason, "site_data", http_status=200)
        return engine._isolate_item(fault, {"dataset": fixture.dataset, "period": fixture.period, "scope": fixture.scope})

    @staticmethod
    def _events(fixture, phase):
        path = fixture.state.root / "events.jsonl"
        lines = path.read_text().splitlines() if path.exists() else []
        return [event for event in map(json.loads, lines) if event.get("phase") == phase]

    def test_first_proven_empty_answer_requeues_and_a_second_one_keeps_the_quarantine(self):
        with closing(ReviewFixture(self, dataset="HL022", target_path=self.target, period="2026-11-27")) as fixture:
            first = self._failure(fixture, run="auto-empty-1")
            engine = self._engine(fixture)
            self.assertEqual(engine.gate_registration.production_empty_response_auto_retry_per_hour, 6)
            self.assertTrue(self._isolate(engine, fixture))
            task = engine.ledger.task(fixture.dataset, fixture.period, fixture.scope)
            self.assertEqual((task["status"], task["reason"]), ("pending", None))
            self.assertFalse(engine.ledger.consumed_identity(fixture.identity.key))
            self.assertNotIn(fixture.dataset, engine.dataset_holds())
            self.assertEqual(tuple(engine.ledger.db.execute(
                "SELECT decision,approval FROM production_attempt_reviews WHERE attempt_id=?", (first,)).fetchone()),
                (self.decision, "auto:retry-empty-response"))
            reviewed, = self._events(fixture, "attempt_reviewed")
            self.assertEqual((reviewed["attempt"], reviewed["automatic"], reviewed["empty_response"]["bytes"]),
                             (first, True, 0))
            # The same identity answers 0 bytes again: no second automatic retry.
            second = self._failure(fixture, run="auto-empty-2")
            self.assertFalse(self._isolate(engine, fixture))
            refused, = self._events(fixture, "empty_response_auto_retry_refused")
            self.assertEqual((refused["attempt"], refused["reason"]),
                             (second, "review_empty_response_identity_already_retried"))
            self.assertTrue(engine.ledger.consumed_identity(fixture.identity.key))
            self.assertIsNone(engine.ledger.db.execute(
                "SELECT 1 FROM production_attempt_reviews WHERE attempt_id=?", (second,)).fetchone())

    def test_hourly_limit_registration_and_evidence_keep_the_existing_quarantine(self):
        with closing(ReviewFixture(self, dataset="HL022", target_path=self.target, period="2026-11-27")) as fixture:
            attempt = self._failure(fixture, run="auto-empty-limit")
            engine = self._engine(fixture, per_hour=1)
            engine.ledger.db.execute("INSERT INTO released_attempts VALUES(?,?,?)",
                                     (attempt + 1000, "auto:retry-empty-response", fixture.clock - 10))
            self.assertFalse(self._isolate(engine, fixture))
            refused, = self._events(fixture, "empty_response_auto_retry_refused")
            self.assertEqual(refused["reason"], "auto_empty_response_hourly_limit")
            self.assertTrue(engine.ledger.consumed_identity(fixture.identity.key))
            engine.gate_registration = replace(engine.gate_registration, production_empty_response_auto_retry_per_hour=0)
            fixture.clock += 3600
            self.assertFalse(self._isolate(engine, fixture))
            self.assertEqual(len(self._events(fixture, "empty_response_auto_retry_refused")), 1)
            engine.gate_registration = replace(engine.gate_registration, production_empty_response_auto_retry_per_hour=1)
            self.assertTrue(self._isolate(engine, fixture))
        # GATE-94: an empty early recheck that was let through counts against the same hourly limit.
        with closing(ReviewFixture(self, dataset="HL022", target_path=self.target, period="2026-11-27")) as fixture:
            self._failure(fixture, run="auto-empty-shared-limit")
            engine = self._engine(fixture, per_hour=1)
            engine.ledger.db.execute(production_review.EARLY_EMPTY_SKIPS)
            engine.ledger.db.execute("INSERT INTO production_early_recheck_empty_skips VALUES(?,?,?,?)",
                                     (-1, -1, fixture.clock - 10, "{}"))
            self.assertFalse(self._isolate(engine, fixture))
            refused, = self._events(fixture, "empty_response_auto_retry_refused")
            self.assertEqual(refused["reason"], "auto_empty_response_hourly_limit")
            fixture.clock += 3600
            self.assertTrue(self._isolate(engine, fixture))
        for case in ("unregistered", "bytes"):
            with self.subTest(case=case), closing(ReviewFixture(
                    self, dataset="HL019" if case == "unregistered" else "HL022", target_path=self.target,
                    period="2026-11-27")) as fixture:
                self._failure(fixture, run="auto-empty-" + case, target_bytes=1 if case == "bytes" else 0)
                engine = self._engine(fixture)
                self.assertFalse(self._isolate(engine, fixture))
                self.assertEqual([event["reason"] for event in self._events(fixture, "empty_response_auto_retry_refused")],
                                 [] if case == "unregistered" else ["review_request_evidence_mismatch"])
                self.assertTrue(engine.ledger.consumed_identity(fixture.identity.key))
                self.assertFalse(engine.ledger._table_exists("production_attempt_reviews"))


class ProductionEmptyResponseAutoRetryFlowTests(ProductionRouteFixture):
    async def tick_empty(self, fixture, run):
        engine, gate, behavior = await self.bind(fixture, run=run)
        behavior.error = None

        async def empty_target():
            answer = Response(status=200, payload={})
            answer.payload = b""
            answer.headers = {"content-type": "application/json"}
            request = Request(fixture.province.origin + fixture.path, response=answer, body={"date": fixture.period})
            request.post_data_json = {"date": fixture.period}
            request.frame = gate.page
            await gate.page.context.handler(Route(request, before=lambda: behavior.sent.append(fixture.path)))

        behavior.component_wire = empty_target
        with province_owner(fixture.province.id):
            engine.acquire()
            try:
                async with gate:
                    await engine.tick()
                attempt = dict(engine.ledger.last_attempt("collect"))
                return attempt, engine.dataset_holds(), engine.ledger.consumed_identity(fixture.identity.key)
            finally:
                engine.release()

    async def test_resident_tick_requeues_the_first_zero_byte_answer_and_quarantines_the_second(self):
        fixture = ReviewFixture(self, dataset="HL022", target_path=ProductionEmptyResponseReviewTests.target,
                                period="2026-11-27")
        fixture.spec.request["match_request_body"] = {"date": "{date}"}
        fixture.spec.save()
        fixture.clock = time.time()
        first, holds, consumed = await self.tick_empty(fixture, "auto-flow-1")
        self.assertEqual((first["outcome"], first["http_status"], first["reason"]),
                         ("failed", 200, "observation_business_json_invalid"))
        self.assertEqual((holds, consumed), ({}, False))
        with closing(Ledger(fixture.database, read_only=True)) as ledger:
            self.assertEqual(tuple(ledger.db.execute(
                "SELECT decision,approval FROM production_attempt_reviews WHERE attempt_id=?", (first["id"],)).fetchone()),
                ("retry-empty-response", "auto:retry-empty-response"))
            task = ledger.task(fixture.dataset, fixture.period, fixture.scope)
            self.assertEqual((task["status"], task["reason"]), ("pending", None))
        # After the worker restarts (RestartSec=300), the same item answers 0 bytes again.
        fixture.clock += 300
        second, holds, consumed = await self.tick_empty(fixture, "auto-flow-2")
        self.assertEqual((second["id"] > first["id"], second["reason"]), (True, "observation_business_json_invalid"))
        self.assertEqual((holds[fixture.dataset]["status"], holds[fixture.dataset]["reason"], consumed),
                         ("quarantined", "observation_business_json_invalid", True))

    async def run_in_process(self, fixture, second_empty):
        engine, gate, behavior = await self.bind(fixture, run="auto-flow-in-process")
        behavior.error = None
        answers = [True, second_empty]

        async def target():
            if not answers.pop(0):
                await behavior.wire(fixture.path, body={"date": fixture.period})
                return
            answer = Response(status=200, payload={})
            answer.payload = b""
            answer.headers = {"content-type": "application/json"}
            request = Request(fixture.province.origin + fixture.path, response=answer, body={"date": fixture.period})
            request.post_data_json = {"date": fixture.period}
            request.frame = gate.page
            await gate.page.context.handler(Route(request, before=lambda: behavior.sent.append(fixture.path)))

        behavior.component_wire = target
        with province_owner(fixture.province.id):
            engine.acquire()
            try:
                async with gate:
                    await engine.tick()
                    first = dict(engine.ledger.last_attempt("collect"))
                    self.assertEqual((first["outcome"], first["reason"]), ("failed", "observation_business_json_invalid"))
                    # GATE-93: the gate is closed but awaits the next operation, so accept's finished() keeps the run.
                    self.assertEqual((gate.closed, gate.blocked, gate.awaiting_target_reopen), (True, False, True))
                    self.assertEqual(engine.dataset_holds(), {})
                    sent = len(behavior.sent)
                    targets = behavior.sent.count(fixture.path)
                    delay = await engine.tick()
                    self.assertTrue(0 < delay <= 30)
                    self.assertEqual((len(behavior.sent), engine.ledger.last_attempt("collect")["id"]), (sent, first["id"]))
                    self.assertEqual(engine.state.read("status")["phase"], "empty_response_retry_wait")
                    fixture.clock += production.EMPTY_RESPONSE_RETRY_PAUSE_SECONDS
                    await engine.tick()
                    second = dict(engine.ledger.last_attempt("collect"))
                    self.assertGreater(second["id"], first["id"])
                    self.assertEqual(behavior.sent.count(fixture.path), targets + 1)
                    after = (gate.closed, gate.blocked, gate.awaiting_target_reopen, gate.empty_response_retry_pending)
                    return engine, after, second
            finally:
                engine.release()

    async def test_gate93_the_retry_waits_in_process_then_reopens_and_saves(self):
        fixture = ReviewFixture(self, dataset="HL022", target_path=ProductionEmptyResponseReviewTests.target,
                                period="2026-11-27")
        fixture.spec.request["match_request_body"] = {"date": "{date}"}
        fixture.spec.save()
        fixture.clock = time.time()
        engine, after, second = await self.run_in_process(fixture, second_empty=False)
        self.assertEqual((second["outcome"], second["reason"]), ("success", None))
        self.assertEqual(after, (False, False, False, False))
        with closing(Ledger(fixture.database, read_only=True)) as ledger:
            self.assertEqual(ledger.task(fixture.dataset, fixture.period, fixture.scope)["status"], "saved")
        events = [json.loads(line) for line in (fixture.instance / "state" / "events.jsonl").read_text().splitlines()]
        pause, = [event for event in events if event.get("phase") == "empty_response_retry_pause"]
        self.assertEqual((pause["dataset"], pause["seconds"]), (fixture.dataset, 300))

    async def test_gate93_a_second_empty_answer_in_process_still_quarantines_and_ends_the_run(self):
        fixture = ReviewFixture(self, dataset="HL022", target_path=ProductionEmptyResponseReviewTests.target,
                                period="2026-11-27")
        fixture.spec.request["match_request_body"] = {"date": "{date}"}
        fixture.spec.save()
        fixture.clock = time.time()
        engine, after, second = await self.run_in_process(fixture, second_empty=True)
        self.assertEqual((second["outcome"], second["reason"]), ("failed", "observation_business_json_invalid"))
        holds = engine.dataset_holds()
        self.assertEqual((holds[fixture.dataset]["status"], holds[fixture.dataset]["reason"]),
                         ("quarantined", "observation_business_json_invalid"))
        # No pause flag this time: the gate stays soft-stopped, so the run ends as before.
        self.assertEqual(after, (True, False, False, False))
