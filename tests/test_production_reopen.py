"""GATE-16 against the production scheduler and gate, with synthetic answers only."""
import asyncio
from contextlib import ExitStack, closing, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from pmos import cli, periods, production, production_quarantine, production_reopen as reopen, production_review, queue_compat
from pmos import production_early_recheck as early
from pmos.archive import Archive
from pmos.browser.observation import province_owner
from pmos.contracts import ParsedArtifact
from pmos.faults import Fault
from pmos.ledger import CONSUMED_IDENTITY, CONSUMED_REFUSAL, Ledger
from pmos.production_accounting import ProductionLog, initialize_accounting
from pmos.production_handoff import SOURCE
from pmos.province import Province, province_ids
from pmos.province_registry import GateRegistration
from pmos.spec import DatasetSpec, scope_key
from pmos.state import StateStore
from observation_helpers import Page, Request, Response, Route
from test_production import ACCOUNT, CODE
from test_production_lifecycle import tree_sha

PID = "heilongjiang"
DAY, PREVIOUS = "2026-11-25", "2026-11-24"
MONTH, OLDER_MONTH = "2026-10", "2026-09"
APPROVAL = "  同意对合成夹具执行本次操作\n保留原件。  "
OLD_REASON = "heilongjiang_candidate_nonempty_fields_unreviewed"
FIRST_NONEMPTY = "heilongjiang_nonempty_schema_not_yet_observed"
SMALL_TABLE_BINDINGS = "heilongjiang_small_table_reviewed_profile_and_bindings_required"
SMALL_TABLE_INTERVAL = "heilongjiang_small_table_plan_interval_changed"
OLD_HOLD = {"status": "paused", "reason": "consumed_identity_requires_review", "at": "2026-11-25T01:05:00"}


def decode(raw, contract):
    data = json.loads(raw)["data"]
    proof = None
    if isinstance(data, dict):
        if (data["page"], data["size"]) != (contract["request_page"], contract["request_page_size"]):
            raise Fault("fixture_pagination_mismatch", "site_data")
        rows = data["rows"]
        proof = {"reported_total": data["total"], "all_pages_verified": data["total"] == len(rows)}
    else:
        rows = data
    if rows and (failure := contract.get("reject_nonempty")):
        raise Fault(*failure)
    return ParsedArtifact(rows, not rows, proof)


DECODER = SimpleNamespace(decode=decode)


class ProductionCollectionFixture:
    province_id = PID

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        profiles = self.root / "provinces"
        directory = profiles / self.province_id
        (directory / "datasets").mkdir(parents=True)
        (directory / "province.json").write_text(json.dumps({"id": self.province_id, "name": "合成省份", "origin": "https://example.invalid",
            "release": {"mode": "production"}, "policy": {"response_interval_seconds": 0.2, "request_timeout_seconds": 10}}))
        self.province = Province.load(self.province_id, profiles)
        stack.enter_context(patch.dict(os.environ, PMOS_DATA=str(self.root / "instances")))
        stack.enter_context(patch("pmos.browser.observation._province_lock_directory", return_value=self.root / "owners"))
        stack.enter_context(patch.object(cli, "PROVINCES", profiles))
        stack.enter_context(patch.object(cli, "province_ids", return_value=province_ids(profiles)))
        load = Province.load
        stack.enter_context(patch.object(Province, "load", side_effect=lambda pid: load(pid, profiles)))
        stack.enter_context(patch.object(cli, "_production_page", side_effect=AssertionError("browser_attachment")))
        stack.enter_context(patch.object(GateRegistration, "plan", lambda _, spec: {"dataset": spec.id}))
        stack.enter_context(patch("pmos.sampling_decoders.load_decoder", return_value=DECODER))
        stack.enter_context(patch.object(production_quarantine, "load_decoder", return_value=DECODER))
        stack.enter_context(patch.object(reopen, "epoch", lambda: self.clock))
        stack.enter_context(patch.object(periods, "today", lambda: datetime.fromtimestamp(self.clock, periods.CHINA).date()))
        stack.enter_context(patch("pmos.engine.today", lambda: periods.today()))
        self.instance = self.province.instance()
        self.database = self.instance / "ledger.sqlite3"
        self.state = StateStore(self.instance / "state")
        self.wire = []
        self.wire_choices = []
        self.set_time("2026-11-25T01:50:00")

    def set_time(self, iso):
        self.clock = datetime.fromisoformat(iso).replace(tzinfo=periods.CHINA).timestamp()

    def fixture(self, dataset, selected, **spec_options):
        self.write_spec(dataset, **spec_options)
        self.handoff({dataset: selected})

    def write_spec(self, dataset, *, kind="day", paginated=False, reject_nonempty=None, lag=0, automatic=False, choices=()):
        placeholder, start = ("{month}", "2026-01") if kind == "month" else ("{date}", "2026-01-01")
        request = {"transport": "component", "method": "POST", "path": "/data/" + dataset, "frame": "/#/home",
                   "component": "Fixture", "call": "query", "args": [placeholder, 1], "match_request_body": {"date": placeholder}}
        if paginated:
            request["pagination"] = {"page": "args.1", "page_size": 1, "records": "data.rows", "total": "data.total"}
        period = {"kind": kind, "start": start}
        if kind == "day":
            period.update(lag_days=lag)
            if automatic is not True:
                period["early_recheck"] = {"enabled": False} if automatic is False else automatic
        spec = DatasetSpec(dataset, dataset, "enabled", period, request, {"kind": "json"},
                           source={"decoder_contract": {"profile": "fixture", "reject_nonempty": reject_nonempty},
                                   "empty_response_policy": "continue"})
        if choices:
            scripts = self.province.directory / "scripts"
            scripts.mkdir(exist_ok=True)
            (scripts / "fixture.js").write_text("async () => ({})")
            spec.scopes = [{"choice": choice} for choice in choices]
            spec.keep_unscoped_legacy = True
            spec.scoped_request = {"prepare": [{"script": "fixture", "args": {
                "prepareOptionValue": "{scope[choice]}", "preparePeriod": "{date}"}}],
                "match_request_body": {"date": "{date}", "choice": "{scope[choice]}"}}
        spec.save(self.province.datasets_dir / f"{dataset}.json")

    def handoff(self, selected, *, budget=30):
        with province_owner(self.province_id):
            engine = self.engine()
            try:
                engine.acquire()
                ledger = engine.ledger
                initialize_accounting(ledger)
                queue_compat.import_sampling_shadow(ledger, [], self.province_id, ACCOUNT, snapshot_sha256="a" * 64)
                ledger.grant_handoff({"version": 1, "province": self.province_id, "account_alias": ACCOUNT,
                    "legacy_owner": {"stopped_evidence": True}, "scope": list(selected),
                    "snapshots": [{"source_id": SOURCE, "snapshot_sha256": "a" * 64}],
                    "request_budget": budget, "code_sha": CODE, "approval": APPROVAL, "session": {}, "seeding": "legacy_pending_only"})
                for dataset, labels in selected.items():
                    ledger.seed(dataset, labels)
                self.state.set_control(collect=True)
            finally:
                engine.release()

    def engine(self):
        return production.ProductionEngine(self.province, ACCOUNT, DECODER, clock=lambda: self.clock)

    async def tick(self, dataset, *, rows=None, total=None, http=200, start_delay=0, fail_settlement=False,
                   navigation=False, unsent=False, unknown=False, foreign=None, target_wait=None, prepare=None,
                   empty_body=False, awaiting=None):
        self.clock += 1
        with province_owner(self.province_id):
            engine = self.engine()
            try:
                engine.acquire()
                page = Page()
                page.page = page
                spec = self.province.datasets()[dataset]
                path = spec.request["path"]
                paths = {path} if foreign is None else {path, foreign}
                gate = production.ProductionGate(page, engine, ProductionLog(engine.ledger, f"fixture-{self.clock}"),
                    asyncio.Event(), dataset_paths=paths, background_paths=(), telemetry_paths=())
                if foreign is not None:
                    gate.interval = 0
                if target_wait:
                    gate.navigation_registration = replace(gate.navigation_registration, production_target_start_timeout_seconds=0.02)
                    if target_wait == "preparation_timeout":
                        gate.timeout = 0.01

                async def invoke(request):
                    origin = page.url.split("/#", 1)[0]
                    for _ in range(navigation):
                        async with gate.navigation("leaf", request):
                            nav = Request(origin + "/fixture/navigation", response=Response(payload={"status": 0, "data": []}))
                            nav.answer.headers = {"content-type": "application/json"}
                            nav.frame = page
                            await gate.handle(Route(nav))
                        if foreign is not None:
                            self.clock += 0.25  # Advance the durable pacing clock between synthetic navigation responses.
                    self.clock += start_delay
                    if prepare is not None:
                        await prepare(gate, request)
                    if unsent:
                        raise Fault("component_missing", "local", unsent=True)
                    if foreign is not None:
                        if target_wait == "call_timeout":
                            gate.expect(page, request)
                        late = Request(origin + foreign)
                        late.frame = page
                        route = Route(late)
                        await gate.handle(route)
                        self.assertEqual((route.continue_calls, route.abort_calls), (0, 1))
                        self.assertFalse(gate.closed)
                    if target_wait == "preparation_timeout":
                        await asyncio.Future()
                    if target_wait:
                        return
                    period, number = request["args"]
                    data = rows if total is None else {"rows": rows, "page": number, "size": 1, "total": total}
                    response = Response(status=http, payload={"status": 0, "message": "", "data": data})
                    response.headers = {"content-type": "application/json"}
                    if empty_body:
                        response.payload = b""
                    actual = Request(origin + request["path"], response=response, body=request["match_request_body"])
                    if unknown:
                        actual.answer = None
                    actual.frame = page
                    actual.post_data_json = json.loads(actual.post_data)
                    gate.expect(page, request)
                    def forwarded():
                        self.wire.append((request["path"].rsplit("/", 1)[-1], period, number))
                        self.wire_choices.append(actual.post_data_json.get("choice"))

                    await gate.handle(Route(actual, before=forwarded))

                engine.transport = production.ProductionTransport(SimpleNamespace(invoke=invoke), gate)
                async with gate:
                    if fail_settlement:
                        with (patch.object(reopen, "record_replacement", side_effect=OSError("fixture settlement interruption")),
                              self.assertRaises(OSError)):
                            await engine.tick()
                    else:
                        await engine.tick()
                    if target_wait:
                        self.assertTrue(gate.awaiting_target_reopen)
                    if awaiting is not None:
                        self.assertEqual(gate.awaiting_target_reopen, awaiting)
            finally:
                engine.release()

    def invoke(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with (redirect_stdout(out), redirect_stderr(err),
              patch.object(Province, "browser_config", side_effect=AssertionError("browser_config_read"))):
            status = cli.main([PID, *args])
        return status, out.getvalue(), err.getvalue()

    def authorize(self, dataset, *selected, reason="request_fixed", approval=APPROVAL):
        return self.invoke("reopen-settled", dataset, *selected, "--reason", reason, "--approval", approval)

    def accept(self, attempt=1053):
        return self.invoke("accept-quarantined", str(attempt), "--approval", APPROVAL)

    def change_decoder(self, dataset, failure=None):
        spec = self.province.datasets()[dataset]
        spec.source["decoder_contract"]["reject_nonempty"] = failure
        spec.save()

    def refusal(self, run, code):
        before = tree_sha(self.instance)
        self.assertEqual(run(), (2, "", f"error: {code}\n"))
        self.assertEqual(tree_sha(self.instance), before)

    def task(self, dataset, period, scope=""):
        with closing(Ledger(self.database, read_only=True, immutable=True)) as ledger:
            return dict(ledger.task(dataset, period, scope))

    def entries(self, table):
        with closing(Ledger(self.database, read_only=True, immutable=True)) as ledger:
            return [dict(row) for row in ledger.db.execute(f"SELECT * FROM {table}")]


class ReopenTests(ProductionCollectionFixture, unittest.IsolatedAsyncioTestCase):


    def backfill_early(self, *args):
        return self.invoke("backfill-early-rechecks", *args)

    async def test_early_saved_rechecks_at_threshold_once_with_its_own_identity(self):
        dataset = "HL022"
        self.fixture(dataset, [DAY], automatic=True)
        await self.tick(dataset, rows=[{"fixture": 1}])
        old = self.task(dataset, DAY)
        plan, = self.entries("production_settled_recollections")
        check, = self.entries("production_early_rechecks")
        self.assertEqual((plan["dataset"], plan["period"], plan["scope"], plan["source_attempt_id"],
                          plan["original_status"], plan["original_sha256"]),
                         (dataset, DAY, "", 1, "saved", old["artifact_sha256"]))
        self.assertEqual(check["first_target_started_at"], self.entries("production_requests")[0]["started_at"])
        self.assertEqual(check["due_at"] - check["complete_at"], 7200)
        identity = replace(self.engine_identity(dataset, DAY), operation=reopen.EARLY_PURPOSE)
        with closing(Ledger(self.database, clock=lambda: self.clock)) as ledger:
            with self.assertRaisesRegex(ValueError, "settled_recollection_not_authorized"):
                ledger.begin("collect", dataset, DAY, identity=identity)
            with self.assertRaisesRegex(ValueError, "settled_recollection_not_authorized"):
                ledger.begin("collect", dataset, DAY, identity=identity, settled_recollection=1)
        self.set_time("2026-11-26T01:59:58")
        await self.tick(dataset, rows=[{"fixture": 9}])
        self.assertEqual(len(self.wire), 1)
        self.assertEqual(self.task(dataset, DAY), old)
        originals = tree_sha(self.instance / "original")
        await self.tick(dataset, rows=[{"fixture": 1}])
        await self.tick(dataset, rows=[{"fixture": 9}])
        self.assertEqual(self.wire, [(dataset, DAY, 1)] * 2)
        self.assertEqual(self.task(dataset, DAY), old)
        self.assertEqual(tree_sha(self.instance / "original"), originals)
        self.assertEqual(self.entries("production_budget")[0]["used"], 2)
        check, = self.entries("production_early_rechecks")
        self.assertEqual((check["status"], check["checked_sha256"]), ("unchanged", old["artifact_sha256"]))
        self.assertIsNone(self.entries("production_settled_recollections")[0]["superseded_at"])
        self.assertEqual(self.entries("production_settled_recollection_attempts")[0]["identity_key"], identity.key)
        self.assertEqual(len({row["identity_key"] for row in self.entries("attempt_identities")}), 2)

    async def test_early_empty_becomes_saved_and_preserves_original_empty_body(self):
        dataset = "HL022"
        self.fixture(dataset, [DAY], automatic={"grace_seconds": 0})
        await self.tick(dataset, rows=[])
        old, = Archive(self.instance / "responses", PID).records(dataset)
        plan, = self.entries("production_settled_recollections")
        self.assertEqual(json.loads(plan["source_attempts_json"])[""]["response_sha256"], old["sha256"])
        self.assertEqual(self.task(dataset, DAY)["status"], "empty")
        self.set_time("2026-11-25T23:59:59")
        await self.tick(dataset, rows=[{"fixture": 2}])
        plan, = self.entries("production_settled_recollections")
        self.assertEqual(plan["replacement_sha256"], self.task(dataset, DAY)["artifact_sha256"])
        self.assertEqual((plan["original_status"], plan["replacement_status"]), ("empty", "saved"))
        self.assertTrue(Archive(self.instance / "responses", PID).verify(old))
        self.assertEqual([e["status"] for e in self.entries("production_early_rechecks")], ["replaced"])

    async def test_early_paginated_uses_first_target_and_compares_every_page(self):
        dataset = "HL022"
        self.fixture(dataset, [DAY], automatic=True, paginated=True)
        self.set_time("2026-11-25T23:59:58")
        await self.tick(dataset, rows=[{"fixture": 1}], total=2)
        await self.tick(dataset, rows=[{"fixture": 2}], total=2)
        old = self.task(dataset, DAY)
        originals = tree_sha(self.instance / "original")
        check, = self.entries("production_early_rechecks")
        self.assertLess(check["first_target_started_at"], check["complete_at"])
        self.assertGreaterEqual(self.entries("production_requests")[1]["started_at"], check["complete_at"])
        self.set_time("2026-11-26T02:00:00")
        await self.tick(dataset, rows=[{"fixture": 3}], total=2)
        self.assertEqual(tree_sha(self.instance / "original"), originals)
        self.assertEqual(self.task(dataset, DAY), old)
        self.assertEqual(self.state.read("page_cursor")["page"], 2)
        await self.tick(dataset, rows=[{"fixture": 2}], total=2)
        self.assertEqual([entry[2] for entry in self.wire], [1, 2, 1, 2])
        self.assertEqual(self.entries("production_early_rechecks")[0]["status"], "replaced")
        self.assertEqual(self.entries("production_settled_recollections")[0]["replacement_sha256"], old["artifact_sha256"])
        manifest = Archive(self.instance / "original", PID).records(dataset)
        self.assertEqual([m["page"] for m in manifest], [1, 2, 1])
        self.assertTrue(all(Archive(self.instance / "original", PID).verify(record) for record in manifest))

    async def test_early_lag_uses_target_start_even_when_navigation_started_before_midnight(self):
        dataset = "HL022"
        self.fixture(dataset, [PREVIOUS], automatic=True, lag=1)
        self.set_time("2026-11-25T23:59:57")
        await self.tick(dataset, rows=[{"fixture": 1}], navigation=True, start_delay=2)
        navigation, target = self.entries("production_requests")
        spec = self.province.datasets()[dataset]
        self.assertLess(navigation["started_at"], early.complete_at(spec, PREVIOUS))
        self.assertEqual(target["started_at"], early.complete_at(spec, PREVIOUS))
        self.assertEqual(self.task(dataset, PREVIOUS)["status"], "saved")
        result = json.loads(self.backfill_early("--dry-run")[1])
        self.assertEqual(result["datasets"], {dataset: {"already_complete": 1}})

    def test_day_complete_boundaries_use_lag_and_spec_timezone(self):
        for day, lag, tz, expected in (
                ("2026-11-30", 0, "Asia/Shanghai", "2026-12-01T00:00:00+08:00"),
                ("2026-12-31", 1, "Asia/Shanghai", "2027-01-02T00:00:00+08:00"),
                ("2026-12-31", 0, "UTC", "2027-01-01T00:00:00+00:00")):
            with self.subTest(day=day, lag=lag, tz=tz):
                spec = SimpleNamespace(period={"lag_days": lag, "timezone": tz})
                self.assertEqual(early.complete_at(spec, day), datetime.fromisoformat(expected).timestamp())

    async def test_early_after_priority_and_dataset_pause_then_resume(self):
        dataset = "HL005"
        self.fixture(dataset, [PREVIOUS, DAY], automatic={"priority": "after"})
        await self.tick(dataset, rows=[])
        self.set_time("2026-11-26T02:00:00")
        self.state.write("dataset_holds", {dataset: {"reason": "paused_for_review", "status": "paused"}})
        await self.tick(dataset, rows=[])
        self.assertEqual(self.wire, [(dataset, DAY, 1)])
        self.assertEqual(self.entries("production_early_rechecks")[0]["status"], "pending")
        self.state.write("dataset_holds", {})
        await self.tick(dataset, rows=[])
        await self.tick(dataset, rows=[])
        self.assertEqual([entry[1] for entry in self.wire], [DAY, PREVIOUS, DAY])
        self.assertEqual(self.entries("production_early_rechecks")[0]["status"], "unchanged")

    async def test_early_default_priority_and_table_switch_override(self):
        dataset = "HL022"
        self.fixture(dataset, [PREVIOUS, DAY], automatic=True)
        await self.tick(dataset, rows=[{"fixture": 1}])
        old = self.task(dataset, DAY)
        self.set_time("2026-11-26T02:00:00")
        spec = self.province.datasets()[dataset]
        spec.period["early_recheck"] = {"enabled": False}
        spec.save()
        await self.tick(dataset, rows=[{"fixture": 2}])
        self.assertEqual(self.task(dataset, DAY), old)
        self.assertEqual([entry[1] for entry in self.wire], [DAY, PREVIOUS])
        spec.period.pop("early_recheck")
        spec.save()
        with closing(Ledger(self.database)) as ledger:
            ledger.seed(dataset, ["2026-11-23"])
        await self.tick(dataset, rows=[{"fixture": 3}])
        self.assertEqual([entry[1] for entry in self.wire], [DAY, PREVIOUS, DAY])
        self.assertEqual(self.entries("production_early_rechecks")[0]["status"], "replaced")

    async def test_early_recheck_unsent_preserves_original_and_never_retries(self):
        dataset = "HL022"
        self.fixture(dataset, [DAY], automatic=True)
        await self.tick(dataset, rows=[{"fixture": 1}])
        old = self.task(dataset, DAY)
        self.set_time("2026-11-26T02:00:00")
        await self.tick(dataset, unsent=True)
        self.set_time("2026-11-27T02:00:00")
        await self.tick(dataset, rows=[{"fixture": 2}])
        self.assertEqual(self.wire, [(dataset, DAY, 1)])
        self.assertEqual(self.task(dataset, DAY), old)
        self.assertEqual(self.entries("production_early_rechecks")[0]["status"], "not_sent")
        self.assertEqual(self.entries("attempts")[-1]["outcome"], "not_sent")

    def events(self):
        return [json.loads(line) for line in (self.instance / "state" / "events.jsonl").read_text().splitlines()]

    async def test_gate94_an_empty_early_recheck_keeps_its_original_and_the_table_running(self):
        # Heilongjiang 2026-12-02 02:17: a 0-byte early recheck of HL022 quarantined the whole table.
        dataset = "HL022"
        self.fixture(dataset, [DAY], automatic=True)
        await self.tick(dataset, rows=[{"fixture": 1}])
        old = self.task(dataset, DAY)
        self.set_time("2026-11-26T02:00:00")
        await self.tick(dataset, empty_body=True, awaiting=True)
        self.assertEqual(self.wire, [(dataset, DAY, 1)] * 2)
        self.assertEqual(self.task(dataset, DAY), old)
        check, = self.entries("production_early_rechecks")
        self.assertEqual((check["status"], check["result_reason"]), ("failed", "observation_business_json_invalid"))
        recheck = self.entries("attempts")[-1]
        self.assertEqual((recheck["outcome"], recheck["http_status"], recheck["reason"]),
                         ("failed", 200, "observation_business_json_invalid"))
        skip, = self.entries("production_early_recheck_empty_skips")
        self.assertEqual((skip["source_attempt_id"], skip["attempt_id"]), (1, recheck["id"]))
        self.assertEqual(self.state.read("dataset_holds", {}) or {}, {})
        skipped, = [event for event in self.events() if event["phase"] == "early_recheck_empty_response_skipped"]
        self.assertEqual((skipped["dataset"], skipped["source_attempt_id"], skipped["original_sha256"],
                          skipped["empty_response"]["bytes"], skipped["automatic"]),
                         (dataset, 1, old["artifact_sha256"], 0, True))
        pause, = [event for event in self.events() if event["phase"] == "empty_response_retry_pause"]
        self.assertEqual((pause["attempt"], pause["seconds"]), (recheck["id"], 300))
        # Still one-shot: the early recheck is never sent again and the original stays.
        self.set_time("2026-11-27T02:00:00")
        await self.tick(dataset, rows=[{"fixture": 2}])
        self.assertEqual(len(self.wire), 2)
        self.assertEqual(self.task(dataset, DAY), old)

    async def test_gate94_over_the_shared_hourly_limit_an_empty_early_recheck_still_quarantines(self):
        dataset = "HL022"
        self.fixture(dataset, [DAY], automatic=True)
        await self.tick(dataset, rows=[{"fixture": 1}])
        old = self.task(dataset, DAY)
        self.set_time("2026-11-26T02:00:00")
        with closing(Ledger(self.database, clock=lambda: self.clock)) as ledger:
            with ledger.db:
                ledger.db.execute(production_review.EARLY_EMPTY_SKIPS)
                ledger.db.executemany("INSERT INTO production_early_recheck_empty_skips VALUES(?,?,?,?)",
                                      [(-n, -n, self.clock, "{}") for n in range(1, 7)])
        await self.tick(dataset, empty_body=True, awaiting=False)
        holds = self.state.read("dataset_holds")
        self.assertEqual((holds[dataset]["status"], holds[dataset]["reason"]),
                         ("quarantined", "observation_business_json_invalid"))
        self.assertEqual(self.task(dataset, DAY), old)
        self.assertEqual(self.entries("production_early_rechecks")[0]["status"], "failed")
        self.assertEqual(len(self.entries("production_early_recheck_empty_skips")), 6)
        refused, = [event for event in self.events() if event["phase"] == "early_recheck_empty_response_refused"]
        self.assertEqual(refused["reason"], "auto_empty_response_hourly_limit")
        self.assertFalse([event for event in self.events() if event["phase"] == "empty_response_retry_pause"])

    async def test_gate94_an_unregistered_table_keeps_the_old_quarantine(self):
        dataset = "HL020"
        self.fixture(dataset, [DAY], automatic=True)
        await self.tick(dataset, rows=[{"fixture": 1}])
        self.set_time("2026-11-26T02:00:00")
        await self.tick(dataset, empty_body=True, awaiting=False)
        holds = self.state.read("dataset_holds")
        self.assertEqual((holds[dataset]["status"], holds[dataset]["reason"]),
                         ("quarantined", "observation_business_json_invalid"))
        self.assertFalse([event for event in self.events()
                          if event["phase"].startswith("early_recheck_empty_response")])

    async def test_early_recheck_collects_after_a_late_foreign_dataset_route(self):
        dataset = "HL020"
        self.fixture(dataset, [DAY], automatic=True)
        await self.tick(dataset, rows=[{"fixture": 1}])
        self.set_time("2026-11-26T02:00:00")
        await self.tick(dataset, rows=[{"fixture": 2}], navigation=2, foreign="/data/HL016")
        self.assertEqual(self.wire, [(dataset, DAY, 1)] * 2)
        self.assertEqual(self.entries("production_early_rechecks")[0]["status"], "replaced")
        self.assertEqual(self.entries("attempts")[-1]["outcome"], "success")
        self.assertEqual([(r["path"], r["outcome"], r["charged"], r["reason"]) for r in self.entries("production_requests")[1:]],
                         [("/fixture/navigation", "finished", 1, None)] * 2 +
                         [("/data/HL016", "not_sent", 0, production.FOREIGN_DATASET_NOT_SENT), ("/data/HL020", "finished", 1, None)])
        self.assertIsNone(self.state.blocked())

    async def check_early_recheck_without_target(self, wait):
        dataset = "HL020"
        self.fixture(dataset, [DAY], automatic=True)
        await self.tick(dataset, rows=[{"fixture": 1}])
        old = self.task(dataset, DAY)
        self.set_time("2026-11-26T02:00:00")
        await self.tick(dataset, navigation=2, foreign="/data/HL016", target_wait=wait)
        attempt = self.entries("attempts")[-1]
        self.assertEqual((attempt["dataset"], attempt["outcome"], attempt["reason"]),
                         (dataset, "not_sent", production.TARGET_NOT_SENT))
        request_rows = [r for r in self.entries("production_requests") if r["attempt_id"] == attempt["id"]]
        self.assertEqual([(r["path"], r["outcome"], r["charged"], r["http_status"]) for r in request_rows],
                         [("/fixture/navigation", "finished", 1, 200)] * 2 + [("/data/HL016", "not_sent", 0, None)])
        self.assertEqual(self.task(dataset, DAY), old)
        self.assertEqual(self.entries("production_early_rechecks")[-1]["status"], "not_sent")
        hold = (self.state.read("dataset_holds") or {})[dataset]
        self.assertEqual(hold["reason"], "unsent:" + production.TARGET_NOT_SENT)
        self.assertGreater(hold["until"], self.clock)
        self.assertIsNone(self.state.blocked())
        with closing(Ledger(self.database, read_only=True)) as ledger:
            identity = self.entries("production_settled_recollection_attempts")[-1]["identity_key"]
            self.assertFalse(ledger.consumed_identity(identity))
            self.assertFalse(ledger.unsettled())
        self.assertEqual(self.wire, [(dataset, DAY, 1)])

    async def test_early_recheck_call_timeout_after_a_late_foreign_route_is_unsent(self):
        await self.check_early_recheck_without_target("call_timeout")

    async def test_early_recheck_preparation_timeout_after_a_late_foreign_route_is_unsent(self):
        await self.check_early_recheck_without_target("preparation_timeout")

    async def test_early_paginated_unknown_after_first_page_leaves_originals_and_does_not_resend(self):
        dataset = "HL022"
        self.fixture(dataset, [DAY], automatic=True, paginated=True)
        await self.tick(dataset, rows=[{"fixture": 1}], total=2)
        await self.tick(dataset, rows=[{"fixture": 2}], total=2)
        old = self.task(dataset, DAY)
        originals = tree_sha(self.instance / "original")
        self.set_time("2026-11-26T02:00:00")
        await self.tick(dataset, rows=[{"fixture": 3}], total=2)
        await self.tick(dataset, unknown=True)
        self.assertEqual(self.entries("production_early_rechecks")[0]["status"], "unknown")
        self.assertIsNotNone(self.state.blocked())
        self.state.clear_block(self.state.blocked()["reason"])
        await self.tick(dataset, rows=[{"fixture": 4}], total=2)
        self.assertEqual(tree_sha(self.instance / "original"), originals)
        self.assertEqual(self.task(dataset, DAY), old)
        self.assertEqual([entry[2] for entry in self.wire], [1, 2, 1, 2])

    async def test_early_decoder_failure_keeps_old_result_then_acceptance_can_replace(self):
        dataset = "HL022"
        self.fixture(dataset, [DAY], automatic=True, reject_nonempty=(FIRST_NONEMPTY, "site_data"))
        await self.tick(dataset, rows=[])
        old = self.task(dataset, DAY)
        self.set_time("2026-11-26T02:00:00")
        await self.tick(dataset, rows=[{"fixture": 1}])
        self.assertEqual(self.task(dataset, DAY), old)
        self.assertEqual(self.entries("production_early_rechecks")[0]["status"], "failed")
        self.change_decoder(dataset)
        status, _, error = self.accept(2)
        self.assertEqual((status, error), (0, ""))
        self.assertEqual(self.task(dataset, DAY)["status"], "saved")
        self.assertEqual([e["status"] for e in self.entries("production_early_rechecks")], ["replaced"])
        self.assertIsNotNone(self.entries("production_settled_recollections")[0]["superseded_at"])

    async def test_early_replacement_resumes_from_spool_after_interrupted_commit(self):
        dataset = "HL022"
        self.fixture(dataset, [DAY], automatic=True)
        await self.tick(dataset, rows=[{"fixture": 1}])
        old = self.task(dataset, DAY)
        self.set_time("2026-11-26T02:00:00")
        await self.tick(dataset, rows=[], fail_settlement=True)
        self.assertEqual(self.task(dataset, DAY), old)
        self.assertEqual(self.entries("production_early_rechecks")[0]["status"], "pending")
        self.state.clear_block("internal_error")
        await self.tick(dataset, rows=[{"fixture": 3}])
        self.assertEqual((self.task(dataset, DAY)["status"], self.task(dataset, DAY)["artifact_sha256"]), ("empty", None))
        self.assertEqual(self.entries("production_early_rechecks")[0]["status"], "replaced")
        self.assertEqual(self.wire, [(dataset, DAY, 1)] * 2)

    async def test_early_backfill_36_days_and_independent_scopes_is_read_only_then_idempotent(self):
        dataset, lagged = "HL002", "HL005"
        choices = tuple(f"选项{i}" for i in range(13))
        self.write_spec(dataset, choices=choices[:7])
        self.write_spec(lagged, lag=1, choices=choices)
        self.handoff({dataset: [DAY], lagged: [PREVIOUS, DAY]}, budget=60)
        with closing(Ledger(self.database, clock=lambda: self.clock)) as ledger:
            for name, labels in ((dataset, (DAY,)), (lagged, (PREVIOUS, DAY))):
                for scope, _ in self.province.datasets()[name].scope_items():
                    ledger.seed(name, labels, scope)
        for _ in range(8):
            await self.tick(dataset, rows=[{"fixture": 1}])
        for _ in range(14):
            await self.tick(lagged, rows=[])
        self.set_time("2026-11-26T00:15:00")
        for _ in range(14):
            await self.tick(lagged, rows=[])
        self.assertEqual(len(self.wire), 36)
        before = tree_sha(self.instance)
        self.assertEqual(json.loads(self.backfill_early("--dry-run")[1])["eligible"], 0)
        self.assertEqual(tree_sha(self.instance), before)
        for name in (dataset, lagged):
            spec = self.province.datasets()[name]
            spec.period.pop("early_recheck")
            spec.save()
        self.refusal(self.backfill_early, "approval_required")
        status, output, error = self.backfill_early("--dry-run")
        self.assertEqual((status, error), (0, ""))
        report = json.loads(output)
        self.assertEqual((report["eligible"], report["registered"], report["by_period"]), (36, 0, {PREVIOUS: 14, DAY: 22}))
        self.assertEqual(tree_sha(self.instance), before)
        old = self.entries("tasks")
        self.assertEqual(json.loads(self.backfill_early("--approval", APPROVAL)[1])["registered"], 36)
        registrations = self.entries("production_settled_recollections")
        self.assertEqual(len({(r["dataset"], r["period"], r["scope"]) for r in registrations}), 36)
        self.assertEqual(self.entries("tasks"), old)
        before = tree_sha(self.instance)
        self.assertEqual(json.loads(self.backfill_early("--approval", APPROVAL)[1])["registered"], 0)
        self.assertEqual(tree_sha(self.instance), before)
        completed = [r for r in self.entries("production_early_rechecks") if r["complete_at"] <
                     datetime(2026, 11, 27, tzinfo=periods.CHINA).timestamp()]
        self.assertEqual(len(completed), 22)
        self.set_time("2026-11-26T03:00:00")
        for _ in range(8):
            await self.tick(dataset, rows=[{"fixture": 2}])
        self.assertCountEqual(self.wire_choices[-8:], [None, *choices[:7]])
        scope = scope_key({"choice": choices[0]})
        self.assertNotEqual(self.task(dataset, DAY, scope)["artifact_sha256"], next(
            task["artifact_sha256"] for task in old if (task["dataset"], task["period"], task["scope"]) == (dataset, DAY, scope)))

    async def test_early_backfill_covers_hl010_legacy_quarantine_acceptance(self):
        await self.isolate_1053()
        self.assertEqual(self.accept()[0], 0)
        spec = self.province.datasets()["HL010"]
        spec.period.pop("early_recheck")
        spec.save()
        self.assertEqual(json.loads(self.backfill_early("--approval", APPROVAL)[1])["registered"], 1)
        self.assertEqual(self.entries("production_early_rechecks")[0]["source_attempt_id"], 1053)

    async def test_request_fixed_reopens_both_months_reuses_no_old_answer_and_spends_once(self):
        self.fixture("HL065", [MONTH, OLDER_MONTH], kind="month")
        await self.tick("HL065", rows=[])
        await self.tick("HL065", rows=[])
        old_attempts = self.entries("attempts")
        old_requests = self.entries("production_requests")
        old_bytes = tree_sha(self.instance / "responses")
        status, stdout, error = self.authorize("HL065", MONTH, OLDER_MONTH)
        self.assertEqual((status, error), (0, ""))
        self.assertEqual([e["source_attempt_id"] for e in json.loads(stdout)["reopened"]], [1, 2])
        self.assertEqual([self.task("HL065", period)["status"] for period in (MONTH, OLDER_MONTH)], ["pending", "pending"])
        self.assertEqual([row["approval"] for row in self.entries("production_settled_recollections")], [APPROVAL] * 2)
        self.assertEqual(self.entries("production_requests"), old_requests)
        with closing(Ledger(self.database)) as ledger:
            identity = self.engine_identity("HL065", MONTH)
            with self.assertRaisesRegex(ValueError, "business_identity_already_consumed"):
                ledger.begin("collect", "HL065", MONTH, identity=identity)
            with self.assertRaisesRegex(ValueError, "settled_recollection_not_authorized"):
                ledger.begin("collect", "HL065", MONTH, identity=identity, settled_recollection=2)
        await self.tick("HL065", rows=[{"fixture": 1}])
        await self.tick("HL065", rows=[{"fixture": 2}])
        self.assertEqual(self.wire, [("HL065", period, 1) for period in (MONTH, OLDER_MONTH) * 2])
        self.assertEqual(self.entries("attempts")[:2], old_attempts)
        self.assertEqual(self.entries("production_requests")[:2], old_requests)
        self.assertEqual(self.entries("production_budget")[0]["used"], 4)
        new_bytes = tree_sha(self.instance / "responses")
        self.assertTrue(all(new_bytes[path] == sha for path, sha in old_bytes.items() if path.name != "manifest.jsonl"))
        for row in self.entries("production_settled_recollections"):
            task = self.task("HL065", row["period"])
            self.assertEqual((task["status"], task["artifact_sha256"]), ("saved", row["replacement_sha256"]))
            self.assertIsNotNone(row["superseded_at"])
        self.refusal(lambda: self.authorize("HL065", MONTH), f"reopen_settled_already_authorized:{MONTH}")

    def engine_identity(self, dataset, period):
        from pmos.engine import task_identity
        return task_identity(PID, ACCOUNT, self.province.datasets()[dataset], period)

    async def test_rejects_whole_mixed_batch_and_requires_the_old_zero_row_answer(self):
        self.fixture("HL065", [MONTH, OLDER_MONTH], kind="month")
        await self.tick("HL065", rows=[])
        await self.tick("HL065", rows=[{"fixture": 2}])
        self.refusal(lambda: self.authorize("HL065", MONTH, OLDER_MONTH), f"reopen_settled_source_not_verified_empty:{OLDER_MONTH}")
        self.assertEqual(self.task("HL065", MONTH)["status"], "empty")
        with closing(Ledger(self.database)) as ledger:
            ledger.db.execute("UPDATE attempts SET business_status='429' WHERE period=?", (MONTH,))
        self.refusal(lambda: self.authorize("HL065", MONTH), f"reopen_settled_source_attempt_mismatch:{MONTH}")
        with closing(Ledger(self.database)) as ledger:
            ledger.db.execute("UPDATE attempts SET business_status='0' WHERE period=?", (MONTH,))
        with patch("pmos.sampling_decoders.load_decoder", return_value=SimpleNamespace(
                decode=lambda *_: ParsedArtifact([{"fixture": 3}], False))):
            self.refusal(lambda: self.authorize("HL065", MONTH), f"reopen_settled_source_not_verified_empty:{MONTH}")

    async def test_period_incomplete_waits_for_current_lag_and_supersedes_saved_original(self):
        self.fixture("HL022", [DAY])
        await self.tick("HL022", rows=[{"fixture": 1}])
        old = self.task("HL022", DAY)["artifact_sha256"]
        original = self.instance / "original" / "HL022" / DAY / (old + ".json")
        old_bytes = original.read_bytes()
        spec = self.province.datasets()["HL022"]
        spec.period["lag_days"] = 1
        spec.save()
        self.set_time("2026-11-26T23:59:59")
        authorize = lambda: self.authorize("HL022", DAY, reason="period_incomplete")
        self.refusal(authorize, f"reopen_settled_period_not_complete:{DAY}")
        self.set_time("2026-11-27T00:00:00")
        self.assertEqual(authorize()[0], 0)
        self.assertEqual(self.task("HL022", DAY)["status"], "pending")
        await self.tick("HL022", rows=[{"fixture": 1}, {"fixture": 2}])
        updated = self.task("HL022", DAY)["artifact_sha256"]
        self.assertNotEqual(old, updated)
        self.assertEqual(original.read_bytes(), old_bytes)
        row = self.entries("production_settled_recollections")[0]
        self.assertEqual((row["original_sha256"], row["replacement_sha256"], row["reason"]), (old, updated, "period_incomplete"))
        self.refusal(authorize, f"reopen_settled_already_authorized:{DAY}")

    async def test_source_start_is_actual_query_and_month_completion_is_local_midnight(self):
        self.fixture("HL022", [DAY])
        self.set_time("2026-11-25T23:59:58")
        await self.tick("HL022", rows=[{"fixture": 1}], start_delay=2)
        self.assertLess(self.entries("attempts")[0]["started_at"], self.entries("production_requests")[0]["started_at"])
        self.refusal(lambda: self.authorize("HL022", DAY, reason="period_incomplete"), f"reopen_settled_source_already_complete:{DAY}")
        month_spec = SimpleNamespace(period={"kind": "month", "lag_days": 1})
        self.assertEqual(reopen._complete_at(month_spec, "2026-02"),
                         datetime(2026, 3, 1, tzinfo=periods.CHINA).timestamp())

    async def test_requires_approval_both_locks_and_no_open_attempt_or_request(self):
        self.fixture("HL065", [MONTH], kind="month")
        await self.tick("HL065", rows=[])
        action = lambda: self.authorize("HL065", MONTH)
        self.refusal(lambda: self.authorize("HL065", MONTH, approval=" \t "), "approval_required")
        with province_owner(PID):
            self.refusal(action, "province_browser_already_owned")
        engine = self.engine()
        try:
            engine.acquire()
            self.refusal(action, "production_instance_worker_owned")
        finally:
            engine.release()
        with closing(Ledger(self.database)) as ledger:
            attempt = ledger.begin("keepalive", "HL065", MONTH)
            self.refusal(action, "production_unsettled_requires_review")
            ledger.settle_unknown(attempt)
            ledger.db.execute("UPDATE production_requests SET outcome='pending'")
        self.refusal(action, "production_unsettled_requires_review")

    async def test_restart_finishes_the_new_empty_answer_without_a_second_dispatch(self):
        self.fixture("HL022", [DAY])
        await self.tick("HL022", rows=[{"fixture": 1}])
        self.set_time("2026-11-26T01:50:00")
        self.assertEqual(self.authorize("HL022", DAY, reason="period_incomplete")[0], 0)
        await self.tick("HL022", rows=[], fail_settlement=True)
        self.assertEqual(self.task("HL022", DAY)["status"], "pending")
        self.assertIsNone(self.entries("production_settled_recollections")[0]["superseded_at"])
        self.state.clear_block("internal_error")  # Synthetic operator review of the interrupted write.
        await self.tick("HL022", rows=[{"fixture": 2}])
        self.assertEqual(len(self.wire), 2)
        task = self.task("HL022", DAY)
        self.assertEqual((task["status"], task["artifact_sha256"]), ("empty", None))
        self.assertEqual(self.entries("production_settled_recollections")[0]["replacement_status"], "empty")

    async def test_recollection_still_stops_on_http_412_and_cannot_send_again_after_ack(self):
        self.fixture("HL065", [MONTH], kind="month")
        await self.tick("HL065", rows=[])
        self.assertEqual(self.authorize("HL065", MONTH)[0], 0)
        await self.tick("HL065", rows=[], http=412)
        self.assertEqual(self.state.blocked()["reason"], "observation_http_412")
        self.state.clear_block("observation_http_412")
        await self.tick("HL065", rows=[{"fixture": 1}])
        self.assertEqual(self.state.blocked()["reason"], "consumed_identity_requires_review")
        self.assertEqual(len(self.wire), 2)
        self.assertEqual(self.entries("production_budget")[0]["used"], 2)
        self.refusal(lambda: self.authorize("HL065", MONTH), f"reopen_settled_already_authorized:{MONTH}")

    async def test_pagination_uses_the_reopened_pages_and_leaves_old_versions(self):
        dataset = "HLT001"
        self.fixture(dataset, [DAY], paginated=True)
        await self.tick(dataset, rows=[{"fixture": 1}], total=2)
        await self.tick(dataset, rows=[{"fixture": 2}], total=2)
        self.set_time("2026-11-26T01:50:00")
        self.assertEqual(self.authorize(dataset, DAY, reason="period_incomplete")[0], 0)
        for number in range(3):
            await self.tick(dataset, rows=[{"fixture": 10 + number}], total=3)
        self.assertEqual([entry[2] for entry in self.wire], [1, 2, 1, 2, 3])
        self.assertEqual(self.task(dataset, DAY)["reason"], "pages=3,records=3")
        self.assertEqual(len(self.entries("production_settled_recollection_attempts")), 3)
        self.assertEqual(len(list((self.instance / "original" / dataset / DAY).glob("p*/*.json"))), 5)

    async def test_accepts_quarantined_request_fixed_recollection_and_records_replacement(self):
        dataset = "HL015"
        self.fixture(dataset, [MONTH], kind="month", reject_nonempty=(FIRST_NONEMPTY, "site_data"))
        await self.tick(dataset, rows=[])
        old_response = tree_sha(self.instance / "responses")
        self.assertEqual(self.authorize(dataset, MONTH)[0], 0)
        await self.tick(dataset, rows=[{"fixture": 1}])
        original_plan, = self.entries("production_settled_recollections")
        dispatch, = self.entries("production_settled_recollection_attempts")
        attempt = dispatch["attempt_id"]
        self.assertIsNone(original_plan["superseded_at"])
        self.assertEqual(self.task(dataset, MONTH)["status"], "pending")
        self.assertEqual(self.state.read("dataset_holds")[dataset]["reason"], FIRST_NONEMPTY)
        preserved = ("attempts", "attempt_identities", "production_requests", "production_budget",
                     "production_settled_recollection_attempts", "owner_handoff")
        before = {table: self.entries(table) for table in preserved}
        self.change_decoder(dataset)
        status, stdout, error = self.accept(attempt)
        self.assertEqual((status, error), (0, ""))
        receipt = json.loads(stdout)
        plan, = self.entries("production_settled_recollections")
        self.assertIsNotNone(plan["superseded_at"])
        self.assertEqual((receipt["outcome"], self.task(dataset, MONTH)["status"], plan["replacement_status"]),
                         ("saved", "saved", "saved"))
        self.assertEqual(plan["replacement_sha256"], receipt["source_sha256"])
        self.assertEqual(plan["replacement_sha256"], self.task(dataset, MONTH)["artifact_sha256"])
        self.assertEqual({k: plan[k] for k in original_plan if not k.startswith(("replacement_", "superseded_"))},
                         {k: v for k, v in original_plan.items() if not k.startswith(("replacement_", "superseded_"))})
        self.assertEqual({table: self.entries(table) for table in preserved}, before)
        self.assertEqual(tree_sha(self.instance / "responses"), old_response)
        self.assertEqual(len(self.wire), 2)
        self.refusal(lambda: self.accept(attempt), "quarantined_attempt_already_accepted")
        self.refusal(lambda: self.authorize(dataset, MONTH), f"reopen_settled_already_authorized:{MONTH}")

    async def test_replacement_failure_rolls_back_quarantine_settlement_and_keeps_old_saved_original(self):
        dataset = "HL017"
        self.fixture(dataset, [DAY], paginated=True)
        await self.tick(dataset, rows=[{"fixture": 1}], total=1)
        archive = Archive(self.instance / "original", PID)
        old, = archive.records(dataset)
        self.set_time("2026-11-26T01:50:00")
        self.assertEqual(self.authorize(dataset, DAY, reason="period_incomplete")[0], 0)
        self.change_decoder(dataset, (FIRST_NONEMPTY, "site_data"))
        await self.tick(dataset, rows=[{"fixture": 2}], total=1)
        self.change_decoder(dataset)
        attempt = self.entries("attempts")[-1]["id"]
        original_plan, = self.entries("production_settled_recollections")
        with patch.object(reopen, "record_replacement", side_effect=OSError("fixture write failure")):
            self.assertEqual(self.accept(attempt), (2, "", "error: production_local_io_failed\n"))
        task = self.task(dataset, DAY)
        self.assertEqual((task["status"], task["artifact_sha256"]), ("pending", old["sha256"]))
        self.assertEqual(self.entries("production_settled_recollections"), [original_plan])
        self.assertEqual(self.accept(attempt)[0], 0)
        self.assertEqual(self.task(dataset, DAY)["status"], "saved")
        records = archive.records(dataset)
        self.assertEqual(len(records), 2)
        self.assertTrue(archive.verify(old))
        plan, = self.entries("production_settled_recollections")
        self.assertEqual((plan["original_sha256"], plan["replacement_sha256"]), (old["sha256"], records[-1]["sha256"]))

    async def test_local_decoder_failure_keeps_other_datasets_collecting_and_accepts_new_reason(self):
        failed, healthy = "HL034", "HL035"
        reason = "fixture_new_decoder_error"
        self.write_spec(failed, reject_nonempty=(reason, "local"))
        self.write_spec(healthy)
        self.handoff({failed: [DAY, PREVIOUS], healthy: [DAY]})
        await self.tick(failed, rows=[{"fixture": 1}])
        self.assertIsNone(self.state.blocked())
        hold = self.state.read("dataset_holds")[failed]
        self.assertEqual((hold["status"], hold["reason"]), ("quarantined", reason))
        attempt, = self.entries("attempts")
        self.assertEqual((attempt["outcome"], attempt["http_status"], attempt["business_status"], attempt["reason"]),
                         ("failed", 200, "0", reason))
        await self.tick(healthy, rows=[{"fixture": 2}])
        self.assertEqual(self.wire, [(failed, DAY, 1), (healthy, DAY, 1)])
        self.assertEqual(self.task(healthy, DAY)["status"], "saved")
        self.assertIsNone(self.state.blocked())
        self.refusal(lambda: self.accept(attempt["id"]), reason)
        self.change_decoder(failed)
        archive = Archive(self.instance / "quarantine", PID)
        record, = archive.records(failed)
        self.assertEqual(record["failure_stage"], "decoder")
        self.assertTrue(archive.verify(record))
        manifest = archive.manifest.read_text()
        archive.manifest.write_text(manifest.replace(reason, "other_reason"))
        self.refusal(lambda: self.accept(attempt["id"]), "quarantined_manifest_entry_mismatch")
        archive.manifest.write_text(manifest)
        self.assertEqual(self.accept(attempt["id"])[0], 0)
        self.assertEqual(self.task(failed, DAY)["status"], "saved")

    async def test_decoder_quarantine_limit_is_rolling_and_survives_reopening_engine(self):
        datasets = [f"HL{number:03d}" for number in range(110, 118)]
        reason = "fixture_new_decoder_error"
        for index, dataset in enumerate(datasets):
            self.write_spec(dataset, reject_nonempty=(reason, "local" if index % 2 else "site_data"))
        self.handoff({name: [DAY] for name in datasets})
        await self.tick(datasets[0], rows=[{"fixture": 0}])
        self.clock += 3600
        for index, dataset in enumerate(datasets[1:6], 1):
            await self.tick(dataset, rows=[{"fixture": index}])
            self.assertIsNone(self.state.blocked())
        await self.tick(datasets[6], rows=[{"fixture": 6}])
        block = self.state.blocked()
        self.assertEqual((block["reason"], block["quarantines_last_hour"], block["keepalive_allowed"]),
                         ("production_decoder_quarantine_limit", 6, False))
        self.assertEqual(self.state.read("dataset_holds")[datasets[6]]["reason"], reason)
        with self.assertRaisesRegex(ValueError, "observation_block_requires_human_review"):
            await self.tick(datasets[7], rows=[{"fixture": 7}])
        self.assertEqual(self.wire, [(name, DAY, 1) for name in datasets[:7]])

    async def test_response_validation_local_error_still_blocks_and_cannot_be_accepted(self):
        dataset = "HL034"
        reason = "fixture_response_validation_error"
        self.fixture(dataset, [DAY])
        with patch("pmos.engine.evaluate", side_effect=Fault(reason, "local")):
            await self.tick(dataset, rows=[{"fixture": 1}])
        self.assertEqual(self.state.blocked()["reason"], reason)
        self.assertFalse(self.state.read("dataset_holds"))
        self.state.write("dataset_holds", {dataset: {"status": "quarantined", "reason": reason}})
        self.refusal(lambda: self.accept(1), "quarantined_attempt_reason_not_allowed")

    async def isolate_legacy(self, dataset, attempt_id, reason, category, *, legacy_hold=True, healthy=None):
        self.write_spec(dataset, reject_nonempty=(reason, category))
        tasks = {dataset: [DAY, PREVIOUS]}
        if healthy is not None:
            self.write_spec(healthy)
            tasks[healthy] = [DAY]
        self.handoff(tasks)
        with closing(Ledger(self.database)) as ledger:
            ledger.db.execute("INSERT INTO sqlite_sequence(name,seq) VALUES('attempts',?)", (attempt_id - 1,))
        # Produce the pre-GATE-17 ledger and manifest, with no decoder provenance marker.
        with patch.object(production.ProductionEngine, "_quarantine_decode_failure", return_value=None):
            await self.tick(dataset, rows=[{"fixture": 1}])
        attempt = self.entries("attempts")[-1]
        self.assertEqual((attempt["id"], attempt["reason"], attempt["http_status"]), (attempt_id, reason, 200))
        if category == "local":
            self.assertEqual(self.state.blocked()["reason"], reason)
            if legacy_hold:
                self.state.clear_block(reason)
                self.state.write("dataset_holds", {dataset: OLD_HOLD, "other": {"status": "paused", "reason": "other"}})
        else:
            self.assertEqual(self.state.read("dataset_holds")[dataset]["reason"], reason)

    async def test_legacy_hl034_consumed_identity_hold_can_be_accepted(self):
        await self.isolate_legacy("HL034", 5667, SMALL_TABLE_BINDINGS, "local")
        self.change_decoder("HL034")
        status, stdout, error = self.accept(5667)
        self.assertEqual((status, error), (0, ""))
        self.assertTrue(json.loads(stdout)["hold_released"])
        self.assertEqual(self.task("HL034", DAY)["status"], "saved")
        self.assertEqual(list(self.state.read("dataset_holds")), ["other"])
        self.refusal(lambda: self.accept(5667), "quarantined_attempt_already_accepted")

    async def test_legacy_hl033_quarantine_can_be_accepted(self):
        await self.isolate_legacy("HL033", 5666, SMALL_TABLE_INTERVAL, "site_data")
        self.refusal(lambda: self.accept(5666), SMALL_TABLE_INTERVAL)
        self.change_decoder("HL033")
        status, stdout, error = self.accept(5666)
        self.assertEqual((status, error), (0, ""))
        self.assertTrue(json.loads(stdout)["hold_released"])
        self.assertEqual(self.task("HL033", DAY)["status"], "saved")
        self.assertEqual(self.state.read("dataset_holds"), {})

    async def test_known_quarantined_identity_pauses_with_attempt_and_keeps_other_datasets_collecting(self):
        dataset, healthy = "HL034", "HL035"
        await self.isolate_legacy(dataset, 5667, SMALL_TABLE_BINDINGS, "local", legacy_hold=False, healthy=healthy)
        self.state.clear_block(SMALL_TABLE_BINDINGS)
        old_attempts = self.entries("attempts")
        await self.tick(dataset, rows=[{"fixture": 2}])
        self.assertIsNone(self.state.blocked())
        hold = self.state.read("dataset_holds")[dataset]
        self.assertEqual((hold["status"], hold["reason"], hold["attempt"], hold["period"]),
                         ("paused", CONSUMED_IDENTITY, 5667, DAY))
        self.assertEqual(hold["identity_key"], self.engine_identity(dataset, DAY).key)
        self.assertEqual(self.task(dataset, DAY)["status"], "pending")
        self.assertEqual(self.entries("attempts"), old_attempts)
        await self.tick(healthy, rows=[{"fixture": 2}])
        self.assertEqual(self.wire, [(dataset, DAY, 1), (healthy, DAY, 1)])
        self.assertEqual(self.task(healthy, DAY)["status"], "saved")
        self.assertEqual(self.entries("production_budget")[0]["used"], 2)

    async def test_consume_guard_also_recognizes_responses_spool(self):
        dataset = "HL035"
        self.fixture(dataset, [DAY])
        await self.tick(dataset, rows=[{"fixture": 1}])
        with closing(Ledger(self.database)) as ledger:
            ledger.reopen(dataset, DAY)
        await self.tick(dataset, rows=[{"fixture": 2}])
        self.assertEqual(self.wire, [(dataset, DAY, 1)])
        self.assertIsNone(self.state.blocked())
        self.assertEqual(self.state.read("dataset_holds")[dataset]["attempt"], 1)
        self.assertEqual(self.task(dataset, DAY)["status"], "pending")

    async def test_consumed_without_complete_matching_evidence_still_blocks_province(self):
        dataset = "HL034"
        await self.isolate_legacy(dataset, 5667, SMALL_TABLE_BINDINGS, "local", legacy_hold=False)
        self.state.clear_block(SMALL_TABLE_BINDINGS)
        archive = Archive(self.instance / "quarantine", PID)
        entry, = archive.records(dataset)
        original = archive.root / entry["path"]
        raw = original.read_bytes()
        identity_json = self.entries("attempt_identities")[0]["identity_json"]
        changes = (
            ("UPDATE attempts SET outcome=?", "unknown", "failed", CONSUMED_IDENTITY),
            ("UPDATE attempts SET outcome=?", "pending", "failed", "unsettled_attempt"),
            ("UPDATE production_requests SET outcome=?", "pending", "finished", CONSUMED_IDENTITY),
            ("UPDATE attempt_identities SET identity_json=?", "{}", identity_json, CONSUMED_IDENTITY),
            ("UPDATE production_requests SET path=?", "/companion", "/data/HL034", CONSUMED_IDENTITY),
            ("UPDATE production_requests SET http_status=?", 412, 200, CONSUMED_IDENTITY),
            ("UPDATE production_requests SET http_status=?", 429, 200, CONSUMED_IDENTITY),
        )
        for sql, changed, old, block in changes:
            with self.subTest(change=(sql, changed)):
                with closing(Ledger(self.database)) as ledger:
                    ledger.db.execute(sql, (changed,))
                await self.tick(dataset, rows=[{"fixture": 2}])
                self.assertEqual(self.state.blocked()["reason"], block)
                self.assertFalse(self.state.read("dataset_holds"))
                self.state.clear_block(block)
                with closing(Ledger(self.database)) as ledger:
                    ledger.db.execute(sql, (old,))
        original.write_bytes(b"x" * len(raw))
        await self.tick(dataset, rows=[{"fixture": 2}])
        self.assertEqual(self.state.blocked()["reason"], CONSUMED_IDENTITY)
        self.assertFalse(self.state.read("dataset_holds"))
        self.assertEqual(self.wire, [(dataset, DAY, 1)])

    async def test_hl034_accepts_without_hold_and_clears_legacy_consumed_block(self):
        dataset = "HL034"
        await self.isolate_legacy(dataset, 5667, SMALL_TABLE_BINDINGS, "local", legacy_hold=False)
        self.state.clear_block(SMALL_TABLE_BINDINGS)
        with patch.object(production.ProductionEngine, "_consumed_request_fault",
                          return_value=Fault(CONSUMED_IDENTITY, "unknown")):
            await self.tick(dataset, rows=[{"fixture": 2}])
        block = self.state.blocked()
        self.assertEqual(block["reason"], CONSUMED_IDENTITY)
        self.assertFalse(self.state.read("dataset_holds"))
        self.refusal(lambda: self.accept(5667), SMALL_TABLE_BINDINGS)
        self.change_decoder(dataset)
        manifest = self.instance / "quarantine" / "manifest.jsonl"
        original_manifest = manifest.read_text()
        manifest.write_text(original_manifest.replace(SMALL_TABLE_BINDINGS, "different_reason"))
        self.refusal(lambda: self.accept(5667), "quarantined_manifest_entry_mismatch")
        manifest.write_text(original_manifest)
        with closing(Ledger(self.database)) as ledger:
            ledger.settle_task(dataset, DAY, "failed", reason="isolated:" + SMALL_TABLE_BINDINGS)
        self.refusal(lambda: self.accept(5667), "quarantined_task_not_open")
        with closing(Ledger(self.database)) as ledger:
            ledger.reopen(dataset, DAY)
        tries = self.entries("attempts")
        status, stdout, error = self.accept(5667)
        self.assertEqual((status, error), (0, ""))
        self.assertEqual(json.loads(stdout)["block_cleared"], CONSUMED_IDENTITY)
        self.assertEqual(self.task(dataset, DAY)["status"], "saved")
        self.assertIsNone(self.state.blocked())
        self.assertEqual(self.state.read("block_history_last"), block)
        self.assertEqual(self.entries("attempts"), tries)
        self.assertEqual(self.wire, [(dataset, DAY, 1)])
        receipt, = self.entries("production_quarantine_hold_releases")
        self.assertEqual(json.loads(receipt["receipt_json"])["block"], block)

    async def test_acceptance_without_hold_can_clear_the_original_local_block(self):
        dataset = "HL034"
        await self.isolate_legacy(dataset, 5667, SMALL_TABLE_BINDINGS, "local", legacy_hold=False)
        self.change_decoder(dataset)
        status, stdout, error = self.accept(5667)
        self.assertEqual((status, error), (0, ""))
        self.assertEqual(json.loads(stdout)["block_cleared"], SMALL_TABLE_BINDINGS)
        self.assertEqual(self.task(dataset, DAY)["status"], "saved")
        self.assertIsNone(self.state.blocked())

    async def test_acceptance_can_finish_clearing_both_protections_after_interruption(self):
        dataset = "HL034"
        await self.isolate_legacy(dataset, 5667, SMALL_TABLE_BINDINGS, "local", legacy_hold=False)
        self.state.clear_block(SMALL_TABLE_BINDINGS)
        await self.tick(dataset)
        hold = self.state.read("dataset_holds")[dataset]
        self.state.block(CONSUMED_IDENTITY, category="unknown", keepalive_allowed=False, dataset=dataset, attempt=5667)
        self.change_decoder(dataset)
        block = self.state.blocked()
        with patch.object(StateStore, "clear_block", side_effect=OSError("fixture write failure")):
            self.assertEqual(self.accept(5667), (2, "", "error: production_local_io_failed\n"))
        self.assertEqual(self.task(dataset, DAY)["status"], "saved")
        self.assertEqual(self.state.read("dataset_holds"), {})
        self.assertEqual(self.state.blocked(), block)
        receipt, = self.entries("production_quarantine_hold_releases")
        evidence = json.loads(receipt["receipt_json"])
        self.assertEqual((evidence["hold"], evidence["block"]), (hold, block))
        self.assertEqual(json.loads(self.accept(5667)[1])["block_cleared"], CONSUMED_IDENTITY)
        self.assertIsNone(self.state.blocked())
        self.refusal(lambda: self.accept(5667), "quarantined_attempt_already_accepted")

    async def test_acceptance_leaves_protection_for_unrelated_attempt(self):
        dataset = "HL034"
        await self.isolate_legacy(dataset, 5667, SMALL_TABLE_BINDINGS, "local", legacy_hold=False)
        self.state.clear_block(SMALL_TABLE_BINDINGS)
        self.state.block(CONSUMED_IDENTITY, category="unknown", keepalive_allowed=False, dataset=dataset, attempt=5668)
        block = self.state.blocked()
        self.change_decoder(dataset)
        status, stdout, error = self.accept(5667)
        self.assertEqual((status, error), (0, ""))
        self.assertNotIn("block_cleared", json.loads(stdout))
        self.assertEqual(self.state.blocked(), block)

    async def isolate_1053(self):
        await self.isolate_legacy("HL010", 1053, OLD_REASON, "local")
        self.change_decoder("HL010")

    async def test_legacy_1053_is_accepted_and_only_its_hold_is_cleared(self):
        await self.isolate_1053()
        quarantine = tree_sha(self.instance / "quarantine")
        attempts = self.entries("attempts")
        status, stdout, error = self.accept()
        self.assertEqual((status, error), (0, ""))
        self.assertTrue(json.loads(stdout)["hold_released"])
        self.assertEqual(self.task("HL010", DAY)["status"], "saved")
        self.assertEqual(list(self.state.read("dataset_holds")), ["other"])
        self.assertEqual(self.entries("attempts"), attempts)
        self.assertEqual(tree_sha(self.instance / "quarantine"), quarantine)
        await self.tick("HL010", rows=[{"fixture": 2}])
        self.assertEqual(self.wire, [("HL010", DAY, 1), ("HL010", PREVIOUS, 1)])
        self.assertEqual(self.task("HL010", PREVIOUS)["status"], "saved")

    async def test_legacy_1053_refuses_mismatched_manifest_and_wrong_or_ambiguous_hold(self):
        await self.isolate_1053()
        path = self.instance / "quarantine" / "manifest.jsonl"
        text = path.read_text()
        path.write_text(text.replace(OLD_REASON, "unrelated_reason"))
        self.refusal(self.accept, "quarantined_manifest_entry_mismatch")
        path.write_text(text)
        self.state.write("dataset_holds", {"HL010": {**OLD_HOLD, "period": PREVIOUS, "scope": ""}})
        self.refusal(self.accept, "quarantined_hold_mismatch")
        self.state.write("dataset_holds", {"HL010": OLD_HOLD})
        with closing(Ledger(self.database)) as ledger:
            attempt = ledger.begin("collect", "HL010", PREVIOUS, identity=self.engine_identity("HL010", PREVIOUS))
            ledger.finish(attempt, "failed", http_status=200, reason=OLD_REASON)
        self.refusal(self.accept, "quarantined_hold_mismatch")

    async def test_legacy_hold_release_can_resume_after_acceptance_commit(self):
        await self.isolate_1053()
        with closing(Ledger(self.database)) as ledger:
            ledger.settle_task("HL010", DAY, "failed", reason=CONSUMED_REFUSAL)
        with patch.object(production_quarantine, "_release_hold", side_effect=OSError("fixture write failure")):
            self.assertEqual(self.accept(), (2, "", "error: production_local_io_failed\n"))
        self.assertEqual(self.task("HL010", DAY)["status"], "saved")
        self.assertEqual(self.state.read("dataset_holds")["HL010"], OLD_HOLD)
        self.assertTrue(json.loads(self.accept()[1])["hold_released"])
        self.refusal(self.accept, "quarantined_attempt_already_accepted")
