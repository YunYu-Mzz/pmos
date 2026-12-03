"""End-to-end day recollection against synthetic browser traffic and a real ledger."""
import asyncio
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from pmos import production
from pmos.contracts import TaskIdentity, canonical
from pmos.engine import collection_page_scope
from pmos.faults import Fault
from pmos.ledger import Ledger
from pmos.production_accounting import ProductionLog
from pmos.production_jilin_recollect import EVIDENCE, REFUSED, PURPOSE, REOPEN, SECURITY_RESIZE_SOURCE, authorize_attempt
from pmos.production_jilin_reopen import RESUME_SERVICE_FAILED, SERVICE_REVIEWS, restore_service_prefix
from pmos.production_jilin_list_retry import DELAY, REFUSED as RETRY_REFUSED, checkpoint, open_checkpoint
from pmos.production_jilin_review import (INCOMPLETE_ISOLATION, ISOLATE_INCOMPLETE, UNKNOWN_REVIEW_RECEIPTS,
                                          _attempt_facts, _target_facts)
from pmos.production_jilin_timeout_cooldown import COOLDOWN_DECISION, HOURLY_COOLDOWN
from pmos.production_jilin_unknown_evidence import LIST_QUERY, PAGE_VIEW_APPROVAL, UNKNOWN_REQUEST
from pmos.province import Province
from pmos.state import StateStore
from observation_helpers import Clock, Page, Response, Route
from sampling_helpers import fake_guard
from test_jilin_production_review import PERIOD, JilinReviewFixture
from test_production import ACCOUNT
from test_production_recheck import JsonRequest, period_decoder
import test_jilin_production_review as review_fixture


class RecollectionEndpoint:
    def __init__(self, page, gate, *, changed=(), unsent=0, wrong_request=0, wrong_reply=0, unknown=0, total=4):
        self.page, self.gate = page, gate
        self.changed, self.unsent, self.wrong_request, self.wrong_reply, self.unknown = (
            changed, unsent, wrong_request, wrong_reply, unknown)
        self.wire = []
        self.total = total
        page.page = page
        page.is_closed = lambda: False

    async def invoke(self, request):
        date, number, size = request["args"]
        if number == self.unsent:
            raise Fault("jilin_native_page_target_unavailable", "local", unsent=True)
        raw_row = {"value": number + (10 if number in self.changed else 0)}
        if number == self.wrong_reply:
            raw_row["period"] = "2026-01-18"
        payload = {"status": 200, "data": {"total": self.total, "current": number, "size": size,
                                          "records": [raw_row] if self.total else []}}
        response = Response(error="synthetic finish failure" if number == self.unknown else None)
        response.payload = canonical(payload)
        response.headers = {"content-type": "application/json"}
        outbound = JsonRequest(self.page.url.split("/#", 1)[0] + request["path"], response=response,
                               body={"date": "2026-01-18" if number == self.wrong_request else date, "page": number})
        outbound.frame = self.page
        route = Route(outbound, before=lambda: self.wire.append((date, number)))
        if number == 1:
            # Cold leaf would send an ordinary page-one fetch before the bound
            # request. Recollection must only use the latter (even for the same date).
            plan = {"dataset": "fixture", "entry": "/fixtures"}
            async with self.gate.navigation("leaf", {**request, "_jilin_navigation": plan}):
                await self.gate.handle(route)
        self.gate.expect(self.page, request)
        await self.gate.handle(route)


class JilinDayRecollectTests(JilinReviewFixture, unittest.IsolatedAsyncioTestCase):
    incident = review_fixture.JilinPagePeriodReview.incident
    day_incident = review_fixture.JilinPagePeriodReview.day_incident
    page_identity = review_fixture.JilinPagePeriodReview.page_identity
    prepare_incomplete = review_fixture.JilinPagePeriodReview.prepare_incomplete
    incomplete_wire = review_fixture.JilinPagePeriodReview.incomplete_wire

    def test_security_resize_allows_only_the_next_unconsumed_approved_identity(self):
        period = "2026-11-23"

        def identity(page, size=200):
            return TaskIdentity("jilin", ACCOUNT, "JL282", {"kind": "snapshot", "anchor": period},
                                {"_page_size": size}, page=page)

        entry = {"page_size": 200, "snapshot_resize": True, "resize_identity_keys":
                 [identity(page).key for page in range(1, 5)]}
        plan = {"entry_json": json.dumps(entry), "source_attempt_id": SECURITY_RESIZE_SOURCE}
        ledger = SimpleNamespace(task=lambda *args: {"status": "pending", "reason": PURPOSE, "artifact_sha256": None},
                                 handoff=lambda: {"account_alias": ACCOUNT}, consumed_identity=Mock(return_value=False))
        third = [{"page": page, "records": 200, "reported_total": 749} for page in range(1, 4)]
        with (patch("pmos.production_jilin_recollect.plan_for", return_value=plan),
              patch("pmos.production_jilin_recollect._compared", return_value=third) as compared,
              patch("pmos.production_jilin_recollect.page_attempt", return_value=None)):
            self.assertIsNone(authorize_attempt(ledger, "collect", "JL282", period, "p0004", identity(4), SECURITY_RESIZE_SOURCE))
            for page, size in ((3, 200), (4, 10)):
                with self.subTest(page=page, size=size), self.assertRaisesRegex(ValueError, REFUSED):
                    authorize_attempt(ledger, "collect", "JL282", period, f"p{page:04d}", identity(page, size), SECURITY_RESIZE_SOURCE)
            ledger.consumed_identity.return_value = True
            with self.assertRaisesRegex(ValueError, REFUSED):
                authorize_attempt(ledger, "collect", "JL282", period, "p0004", identity(4), SECURITY_RESIZE_SOURCE)
            ledger.consumed_identity.return_value = False
            compared.return_value = [*third, {"page": 4, "records": 200, "reported_total": 900}]
            with self.assertRaisesRegex(ValueError, REFUSED):
                authorize_attempt(ledger, "collect", "JL282", period, "p0005", identity(5), SECURITY_RESIZE_SOURCE)

    def test_reviewed_member_snapshot_canonicalizes_collector_period_label(self):
        identity = TaskIdentity("jilin", ACCOUNT, "JL594", {"kind": "snapshot", "label": PERIOD},
                                {"_page_size": 20}, page=1)
        ledger = SimpleNamespace(task=lambda *args: None)
        with patch("pmos.production_jilin_recollect.plan_for", return_value=None) as lookup:
            with self.assertRaisesRegex(ValueError, REFUSED):
                authorize_attempt(ledger, "collect", "JL594", PERIOD, "p0001", identity, 35205)
            lookup.assert_called_once_with(ledger, "JL594", PERIOD, "")
            lookup.reset_mock()
            with self.assertRaisesRegex(ValueError, REFUSED):
                authorize_attempt(ledger, "collect", "JL594", PERIOD, "p0001", identity, 35207)
            lookup.assert_not_called()

    def test_publication_native_size_reuses_only_the_reviewed_first_page_once(self):
        identity = TaskIdentity("jilin", ACCOUNT, "JL450", {"kind": "snapshot", "label": PERIOD},
                                {"_page_size": 1000}, page=1)
        digest = "a" * 64
        entry = {"page_size": 1000, "resize_identity_key": identity.key,
                 "saved_pages": [{"identity_key": identity.key, "sha256": digest}]}
        plan = {"entry_json": json.dumps(entry), "source_attempt_id": 28127}
        ledger = SimpleNamespace(task=lambda *args: {"status": "pending", "reason": PURPOSE, "artifact_sha256": None},
                                 handoff=lambda: {"account_alias": ACCOUNT}, consumed_identity=lambda key: True,
                                 legacy_states=lambda key: [], db=Mock())
        ledger.db.execute.return_value.fetchall.return_value = [(28126, "success", 200, canonical(identity.document()).decode())]

        def reserve():
            return authorize_attempt(ledger, "collect", "JL450", PERIOD, "p0001", identity, 28127)

        with (patch("pmos.production_jilin_recollect.plan_for", return_value=plan),
              patch("pmos.production_jilin_recollect._compared", return_value=[]),
              patch("pmos.production_jilin_recollect.page_attempt", return_value=None) as page_attempt,
              patch("pmos.production_jilin_recollect._prove_publication_resize") as proof):
            self.assertEqual(reserve(), digest)
            proof.assert_called_once_with(ledger, entry)
            page_attempt.return_value = {"outcome": "unknown"}
            with self.assertRaisesRegex(ValueError, REFUSED):
                reserve()
            page_attempt.return_value = None
            ledger.db.execute.return_value.fetchall.return_value = [(28125, "success", 200, canonical(identity.document()).decode())]
            with self.assertRaisesRegex(ValueError, REFUSED):
                reserve()

    def prepare(self, *, sampled=False, prefix_pages=2):
        self.day_incident(sampled=sampled, prefix_pages=prefix_pages)
        self.assertEqual(self.invoke(decision="recollect-day")[0], 0)
        self.province = Province.load("jilin")
        self.state.write("dataset_holds", {})
        self.state.set_control(collect=True)
        self.logical_clock = Clock()
        self.logical_clock.now = 9000.0

    def engine(self, **kwargs):
        engine = production.ProductionEngine(self.province, ACCOUNT, SimpleNamespace(decode=period_decoder),
                                             clock=self.logical_clock)
        self.addCleanup(engine.release)
        engine.acquire()
        run = f"recollect-fixture-{self.logical_clock.now}"
        page = Page()
        gate = production.ProductionGate(page, engine, ProductionLog(engine.ledger, run), asyncio.Event(),
                                         dataset_paths={self.spec.request["path"]}, background_paths=(), telemetry_paths=())
        gate.clock, gate.sleep = self.logical_clock, self.logical_clock.sleep
        endpoint = RecollectionEndpoint(page, gate, **kwargs)
        engine.transport = production.ProductionTransport(endpoint, gate)
        return engine, gate, endpoint

    async def collect(self, engine, period=PERIOD):
        self.logical_clock.now += 1
        return await engine.collect(self.province.datasets()[self.spec.id], period)

    def journal(self, ledger):
        rows = ledger.db.execute("SELECT * FROM jilin_day_recollection_attempts ORDER BY attempt_id").fetchall()
        return [(row["page"], row["comparison"], row["records"]) for row in rows]

    async def test_accept_from_page_one_keeps_changed_versions_and_uses_existing_bytes_when_equal(self):
        self.prepare()
        engine_cls = production.ProductionEngine
        driver = SimpleNamespace(stop=AsyncMock())
        page = Page()
        stop = asyncio.Event()
        endpoints = []
        event = StateStore.event

        def stop_after_commit(state, phase, **data):
            event(state, phase, **data)
            if phase == "period_recollect_completed":
                stop.set()

        def endpoint_factory(page, province, gate):
            endpoint = RecollectionEndpoint(page, gate, changed=(2,))
            # Use the real JilinNavigation, which calls the endpoint directly
            # for this fixture's simple component, and the actual request gate.
            endpoints.append(endpoint)
            return endpoint

        def engine_factory(*args, **kwargs):
            return engine_cls(*args, **kwargs, clock=lambda: 9000.0 + asyncio.get_running_loop().time())

        with closing(Ledger(self.database)) as ledger:
            handoff = ledger.handoff()
            used = ledger.attempts_since_handoff()
        with (patch.object(production, "ComponentSampler", side_effect=endpoint_factory),
              patch.object(production, "ProductionEngine", side_effect=engine_factory),
              patch.object(Province, "browser_config", return_value={}),
              patch.object(StateStore, "event", stop_after_commit)):
            report = await asyncio.wait_for(production.accept(self.province, handoff, stopped=stop,
                attach=AsyncMock(return_value=(driver, page)), decoder=SimpleNamespace(decode=period_decoder),
                browser_guard=fake_guard), timeout=12)
        self.assertEqual(endpoints[0].wire, [(PERIOD, page) for page in (1, 2, 3, 4)])
        self.assertIsNone(report["block"], report)
        self.assertEqual(report["attempts"] - used, 4)
        with closing(Ledger(self.database)) as ledger:
            self.assertEqual(self.journal(ledger), [(1, "same", 1), (2, "changed", 1), (3, "new", 1), (4, "new", 1)])
            self.assertEqual(ledger.task(self.spec.id, PERIOD)["reason"], "pages=4,records=4")
            self.assertEqual(ledger.task(self.spec.id, "2026-01-18")["status"], "pending")
            self.assertIsNone(ledger.db.execute("SELECT 1 FROM released_attempts").fetchone())
            request_rows = ledger.db.execute(
                "SELECT charged,outcome FROM production_requests WHERE attempt_id IN "
                "(SELECT attempt_id FROM jilin_day_recollection_attempts) ORDER BY attempt_id,sequence").fetchall()
            self.assertEqual([tuple(row) for row in request_rows], [(0, "not_sent")] + [(1, "finished")] * 4)
            self.assertEqual(ledger.db.execute("SELECT status FROM jilin_day_recollections").fetchone()[0], "completed")
            rows = ledger.db.execute("SELECT attempt_id FROM jilin_day_recollection_attempts ORDER BY page").fetchall()
        self.assertIsNone(self.state.read("page_cursor"))
        for number, expected in ((1, 1), (2, 2), (3, 1), (4, 1)):
            directory = self.instance / "original" / self.spec.id / PERIOD / collection_page_scope("", number)
            self.assertEqual(len(list(directory.glob("*.json"))), expected)
        self.assertEqual(self.original.read_bytes(), canonical({"status": 200, "data": {
            "total": 4, "current": 1, "size": 1, "records": [{"value": 1}]}}))
        manifest = (self.instance / "original/manifest.jsonl").read_text().splitlines()
        changed = [row for line in manifest if (row := json.loads(line)).get("comparison") == "changed"]
        self.assertEqual(changed[0]["previous_sha256"], self.saved_pages[1]["sha256"])
        self.assertFalse((self.instance / "responses" / self.spec.id / PERIOD / f"attempt_{rows[0][0]}").exists())

    async def test_recovers_staged_same_and_final_originals_without_resending(self):
        self.prepare()
        engine, gate, endpoint = self.engine(changed=(2,))
        async with gate:
            # Interrupted just after the first complete response reused an existing raw original.
            with patch.object(engine, "_store_page", side_effect=RuntimeError("interrupted before comparison")):
                with self.assertRaisesRegex(RuntimeError, "interrupted before comparison"):
                    await self.collect(engine)
        self.assertEqual(endpoint.wire, [(PERIOD, 1)])
        engine.release()
        engine, gate, endpoint = self.engine(changed=(2,))
        async with gate:
            await self.collect(engine)
            self.assertEqual(endpoint.wire, [])
            await self.collect(engine)
            await self.collect(engine)
            with patch.object(engine, "_settle_page_task", side_effect=RuntimeError("interrupted after comparison")):
                with self.assertRaisesRegex(RuntimeError, "interrupted after comparison"):
                    await self.collect(engine)
        self.assertEqual(endpoint.wire, [(PERIOD, n) for n in (2, 3, 4)])
        engine.release()
        engine, gate, endpoint = self.engine()
        async with gate:
            await self.collect(engine)
        self.assertEqual(endpoint.wire, [])
        self.assertEqual(self.journal(engine.ledger), [(1, "same", 1), (2, "changed", 1), (3, "new", 1), (4, "new", 1)])
        self.assertEqual(engine.ledger.task(self.spec.id, PERIOD)["status"], "saved")

    async def test_proven_unsent_old_prefix_continuation_only_isolates_this_day(self):
        self.prepare()
        engine, gate, endpoint = self.engine(unsent=2)
        async with gate:
            await self.collect(engine)
            self.assertIsNone(await self.collect(engine))
            self.assertFalse(gate.closed)
        self.assertEqual(endpoint.wire, [(PERIOD, 1)])
        self.assertEqual(self.journal(engine.ledger), [(1, "same", 1), (2, None, None)])
        self.assertEqual(engine.ledger.task(self.spec.id, PERIOD)["reason"], production.JILIN_PERIOD_ISOLATED)
        self.assertEqual(engine.ledger.task(self.spec.id, "2026-01-18")["status"], "pending")
        self.assertFalse(engine.dataset_holds())
        self.assertIsNone(self.state.read("page_cursor"))
        self.assertEqual(engine.ledger.db.execute("SELECT status FROM jilin_day_recollections").fetchone()[0], "isolated")

    async def test_old_prefix_accepts_only_a_proven_successful_in_place_retry(self):
        self.spec.request["path"] = LIST_QUERY
        begin = Ledger.begin

        def begin_saved_page(ledger, kind, dataset, period, scope, *, identity):
            original = begin(ledger, kind, dataset, period, scope, identity=identity)
            if scope != "p0002":
                return original
            self.original_retry_attempt = original
            log = ProductionLog(ledger, "synthetic-old-page-retry")
            log.attempt = original
            request = {"event": "business_request", "method": "POST", "path": LIST_QUERY}
            log.append({**request, "sequence": 1})
            self.time += 2
            log.append({"event": "business_response", "sequence": 1, "outcome": "unknown", "reason": UNKNOWN_REQUEST})
            checkpoint(ledger, original, log.run, 1, "failed")
            ledger.finish(original, "unknown", reason=UNKNOWN_REQUEST)
            self.time += 6
            self.rescued_retry_attempt = log.attempt = begin(ledger, kind, dataset, period, scope, identity=identity,
                                                            jilin_retry_after=original)
            log.append({**request, "sequence": 2})
            self.time += 1
            log.append({"event": "business_response", "sequence": 2, "outcome": "finished", "http_status": 200})
            return self.rescued_retry_attempt

        with (patch.object(Ledger, "begin", new=begin_saved_page),
              patch("pmos.production_jilin_list_retry.DELAY", 5)):
            self.prepare()
        engine, gate, endpoint = self.engine()
        ledger = engine.ledger
        identity = self.page_identity(2)
        async with gate:
            await self.collect(engine)
            for statement, attempt in (
                ("UPDATE jilin_in_place_list_retries SET retry_attempt=NULL WHERE original_attempt=?", self.original_retry_attempt),
                ("UPDATE production_requests SET charged=0 WHERE attempt_id=?", self.rescued_retry_attempt),
            ):
                ledger.db.execute("SAVEPOINT bad_retry")
                try:
                    ledger.db.execute(statement, (attempt,))
                    with self.assertRaisesRegex(ValueError, REFUSED):
                        authorize_attempt(ledger, "collect", self.spec.id, PERIOD, "p0002", identity, self.attempt)
                finally:
                    ledger.db.execute("ROLLBACK TO bad_retry")
                    ledger.db.execute("RELEASE bad_retry")
            for _ in range(3):
                await self.collect(engine)
        self.assertEqual(endpoint.wire, [(PERIOD, page) for page in range(1, 5)])
        self.assertEqual(self.journal(ledger), [(1, "same", 1), (2, "same", 1), (3, "new", 1), (4, "new", 1)])
        self.assertEqual([tuple(row) for row in ledger.db.execute(
            "SELECT outcome,charged FROM production_requests WHERE attempt_id IN (?,?) ORDER BY attempt_id",
            (self.original_retry_attempt, self.rescued_retry_attempt))], [("unknown", 1), ("finished", 1)])
        self.assertIsNone(ledger.db.execute("SELECT 1 FROM released_attempts").fetchone())

    async def test_wrong_outbound_date_stays_unsent_and_other_date_has_no_authorization(self):
        self.prepare()
        engine, gate, endpoint = self.engine(wrong_request=1)
        spec = self.province.datasets()[self.spec.id]
        async with gate:
            with self.assertRaisesRegex(ValueError, REFUSED):
                engine.ledger.begin("collect", spec.id, "2026-01-18", "p0001", day_recollect=self.attempt,
                                    identity=engine.task_identity(spec, "2026-01-18", "", page=1))
            with self.assertRaisesRegex(ValueError, REFUSED):
                engine.ledger.begin("collect", spec.id, PERIOD, "p0002", day_recollect=self.attempt,
                                    identity=engine.task_identity(spec, PERIOD, "", page=2))
            with self.assertRaises(Fault) as failure:
                await self.collect(engine)
        self.assertTrue(failure.exception.unsent)
        self.assertEqual(endpoint.wire, [])
        self.assertEqual(engine.ledger.task(self.spec.id, PERIOD)["reason"], PURPOSE)
        self.assertTrue(engine.ledger.consumed_identity(self.page_identity(1).key))
        self.assertEqual(self.journal(engine.ledger), [(1, None, None)])

    async def test_wrong_reply_date_remains_quarantined_and_cannot_send_again(self):
        self.prepare()
        engine, gate, endpoint = self.engine(wrong_reply=1)
        async with gate:
            with self.assertRaisesRegex(Fault, "fixture_response_wrong_period"):
                await self.collect(engine)
            with self.assertRaisesRegex(Fault, EVIDENCE):
                await self.collect(engine)
        self.assertEqual(endpoint.wire, [(PERIOD, 1)])
        self.assertEqual(len(engine.quarantine.records(self.spec.id)), 1)
        self.assertEqual(self.journal(engine.ledger), [(1, None, None)])
        self.assertEqual(engine.ledger.task(self.spec.id, PERIOD)["reason"], PURPOSE)

    async def test_new_last_page_earlier_than_old_prefix_keeps_the_omitted_original(self):
        self.prepare()
        engine, gate, endpoint = self.engine(total=1)
        async with gate:
            await self.collect(engine)
        self.assertEqual(endpoint.wire, [(PERIOD, 1)])
        self.assertEqual(self.journal(engine.ledger), [(1, "changed", 1)])
        self.assertEqual(engine.ledger.task(self.spec.id, PERIOD)["reason"], "pages=1,records=1")
        last = json.loads((self.state.root / "events.jsonl").read_text().splitlines()[-1])
        self.assertEqual((last["phase"], last["omitted_original_pages"]), ("period_recollect_completed", [2]))
        old = self.instance / "original" / self.spec.id / PERIOD / "p0002" / (self.saved_pages[1]["sha256"] + ".json")
        self.assertTrue(old.is_file())

    async def test_now_empty_day_keeps_the_prior_page_and_the_new_empty_reply(self):
        self.prepare(sampled=True, prefix_pages=1)
        engine, gate, endpoint = self.engine(total=0)
        async with gate:
            await self.collect(engine)
        self.assertEqual(endpoint.wire, [(PERIOD, 1)])
        self.assertEqual(self.journal(engine.ledger), [(1, "changed", 0)])
        self.assertEqual(engine.ledger.task(self.spec.id, PERIOD)["status"], "empty")
        self.assertEqual(len(list(self.original.parent.glob("*.json"))), 2)

    async def test_charged_unknown_continuation_is_not_day_isolated_or_resent(self):
        self.prepare()
        engine, gate, endpoint = self.engine(unknown=2)
        async with gate:
            await self.collect(engine)
            with self.assertRaisesRegex(Fault, "observation_unknown_request"):
                await self.collect(engine)
            with self.assertRaisesRegex(Fault, EVIDENCE):
                await self.collect(engine)
        self.assertEqual(endpoint.wire, [(PERIOD, 1), (PERIOD, 2)])
        self.assertEqual(engine.ledger.last_attempt("collect")["outcome"], "unknown")
        self.assertEqual(engine.ledger.task(self.spec.id, PERIOD)["reason"], PURPOSE)
        self.assertEqual(engine.ledger.db.execute("SELECT status FROM jilin_day_recollections").fetchone()[0], "pending")
        self.assertEqual(self.state.blocked()["reason"], "observation_unknown_request")

    async def test_reviewed_incomplete_page_gets_one_new_attempt_and_keeps_the_original_charge(self):
        await self.check_reviewed_incomplete_page(200)

    async def test_reviewed_headers_timeout_gets_one_new_attempt_and_keeps_the_original_charge(self):
        await self.check_reviewed_incomplete_page(None)

    async def test_service_resume_restores_verified_prefix_without_resending(self):
        self.prepare_incomplete(prefix_pages=2, http_status=None)
        self.assertEqual(self.invoke(decision="isolate-incomplete-day")[0], 0)
        self.state.clear_block(UNKNOWN_REQUEST)
        self.assertEqual(self.invoke(decision="recollect-day")[0], 0)
        self.province = Province.load("jilin")
        self.logical_clock = Clock()
        self.logical_clock.now = 9000.0
        engine, gate, endpoint = self.engine()
        async with gate:
            await self.collect(engine)
            cursor = self.state.read("page_cursor")
            self.state.remove("page_cursor")
            db = engine.ledger.db
            plan = db.execute("SELECT * FROM jilin_day_recollections").fetchone()
            receipt = {"decision": RESUME_SERVICE_FAILED, "verified_prefix_pages": 1, "next_page": 2,
                       "page_size": cursor["page_size"], "reported_total": cursor["reported_total"],
                       "records_saved": cursor["records"], "prefix_sha256": hashlib.sha256(canonical(cursor["pages"])).hexdigest(),
                       "plan_sha256": hashlib.sha256(plan["entry_json"].encode()).hexdigest()}
            with db:
                db.execute(f"CREATE TABLE {SERVICE_REVIEWS}(attempt_id, source_attempt_id, entry_json, approval)")
                db.execute(f"INSERT INTO {SERVICE_REVIEWS} VALUES(?,?,?,?)",
                           (0, plan["source_attempt_id"], canonical(receipt).decode(), PAGE_VIEW_APPROVAL))
            await self.collect(engine)
            self.assertEqual(endpoint.wire, [(PERIOD, 1), (PERIOD, 2)])
            with db:
                db.execute("UPDATE jilin_day_recollection_attempts SET received_sha256=? WHERE page=1", ("0" * 64,))
            with self.assertRaisesRegex(ValueError, "review_recollection_reopen_mismatch"):
                restore_service_prefix(engine.ledger, plan, {"page_size": cursor["page_size"]})

    async def test_reopen_reviewed_incomplete_day_after_native_continuation_refusal(self):
        self.prepare_incomplete(prefix_pages=2, http_status=None)
        self.assertEqual(self.invoke(decision="isolate-incomplete-day")[0], 0)
        self.state.clear_block(UNKNOWN_REQUEST)
        self.assertEqual(self.invoke(decision="recollect-day")[0], 0)
        self.province = Province.load("jilin")
        self.logical_clock = Clock()
        self.logical_clock.now = 9000.0
        engine, gate, endpoint = self.engine(unsent=2, changed=(1,))
        write_event = StateStore.event

        def event(state, phase, **fields):
            if phase == "item_isolated":
                fields["at"] = datetime.fromtimestamp(self.logical_clock.now, timezone.utc).isoformat()
            return write_event(state, phase, **fields)

        with patch.object(StateStore, "event", new=event):
            async with gate:
                await self.collect(engine)
                await self.collect(engine)
        self.assertEqual(endpoint.wire, [(PERIOD, 1)])
        self.assertIsNone(self.state.read("page_cursor"))
        engine.release()
        status, output, error = self.invoke(decision=REOPEN, approval=PAGE_VIEW_APPROVAL)
        self.assertEqual((status, error), (0, ""))
        self.assertEqual(json.loads(output)["reviewed"]["previous_comparisons"], 1)
        engine, gate, endpoint = self.engine()
        async with gate:
            for _ in range(4):
                await self.collect(engine)
        self.assertEqual(endpoint.wire, [(PERIOD, page) for page in range(1, 5)])
        self.assertEqual(self.journal(engine.ledger), [(1, "changed", 1), (2, None, None), (1, "same", 1),
                                                       (2, "same", 1), (3, "new", 1), (4, "new", 1)])
        source = engine.ledger.db.execute("SELECT outcome FROM attempts WHERE id=?", (self.attempt,)).fetchone()
        self.assertEqual(source[0], "unknown")

    def prepare_linked_failure(self, *, browser_terminated=True, check_delay=False):
        self.spec.request["path"] = LIST_QUERY

        def linked_wire(log, http_status):
            self.original_attempt = log.attempt
            self.time += 0.1
            log.append({"event": "business_request", "sequence": 3, "method": "POST", "path": LIST_QUERY,
                        "at": datetime.fromtimestamp(self.time, timezone.utc).isoformat()})
            self.time += 2
            log.append({"event": "business_response", "sequence": 3, "outcome": "unknown", "http_status": None,
                        "business_status": None, "headers_received": False, "source": "request_handler",
                        "stage": "response", "response_complete": False, "finish_confirmed": False,
                        "response_ended": None, "reason": UNKNOWN_REQUEST, "failure": "failed",
                        "browser_terminated_before_headers": browser_terminated,
                        "at": datetime.fromtimestamp(self.time, timezone.utc).isoformat()})
            checkpoint(log.ledger, log.attempt, log.run, 3, "failed")
            log.ledger.finish(log.attempt, "unknown", reason=UNKNOWN_REQUEST)
            if check_delay:
                self.time += DELAY - 0.01
                with self.assertRaisesRegex(ValueError, RETRY_REFUSED):
                    log.ledger.begin("collect", self.spec.id, PERIOD, "p0003", identity=self.page_identity(3),
                                     jilin_retry_after=self.original_attempt)
                self.time += 0.01
            else:
                self.time += DELAY
            self.attempt = log.ledger.begin("collect", self.spec.id, PERIOD, "p0003", identity=self.page_identity(3),
                                            jilin_retry_after=self.original_attempt)
            log.attempt = self.attempt
            review_fixture.JilinPagePeriodReview.incomplete_wire(self, log, http_status)

        with patch.object(self, "incomplete_wire", side_effect=linked_wire):
            self.prepare_incomplete(prefix_pages=2, http_status=None)

    def test_linked_failure_without_browser_termination_evidence_stays_blocked(self):
        self.prepare_linked_failure(browser_terminated=False)
        self.assert_refusal("review_request_evidence_mismatch", decision="isolate-incomplete-day")

    def test_linked_retries_require_twenty_seconds_for_new_attempts(self):
        self.assertEqual(DELAY, 20)
        self.prepare_linked_failure(check_delay=True)
        status, _, error = self.invoke(decision=ISOLATE_INCOMPLETE)
        self.assertEqual((status, error), (0, ""))

    def prepare_linked_with_earlier_failures(self, count, *, reviewed):
        prepare_ledger = self.prepare_ledger

        def prepare_with_history(legacy):
            prepare_ledger(legacy)
            with closing(Ledger(self.database, clock=lambda: self.time)) as ledger, ledger.db:
                for number in range(count):
                    attempt = ledger.begin("collect", self.spec.id, "2026-01-18", f"p{number + 1:04d}")
                    log = ProductionLog(ledger, f"older-unknown-{number}")
                    log.attempt = attempt
                    log.append({"event": "business_request", "sequence": 1, "method": "POST", "path": LIST_QUERY})
                    self.time += 2
                    log.append({"event": "business_response", "sequence": 1, "outcome": "unknown", "reason": UNKNOWN_REQUEST,
                                "failure": "failed", "stage": "response", "source": "request_handler",
                                "headers_received": False, "finish_confirmed": False, "response_complete": False})
                    ledger.finish(attempt, "unknown", reason=UNKNOWN_REQUEST)
                    if reviewed:
                        request = ledger.db.execute("SELECT * FROM production_requests WHERE attempt_id=?", (attempt,)).fetchone()
                        row = ledger.db.execute("SELECT * FROM attempts WHERE id=?", (attempt,)).fetchone()
                        entry = {"attempt": attempt, "decision": ISOLATE_INCOMPLETE, "reason": INCOMPLETE_ISOLATION,
                                 "no_original": True, "reviewed_attempt": _attempt_facts(row),
                                 "incomplete_target": _target_facts(request)}
                        ledger.db.execute(UNKNOWN_REVIEW_RECEIPTS)
                        ledger.db.execute("INSERT INTO jilin_unknown_attempt_reviews VALUES(?,?,?,?,?)",
                                          (attempt, log.run, 1, canonical(entry).decode(), PAGE_VIEW_APPROVAL))
                    self.time += 2

        with patch.object(self, "prepare_ledger", side_effect=prepare_with_history):
            self.prepare_linked_failure()

    def test_linked_failure_allows_reviewed_history_below_brake_limit(self):
        self.prepare_linked_with_earlier_failures(1, reviewed=True)
        status, output, error = self.invoke(decision=ISOLATE_INCOMPLETE)
        self.assertEqual((status, error), (0, ""))
        self.assertEqual(json.loads(output)["reviewed"]["timeout_counts"]["last_hour"], 2)

    def test_linked_failure_refuses_unreviewed_history(self):
        self.prepare_linked_with_earlier_failures(1, reviewed=False)
        self.assert_refusal("review_incomplete_other_unknown", decision=ISOLATE_INCOMPLETE)

    def test_linked_failure_stops_at_brake_limit(self):
        self.prepare_linked_with_earlier_failures(2, reviewed=True)
        self.assert_refusal("review_list_timeout_threshold", decision=ISOLATE_INCOMPLETE)

    def test_cooled_linked_failure_uses_the_formal_isolation_receipt(self):
        self.prepare_linked_with_earlier_failures(2, reviewed=True)
        with closing(Ledger(self.database, read_only=True)) as ledger:
            ended, = ledger.db.execute("SELECT ended_at FROM production_requests WHERE attempt_id=?", (self.attempt,)).fetchone()
        ready = ended + HOURLY_COOLDOWN
        fleet = {"status": "logged_in", "started_at": ready + 1, "checked_at": ready + 2, "sha256": "a" * 64}
        with (patch("pmos.production_jilin_review.fleet_check_receipt", return_value=fleet),
              patch("pmos.production_jilin_timeout_cooldown.time.time", return_value=ready + 3)):
            status, output, error = self.invoke(decision=COOLDOWN_DECISION, approval=PAGE_VIEW_APPROVAL)
        self.assertEqual((status, error), (0, ""))
        entry = json.loads(output)["reviewed"]
        self.assertEqual(entry["linked_retry_original"]["attempt"], self.original_attempt)
        self.assertEqual(entry["timeout_counts"]["last_hour"], 3)
        self.assertEqual(entry["timeout_cooldown"], {"tier": "hourly", "settled_at": ended, "ready_at": ready,
                                                     "day_limit": 8, "fleet": fleet})
        self.assertIsNone(self.state.read("page_cursor"))
        self.assertEqual(self.state.blocked()["reason"], UNKNOWN_REQUEST)

    async def test_linked_failures_isolate_and_recollect_without_releasing_either_charge(self):
        self.prepare_linked_failure()
        status, stdout, stderr = self.invoke(decision="isolate-incomplete-day")
        self.assertEqual((status, stderr), (0, ""))
        entry = json.loads(stdout)["reviewed"]
        self.assertEqual(entry["linked_retry_original"]["attempt"], self.original_attempt)
        self.assertEqual(entry["timeout_counts"], {"last_hour": 1, "today": 1, "failed_today": 1, "rescued_today": 0})
        self.assertEqual([(page["page"], page["records"]) for page in entry["saved_pages"]], [(1, 1), (2, 1)])
        self.assertEqual(self.state.blocked()["reason"], UNKNOWN_REQUEST)
        self.assertIsNone(self.state.read("page_cursor"))
        self.state.clear_block(UNKNOWN_REQUEST)
        self.assertEqual(self.invoke(decision="recollect-day")[0], 0)
        self.province = Province.load("jilin")
        self.logical_clock = Clock()
        self.logical_clock.now = 9000.0
        engine, gate, endpoint = self.engine()
        async with gate:
            for _ in range(4):
                await self.collect(engine)
        self.assertEqual(endpoint.wire, [(PERIOD, page) for page in range(1, 5)])
        self.assertEqual(self.journal(engine.ledger), [(1, "same", 1), (2, "same", 1), (3, "new", 1), (4, "new", 1)])
        self.assertFalse(open_checkpoint(engine.ledger.db))
        attempts = (self.original_attempt, self.attempt)
        self.assertEqual([tuple(row) for row in engine.ledger.db.execute(
            "SELECT outcome,charged FROM production_requests WHERE attempt_id IN (?,?) ORDER BY attempt_id", attempts)],
            [("unknown", 1), ("unknown", 1)])
        self.assertIsNone(engine.ledger.db.execute("SELECT 1 FROM released_attempts WHERE attempt_id IN (?,?)",
                                                   attempts).fetchone())

    async def check_reviewed_incomplete_page(self, http_status):
        self.prepare_incomplete(prefix_pages=2, http_status=http_status)
        self.assertEqual(self.invoke(decision="isolate-incomplete-day")[0], 0)
        self.state.clear_block("observation_unknown_request")
        self.assertEqual(self.invoke(decision="recollect-day")[0], 0)
        self.province = Province.load("jilin")
        self.logical_clock = Clock()
        self.logical_clock.now = 9000.0
        engine, gate, endpoint = self.engine()
        async with gate:
            for _ in range(4):
                await self.collect(engine)
        self.assertEqual(endpoint.wire, [(PERIOD, page) for page in range(1, 5)])
        self.assertEqual(self.journal(engine.ledger), [(1, "same", 1), (2, "same", 1), (3, "new", 1), (4, "new", 1)])
        old = engine.ledger.db.execute("SELECT outcome,charged,http_status FROM production_requests WHERE attempt_id=?",
                                      (self.attempt,)).fetchone()
        self.assertEqual(tuple(old), ("unknown", 1, http_status))
        identity = self.page_identity(3)
        self.assertTrue(engine.ledger.consumed_identity(identity.key))
        self.assertIsNone(engine.ledger.db.execute("SELECT 1 FROM released_attempts WHERE attempt_id=?", (self.attempt,)).fetchone())
        with self.assertRaisesRegex(ValueError, REFUSED):
            engine.ledger.begin("collect", self.spec.id, PERIOD, "p0003", identity=identity, day_recollect=self.attempt)
