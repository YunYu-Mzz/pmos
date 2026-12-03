"""Retained empty pages, durable once-only attempts and read-only status."""
import asyncio
from contextlib import closing, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from pmos import cli, paging, production, production_recheck as rechecks
from pmos.contracts import ParsedArtifact
from pmos.faults import Fault
from pmos.ledger import Ledger
from pmos.production_accounting import ProductionLog
from pmos.province_registry import GateRegistration
from pmos.state import StateStore
from observation_helpers import Clock, Page, Request, Response, Route
from sampling_helpers import DECODER, fake_guard, profile
from test_production import ACCOUNT, TRIAL, approve, sample, sample_instance, set_production
from test_production_lifecycle import tree_sha


class JsonRequest(Request):
    @property
    def post_data_json(self):
        return json.loads(self.post_data)


def bind(engine, *, empty=False, http=200, login=False, wrong_period=False, response_wrong_period=False, crash=False,
         no_response=False, with_default=False):
    page = Page()
    page.url = engine.province.origin + "/#/home"
    page.page = page
    gate = production.ProductionGate(page, engine, ProductionLog(engine.ledger, "recheck-" + os.urandom(4).hex()), asyncio.Event(),
                                    dataset_paths={spec.request["path"] for spec in engine.province.datasets().values()},
                                    background_paths=(), telemetry_paths=())
    clock = Clock()
    gate.clock, gate.sleep = clock, clock.sleep
    gate.last_end = None
    wire = []

    async def invoke(request):
        period, number, size = request["args"]
        records = [] if empty else [{"period": "wrong" if response_wrong_period else period}]
        reply = Response(status=http, payload={"status": 0, "data": {"records": records,
                                "current": number, "size": size, "total": len(records)}})
        reply.headers = {"content-type": "text/html" if login else "application/json"}
        if login:
            reply.payload = b"<input type='password'>"
        if with_default:
            automatic = JsonRequest(engine.province.origin + request["path"], response=reply,
                                    body={"date": period, "page": number})
            automatic.frame = page
            async with gate.navigation("leaf", {**request, "_pmos_navigation": {"dataset": "fixture"}}):
                await gate.handle(Route(automatic, before=lambda: wire.append(("default", period, number))))
        gate.expect(page, request)
        actual = JsonRequest(engine.province.origin + request["path"], response=reply,
                             body={"date": "wrong" if wrong_period else period.replace("-", "") if len(period) == 7 else period,
                                   "page": number, "static": "2026-01-19"})
        actual.frame = page
        if no_response:
            async def no_headers():
                actual.failure = "net::ERR_CONNECTION_RESET"
                return None
            actual.response = no_headers

        def forwarded():
            if crash:
                os._exit(23)
            wire.append((request["path"], period, number))

        await gate.handle(Route(actual, before=forwarded))

    engine.transport = production.ProductionTransport(SimpleNamespace(invoke=invoke), gate)
    return gate, wire


def period_decoder(raw, contract):
    parsed = DECODER.decode(raw, contract)
    if any(row.get("period", contract["expected_period"]) != contract["expected_period"] for row in parsed.rows):
        raise Fault("fixture_response_wrong_period", "site_data")
    return ParsedArtifact(parsed.rows, parsed.empty, parsed.pagination)


class RecheckTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.data = self.root / "production"
        self.province, self.plan = profile(self.root, pages=(1,))
        env = patch.dict(os.environ, PMOS_DATA=str(self.data))
        env.start()
        self.addCleanup(env.stop)
        self.instance = self.province.instance()
        self.database = self.instance / "ledger.sqlite3"
        self.clock = 20000.0
        self.province.production_release = True

    def make_spec(self, name, kind):
        spec = self.province.datasets()["fixture"]
        spec.id = name
        spec.request["path"] = "/" + name
        if kind == "month":
            spec.period = {"kind": kind, "start": "2026-01", "end": "today"}
            spec.request["args"][0] = "{month}"
        if kind == "snapshot":
            spec.period = {"kind": kind}
        spec.save(self.province.datasets_dir / f"{name}.json")

    async def add_sample(self, name, period, *, empty=True):
        self.plan.write_text(json.dumps({"version": 1, "tasks": [{"dataset": name, "period": period, "dimensions": {}, "page": 1}]}))
        result = await sample(self.province, self.plan, self.root, empty=empty, total=1)
        self.assertTrue(result["completed_all"], result)
        return result["completed"][0]

    def handoff(self, specs):
        set_production(self.province)
        for name, matcher in specs.items():
            spec = self.province.datasets()[name]
            spec.status = "enabled"
            if matcher is not None:
                spec.request["match_request_body"] = matcher
            spec.save()
        return approve(self.province, self.root, 20, datasets=",".join(specs))

    def engine(self):
        self.clock += 10
        engine = production.ProductionEngine(self.province, ACCOUNT, SimpleNamespace(decode=period_decoder), clock=lambda: self.clock)
        self.addCleanup(engine.release)
        engine.acquire()
        return engine

    def status(self, *, mail=False, items=False):
        output = io.StringIO()
        with redirect_stdout(output):
            cli.cmd_status(self.province, SimpleNamespace(mail=mail, sampling_empty_rechecks=items))
        return json.loads(output.getvalue())

    def tombstones(self):
        with closing(Ledger(self.database, read_only=True)) as ledger:
            return [tuple(row) for row in ledger.db.execute("SELECT * FROM legacy_records ORDER BY legacy_key")]

    async def collect(self, engine, dataset, period, **kwargs):
        gate, wire = bind(engine, **kwargs)
        async with gate:
            await engine.collect(self.province.datasets()[dataset], period)
        return gate, wire

    async def test_jilin_unsent_preparation_keeps_recheck_reservation_and_holds_only_its_dataset(self):
        await self.add_sample("fixture", TRIAL)
        self.handoff({"fixture": {"date": "{date}"}})
        engine = self.engine()
        spec = self.province.datasets()["fixture"]
        identity = engine.task_identity(spec, TRIAL, page=1)
        gate, _ = bind(engine)
        reason = "jilin_native_date_picker_missing"
        engine.transport.native.invoke = AsyncMock(side_effect=Fault(reason, "local"))
        engine.state.set_control(collect=True)
        with patch.object(GateRegistration, "plan", return_value={"dataset": spec.id}):
            async with gate:
                await engine.tick()
                self.assertFalse(gate.closed)
                attempt = engine.ledger.last_attempt("collect")
                self.assertEqual((attempt["outcome"], attempt["reason"]), ("not_sent", reason))
                self.assertEqual(rechecks.recorded_attempt(engine.ledger.db, identity.key)["attempt_id"], attempt["id"])
                hold = engine.dataset_holds()[spec.id]
                self.assertEqual((hold["status"], hold["reason"], hold.get("until")), ("paused", "unsent:" + reason, None))
                engine.state.remove("dataset_holds")
                await engine.tick()
                self.assertIsNone(engine.state.blocked())
                self.assertEqual(engine.ledger.last_attempt("collect")["id"], attempt["id"])
                self.assertEqual(engine.dataset_holds()[spec.id]["reason"], "unsent:" + reason)
                engine.transport.native.invoke.assert_awaited_once()

    async def test_mixed_handoff_rechecks_day_and_month_once_and_keeps_snapshot_and_nonempty(self):
        self.make_spec("monthly", "month")
        self.make_spec("snapshot", "snapshot")
        self.make_spec("nonempty", "day")
        day = await self.add_sample("fixture", TRIAL)
        month = await self.add_sample("monthly", "2026-01")
        self.assertEqual(day["sha256"], month["sha256"])
        self.assertNotEqual(day["official_attempt_id"], month["official_attempt_id"])
        await self.add_sample("snapshot", TRIAL)
        await self.add_sample("nonempty", TRIAL, empty=False)
        self.handoff({"fixture": {"date": "{date}"}, "monthly": {"date": "{month_compact}"},
                      "snapshot": None, "nonempty": None})
        original = tree_sha(sample_instance(self.province, self.root))
        imported = self.tombstones(), tree_sha(self.instance / "samples"), tree_sha(self.instance / "evidence")
        initial = self.status(items=True)
        self.assertEqual(initial["sampling_empty_period_rechecks"]["pending"], 2)
        self.assertEqual(initial["sampling_empty_period_rechecks"]["held_missing_matcher"], 0)
        self.assertEqual({row["source_attempt_id"] for row in initial["sampling_empty_period_recheck_items"]},
                         {day["official_attempt_id"], month["official_attempt_id"]})
        for dataset, period, empty, reason, sent in (("fixture", TRIAL, True, rechecks.EMPTY, 1),
                ("monthly", "2026-01", False, "pages=1,records=1", 1),
                ("snapshot", TRIAL, True, "verified_empty_listing", 0),
                ("nonempty", TRIAL, False, "pages=1,records=1", 0)):
            engine = self.engine()
            _, wire = await self.collect(engine, dataset, period, empty=empty)
            self.assertEqual(len(wire), sent)
            self.assertEqual(engine.ledger.task(dataset, period)["reason"], reason)
            engine.release()
        self.assertEqual(tree_sha(sample_instance(self.province, self.root)), original)
        self.assertEqual(self.tombstones(), imported[0])
        self.assertEqual(tree_sha(self.instance / "samples"), imported[1])
        self.assertEqual(tree_sha(self.instance / "evidence")[Path("sampling-ledger.sqlite3")],
                         imported[2][Path("sampling-ledger.sqlite3")])
        stats = self.status(mail=True)["sampling_empty_period_rechecks"]
        self.assertEqual(stats, {"pending": 0, "held_missing_matcher": 0, "rechecked": 2, "empty": 1, "nonempty": 1,
                                 "unsettled_or_failed": 0})
        with closing(Ledger(self.database)) as ledger:
            self.assertEqual(ledger.attempts_since_handoff(), 2)
            self.assertEqual([tuple(row) for row in ledger.db.execute(
                "SELECT r.source_attempt_id,r.reason,a.reason FROM production_empty_period_rechecks r JOIN attempts a ON a.id=r.attempt_id ORDER BY a.id")],
                [(day["official_attempt_id"], rechecks.PURPOSE, rechecks.EMPTY),
                 (month["official_attempt_id"], rechecks.PURPOSE, rechecks.PURPOSE)])

    async def test_unmatched_date_rule_defers_only_this_period_and_status_does_not_mutate(self):
        note = await self.add_sample("fixture", TRIAL)
        self.handoff({"fixture": {"page": 1, "static": "2026-01-19"}})
        def durable_files():
            return {path: sha for path, sha in tree_sha(self.instance).items() if not path.name.endswith(("-wal", "-shm"))}

        before = durable_files()
        listed = self.status(items=True)["sampling_empty_period_recheck_items"]
        self.assertEqual((listed[0]["reason"], listed[0]["source_attempt_id"]), (rechecks.MATCHER_REQUIRED, note["official_attempt_id"]))
        self.assertEqual(durable_files(), before)
        engine = self.engine()
        engine.ledger.seed("fixture", ["2026-01-18"])
        gate, wire = bind(engine)
        async with gate:
            await engine.tick()
            self.assertEqual(wire, [])
            self.assertEqual(engine.ledger.task("fixture", TRIAL)["status"], "pending")
            self.assertEqual(engine.ledger.task("fixture", TRIAL)["reason"], rechecks.MATCHER_REQUIRED)
            await engine.tick()
        self.assertEqual(wire, [("/sample-data", "2026-01-18", 1)])
        self.assertFalse(engine.state.blocked())
        self.assertEqual(self.status(mail=True)["sampling_empty_period_rechecks"]["held_missing_matcher"], 1)

    async def test_r1_ledger_with_false_coverage_is_reopened_without_recreating_handoff(self):
        await self.add_sample("fixture", TRIAL)
        self.handoff({"fixture": {"date": "{date}"}})
        with closing(Ledger(self.database)) as old:
            self.assertIsNone(old.db.execute("SELECT 1 FROM sqlite_master WHERE name='production_empty_period_rechecks'").fetchone())
            old.settle_task("fixture", TRIAL, "empty", reason="verified_empty_listing")
            receipt = old.handoff()["receipt_sha256"]
        engine = self.engine()
        engine.seed()
        self.assertEqual(engine.ledger.task("fixture", TRIAL)["status"], "pending")
        _, wire = await self.collect(engine, "fixture", TRIAL, empty=True)
        self.assertEqual(wire, [("/sample-data", TRIAL, 1)])
        self.assertEqual(engine.ledger.handoff()["receipt_sha256"], receipt)
        self.assertEqual(engine.ledger.task("fixture", TRIAL)["reason"], rechecks.EMPTY)

    async def test_matching_navigation_default_is_not_admitted_as_the_recheck(self):
        await self.add_sample("fixture", TRIAL)
        self.handoff({"fixture": {"date": "{date}"}})
        engine = self.engine()
        _, wire = await self.collect(engine, "fixture", TRIAL, empty=True, with_default=True)
        self.assertEqual(wire, [("/sample-data", TRIAL, 1)])
        self.assertEqual([tuple(row) for row in engine.ledger.db.execute(
            "SELECT charged,outcome,reason FROM production_requests ORDER BY sequence")],
            [(0, "not_sent", "production_navigation_default_not_sent"), (1, "finished", None)])
        self.assertEqual(engine.ledger.task("fixture", TRIAL)["reason"], rechecks.EMPTY)

    async def test_restart_recovers_formal_empty_page_after_settlement_before_cursor(self):
        await self.add_sample("fixture", TRIAL)
        self.handoff({"fixture": {"date": "{date}"}})
        engine = self.engine()
        gate, wire = bind(engine, empty=True)
        async with gate:
            with patch.object(engine, "_page_result", side_effect=RuntimeError("synthetic interrupted checkpoint")):
                with self.assertRaisesRegex(RuntimeError, "interrupted checkpoint"):
                    await engine.collect(self.province.datasets()["fixture"], TRIAL)
        self.assertEqual(len(wire), 1)
        self.assertEqual(engine.ledger.task("fixture", TRIAL)["status"], "pending")
        engine.release()
        engine = self.engine()
        _, wire = await self.collect(engine, "fixture", TRIAL, empty=True)
        self.assertEqual(wire, [])
        self.assertEqual(engine.ledger.attempts_since_handoff(), 1)
        self.assertEqual(engine.ledger.task("fixture", TRIAL)["reason"], rechecks.EMPTY)

    async def test_preexisting_formal_empty_cache_does_not_use_recheck(self):
        await self.add_sample("fixture", TRIAL)
        self.handoff({"fixture": None})
        engine = self.engine()
        retained = engine.ledger.db.execute("SELECT * FROM production_sample_pages").fetchone()
        # Model a previously collected formal original alongside the imported page.
        engine.ledger._write("DELETE FROM production_sample_pages")
        engine.ledger._write("UPDATE legacy_records SET consumed=0")
        with patch.object(engine, "_page_result", side_effect=RuntimeError("interrupted before coverage")):
            with self.assertRaisesRegex(RuntimeError, "interrupted before coverage"):
                await self.collect(engine, "fixture", TRIAL, empty=True)
        engine.ledger._write("UPDATE legacy_records SET consumed=1")
        engine.ledger._write("INSERT INTO production_sample_pages VALUES(?,?,?,?)", tuple(retained))
        engine.release()
        engine = self.engine()
        _, wire = await self.collect(engine, "fixture", TRIAL)
        self.assertEqual(wire, [])
        self.assertEqual(engine.ledger.attempts_since_handoff(), 1)
        self.assertEqual(engine.ledger.task("fixture", TRIAL)["reason"], "verified_empty_listing")
        status = self.status(items=True)
        self.assertEqual(status["sampling_empty_period_rechecks"]["pending"], 0)
        self.assertEqual(status["sampling_empty_period_rechecks"]["rechecked"], 0)
        self.assertEqual(status["sampling_empty_period_recheck_items"][0]["status"], "covered_by_formal_query")

    async def test_hard_exit_preserves_reservation_and_prevents_second_send_after_review(self):
        await self.add_sample("fixture", TRIAL)
        self.handoff({"fixture": {"date": "{date}"}})
        script = """import asyncio, sys
from pathlib import Path
from pmos.production import ProductionEngine
from pmos.province import Province
from sampling_helpers import DECODER
from test_production import ACCOUNT, TRIAL
from test_production_recheck import bind

async def main():
    province = Province.load('jilin', Path(sys.argv[1]))
    engine = ProductionEngine(province, ACCOUNT, DECODER)
    engine.acquire()
    gate, _ = bind(engine, crash=True)
    async with gate:
        await engine.collect(province.datasets()['fixture'], TRIAL)

asyncio.run(main())
"""
        project = Path(__file__).resolve().parents[1]
        env = {**os.environ, "PYTHONPATH": ".:tests"}
        child = subprocess.run([sys.executable, "-B", "-c", script, str(self.province.directory.parent)],
                               cwd=project, env=env, timeout=8)
        self.assertEqual(child.returncode, 23)
        with closing(Ledger(self.database, read_only=True)) as ledger:
            self.assertEqual(ledger.attempts_since_handoff(), 1)
            attempt = ledger.last_attempt("collect")["id"]
            handoff = ledger.handoff()
        attached = AsyncMock()
        with self.assertRaisesRegex(ValueError, "production_unsettled_requires_review"):
            await production.accept(self.province, handoff, attach=attached, stopped=asyncio.Event(),
                                    decoder=DECODER, browser_guard=fake_guard)
        attached.assert_not_awaited()
        production.settle_unknown(self.province, attempt, record=lambda: None)
        StateStore(self.instance / "state").clear_block("production_unsettled_requests")
        engine = self.engine()
        gate, wire = bind(engine)
        async with gate:
            with self.assertRaisesRegex(Fault, rechecks.SPENT):
                await engine.collect(self.province.datasets()["fixture"], TRIAL)
            self.assertEqual(wire, [])
        self.assertEqual(engine.ledger.attempts_since_handoff(), 1)
        self.assertEqual(self.status()["sampling_empty_period_rechecks"]["unsettled_or_failed"], 1)

    async def test_formal_wire_must_match_day_and_failed_or_unknown_does_not_retry(self):
        for index, options in enumerate(({"wrong_period": True}, {"response_wrong_period": True}, {"no_response": True})):
            day = f"2026-02-{index + 1:02d}"
            await self.add_sample("fixture", day)
        self.handoff({"fixture": {"date": "{date}"}})
        for index, options in enumerate(({"wrong_period": True}, {"response_wrong_period": True}, {"no_response": True})):
            day = f"2026-02-{index + 1:02d}"
            with self.subTest(options=options):
                engine = self.engine()
                engine.ledger.seed("fixture", [day])
                gate, wire = bind(engine, **options)
                async with gate:
                    with self.assertRaises(Fault):
                        await engine.collect(self.province.datasets()["fixture"], day)
                self.assertEqual(len(wire), 0 if index == 0 else 1)
                if index == 2:
                    self.assertEqual(engine.state.blocked()["reason"], "observation_unknown_request")
                engine.release()
                engine = self.engine()
                if engine.state.blocked():
                    engine.state.clear_block("observation_unknown_request")
                gate, wire = bind(engine)
                async with gate:
                    with self.assertRaisesRegex(Fault, rechecks.SPENT):
                        await engine.collect(self.province.datasets()["fixture"], day)
                self.assertEqual(wire, [])
                engine.release()

    async def test_protection_responses_during_recheck_keep_the_hard_stop(self):
        cases = [(code, False, f"observation_http_{code}") for code in (401, 403, 412, 429)]
        cases.append((200, True, "production_auth_html"))
        for index in range(len(cases)):
            await self.add_sample("fixture", f"2026-02-{index + 1:02d}")
        self.handoff({"fixture": {"date": "{date}"}})
        for index, (code, login, reason) in enumerate(cases):
            with self.subTest(reason=reason):
                engine = self.engine()
                day = f"2026-02-{index + 1:02d}"
                engine.ledger.seed("fixture", [day])
                gate, wire = bind(engine, http=code, login=login)
                async with gate:
                    with self.assertRaisesRegex(Fault, reason):
                        await engine.collect(self.province.datasets()["fixture"], day)
                self.assertEqual(wire, [("/sample-data", day, 1)])
                self.assertEqual(engine.state.blocked()["reason"], reason)
                self.assertEqual(engine.ledger.attempts_since_handoff(), index + 1)
                engine.state.clear_block(reason)
                engine.release()

    async def test_original_tombstone_stays_active_and_other_sample_attempt_cannot_authorize(self):
        note = await self.add_sample("fixture", TRIAL)
        same_bytes = await self.add_sample("fixture", "2026-01-18")
        self.assertEqual(note["sha256"], same_bytes["sha256"])
        self.handoff({"fixture": {"date": "{date}"}})
        engine = self.engine()
        spec = self.province.datasets()["fixture"]
        identity = engine.task_identity(spec, TRIAL, "", page=1)
        self.assertFalse(rechecks.has_sampling_period_proof(engine.ledger.db, identity.key, note["official_attempt_id"], note["sha256"]))
        self.assertFalse(rechecks.has_sampling_period_proof(engine.ledger.db, identity.key, same_bytes["official_attempt_id"], note["sha256"]))
        engine._mark_period_recheck("fixture", TRIAL, "", rechecks.PURPOSE)
        with self.assertRaisesRegex(ValueError, "business_identity_already_consumed"):
            engine.ledger.begin("collect", "fixture", TRIAL, "p0001", identity=identity)
        with self.assertRaisesRegex(ValueError, "sampling_empty_period_recheck_not_authorized"):
            engine.ledger.begin("collect", "fixture", TRIAL, "p0001", identity=identity,
                                sampling_recheck=same_bytes["official_attempt_id"])
        gate, wire = bind(engine)
        request = paging.apply(spec.build(TRIAL), spec.request["pagination"], 1)
        async with gate:
            with self.assertRaisesRegex(Fault, "sampling_empty_period_request_mismatch"):
                await engine.request("collect", {**request, "path": "/outside"}, spec.response,
                                     dataset="fixture", period=TRIAL, scope="p0001", identity=identity,
                                     sampling_recheck=note["official_attempt_id"])
        self.assertEqual(wire, [])
        self.assertTrue(engine.ledger.consumed_identity(identity.key))
        self.assertEqual(engine.ledger.attempts_since_handoff(), 0)
