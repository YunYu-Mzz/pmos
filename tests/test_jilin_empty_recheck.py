import json
from dataclasses import replace
from datetime import datetime
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, Mock, patch

from pmos import periods, production, production_jilin_empty_recheck as recheck
from pmos.contracts import TaskIdentity
from pmos.engine import collection_page_scope
from pmos.faults import Fault
from pmos.production import ProductionEngine, ProductionTransport
from pmos.production_accounting import ProductionLog, initialize_accounting
from pmos.province import Province
from pmos.sampling_decoders import load_decoder
from pmos.spec import scope_key
from pmos.validate import Response


ACCOUNT = "fixture-jilin"


class RecheckTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.now = datetime(2026, 12, 1, 12, tzinfo=periods.CHINA).timestamp()
        self.province = Province.load("jilin")
        self.engine = ProductionEngine(self.province, ACCOUNT, load_decoder("jilin"),
                                       instance=Path(directory.name), clock=lambda: self.now)
        self.addCleanup(self.engine.release)
        self.engine.acquire()
        self.ledger = self.engine.ledger
        initialize_accounting(self.ledger)
        catalog = self.province.datasets()
        self.specs = {name: catalog[name] for name in ("JL237", "JL238", "JL239", "JL558", "JL294", "JL295")}
        self.handoff = {"scope": list(self.specs), "account_alias": ACCOUNT}
        self.patch(self.ledger, "handoff", return_value=self.handoff)
        self.patch(self.ledger, "request_budget", return_value=None)
        self.patch(self.engine, "_production_specs", return_value=self.specs)
        self.patch(self.engine, "spacing_wait", return_value=0)

    def patch(self, target, name, **kwargs):
        patcher = patch.object(target, name, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def seed_empty(self, spec, period, scope="", identity=None):
        self.ledger.seed(spec.id, [period], scope)
        attempt = self.ledger.begin("collect", spec.id, period, collection_page_scope(scope, 1),
                                    identity=identity or self.engine.task_identity(spec, period, scope, page=1))
        self.ledger.finish(attempt, "empty", http_status=200, business_status="200")
        self.ledger.settle_task(spec.id, period, "empty", scope=scope, reason=recheck.EMPTY_REASON)
        return self.ledger.task(spec.id, period, scope)

    def response(self, period, page, size, total):
        rows = [{"date": period, "name": "fixture", "value": (page - 1) * size + index}
                for index in range(min(size, total - (page - 1) * size))]
        return Response(200, "application/json", json.dumps({"code": 200, "data": {"records": rows, "total": total,
                        "current": page, "size": size, "pages": (total + size - 1) // size}}).encode())

    def attach(self):
        transport = object.__new__(ProductionTransport)
        transport.navigation = object()
        transport.send = AsyncMock()
        transport.preflight = AsyncMock()
        transport.forget_page = Mock()
        transport.page_verified = Mock()
        self.engine.transport = transport
        self.patch(self.engine, "_jilin_filter_admission", return_value="option_scopes")
        self.patch(self.engine, "_jilin_menu_failure_streak", return_value=False)
        self.patch(self.engine, "_session", return_value={})
        self.patch(self.engine, "_jilin_cold_menu_retry", return_value=False)
        self.patch(production, "ensure_receipt", return_value=self.handoff)
        return transport

    def test_schedule_window_and_backfill_option_only(self):
        spec = self.specs["JL294"]
        self.now = datetime(2026, 12, 1, 1, 29, 59, tzinfo=periods.CHINA).timestamp()
        first = self.seed_empty(spec, "2026-11-18")
        expired = self.seed_empty(spec, "2026-11-17")
        self.assertIsNone(recheck.pending_task(self.engine, [spec]))
        self.now += 1
        self.assertEqual(recheck.pending_task(self.engine, [spec]), first)
        self.assertIsNone(recheck._round(self.ledger.db, expired, self.now))
        self.assertIsNone(recheck.pending_task(self.engine, [self.specs["JL295"]]))
        self.assertTrue(recheck.eligible(self.specs["JL558"]))
        self.assertTrue(recheck._backfill("JL237", "2026-11-17", "fixture-option"))
        self.assertFalse(recheck._backfill("JL237", "2026-11-17", ""))
        self.assertFalse(recheck._backfill("JL238", "2026-12-02", ""))

    def test_pending_cursor_and_cutover_take_precedence(self):
        spec = self.specs["JL238"]
        self.seed_empty(spec, "2026-11-22")
        self.ledger.seed(spec.id, ["2026-05-20"])
        self.engine.state.write("page_cursor", {"dataset": spec.id, "period": "2026-05-20", "scope": "", "page": 9})
        self.assertEqual(self.engine._next_sendable([spec])[0]["period"], "2026-05-20")
        self.engine.state.remove("page_cursor")
        with patch("pmos.production.filter_trials.cutover_waiting", return_value=True):
            self.assertIsNone(self.engine._next_sendable([spec])[0])
        self.assertEqual(self.engine._next_sendable([spec])[0]["period"], "2026-11-22")

    async def test_backfill_empty_counts_once_then_resumes_daily_next_day(self):
        spec, period = self.specs["JL238"], "2026-11-22"
        self.seed_empty(spec, period)
        transport = self.attach()
        transport.send.return_value = self.response(period, 1, 200, 0)
        await self.engine.collect(spec, period)
        task = self.ledger.task(spec.id, period)
        self.assertEqual((task["status"], task["reason"], task["attempts"], task["updated_at"]),
                         ("empty", recheck.EMPTY_REASON, 2, self.now))
        self.assertIsNone(recheck.pending_task(self.engine, [spec]))
        self.now += 86400
        self.assertEqual(recheck.pending_task(self.engine, [spec])["period"], period)
        await self.engine.collect(spec, period)
        self.assertEqual(transport.send.await_count, 2)
        rounds = self.ledger.db.execute("SELECT round,status FROM jilin_empty_rechecks ORDER BY id").fetchall()
        self.assertEqual(list(map(tuple, rounds)), [(recheck.BACKFILL, "empty"), ("2026-12-02", "empty")])

    async def test_checkpoint_failure_replays_exact_receipt_and_stores_remaining_page(self):
        spec, period = self.specs["JL238"], "2026-11-22"
        self.seed_empty(spec, period)
        transport = self.attach()
        transport.send.side_effect = [self.response(period, 1, 200, 201), self.response(period, 2, 200, 201)]
        started = self.now
        with patch.object(self.engine, "_store_page", side_effect=OSError("fixture checkpoint failure")):
            with self.assertRaises(OSError):
                await self.engine.collect(spec, period)
        self.assertEqual(self.engine._cursor_task([spec])["period"], period)
        self.now += 60
        await self.engine.collect(spec, period)
        self.assertEqual(transport.send.await_count, 1)
        await self.engine.collect(spec, period)
        self.assertEqual(transport.send.await_count, 2)
        task = self.ledger.task(spec.id, period)
        self.assertEqual((task["status"], task["attempts"]), ("saved", 2))
        self.assertEqual(len(list(self.engine.archive.records(spec.id))), 2)
        self.assertEqual(self.ledger.db.execute("SELECT first_nonempty_at FROM jilin_empty_rechecks").fetchone()[0], started)
        events = (self.engine.state.root / "events.jsonl").read_text().splitlines()
        publication, = [json.loads(line) for line in events if 'jilin_daily_first_nonempty' in line]
        self.assertEqual(set(publication), {"at", "phase", "dataset", "first_nonempty_at"})

    def test_exact_option_and_unknown_attempt_cannot_authorize_resend(self):
        spec = replace(self.specs["JL237"], scopes=[{"option": "fixture"}])
        period, scope = "2026-11-17", scope_key(spec.scopes[0])
        identity = self.engine.task_identity(spec, period, scope, page=1)
        task = self.seed_empty(spec, period, scope)
        plan = recheck.start(self.ledger, task, identity)
        wrong = TaskIdentity("jilin", ACCOUNT, spec.id, identity.period, {"_page_size": 200, "option": "other"}, 1, "query")
        attempt_scope = collection_page_scope(scope, 1)
        with self.assertRaisesRegex(ValueError, recheck.REFUSED):
            self.ledger.begin("collect", spec.id, period, attempt_scope, identity=wrong, jilin_empty_recheck=plan)
        attempt = self.ledger.begin("collect", spec.id, period, attempt_scope, identity=identity, jilin_empty_recheck=plan)
        self.ledger.finish(attempt, "unknown", reason="fixture_failure")
        with self.assertRaisesRegex(ValueError, recheck.REFUSED):
            self.ledger.begin("collect", spec.id, period, attempt_scope, identity=identity, jilin_empty_recheck=plan)

    async def test_protection_failure_preserves_empty_and_stops_recheck(self):
        spec, period = self.specs["JL238"], "2026-11-22"
        self.seed_empty(spec, period)
        transport = self.attach()
        transport.send.side_effect = Fault("rate_limited", "rate_limit", http_status=429)
        with self.assertRaisesRegex(Fault, "rate_limited"):
            await self.engine.collect(spec, period)
        self.assertEqual(self.ledger.task(spec.id, period)["attempts"], 1)
        self.assertIsNone(recheck.pending_task(self.engine, [spec]))
        self.assertEqual(self.ledger.db.execute("SELECT status FROM jilin_empty_rechecks").fetchone()[0], "review")

    async def restart_fixture(self, spec, period):
        self.seed_empty(spec, period)
        transport = self.attach()
        first = self.response(period, 1, 200, 201)
        transport.send.return_value = first
        await self.engine.collect(spec, period)
        old = recheck.active(self.ledger, spec.id, period, "")
        previous = recheck.page_attempt(self.ledger, old["id"], 1)
        self.engine.state.remove("page_cursor")
        with self.ledger.db:
            recheck.review(self.ledger, old["id"], "jilin_empty_recheck_interrupted")
            new = self.ledger.db.execute(
                "INSERT INTO jilin_empty_rechecks(dataset,period,scope,round,source_attempt,approval,started_at,status) "
                "VALUES(?,?,?,?,?,?,?,'active')", (spec.id, period, "", "review-fixture", old["source_attempt"], recheck.APPROVAL,
                                                   self.now)).lastrowid
            self.ledger.db.execute("INSERT INTO jilin_empty_recheck_restarts VALUES(?,?,?)", (new, old["id"], json.dumps({
                "prefix": [{"attempt": previous["id"], "identity_key": previous["identity_key"],
                            "sha256": hashlib.sha256(first.body).hexdigest()}]})))
        self.assertEqual(recheck.pending_task(self.engine, [spec])["period"], period)
        return transport, first

    async def test_restart_requires_matching_prefix_before_next_page(self):
        spec, period = self.specs["JL294"], "2026-11-26"
        transport, first = await self.restart_fixture(spec, period)
        transport.send.side_effect = [first, self.response(period, 2, 200, 201)]
        await self.engine.collect(spec, period)
        self.assertEqual(self.engine.state.read("page_cursor")["page"], 2)
        await self.engine.collect(spec, period)
        self.assertEqual(transport.send.await_count, 3)
        self.assertEqual(self.ledger.task(spec.id, period)["status"], "saved")
        self.assertEqual(len(list(self.engine.archive.records(spec.id))), 2)

    async def test_restart_stops_on_first_changed_sha(self):
        spec, period = self.specs["JL294"], "2026-11-26"
        transport, first = await self.restart_fixture(spec, period)
        transport.send.return_value = replace(first, body=first.body + b" ")
        await self.engine.collect(spec, period)
        self.assertEqual(transport.send.await_count, 2)
        self.assertIsNone(self.engine.state.read("page_cursor"))
        self.assertIsNone(recheck.pending_task(self.engine, [spec]))
        self.assertEqual(self.ledger.db.execute("SELECT status,reason FROM jilin_empty_rechecks ORDER BY id DESC LIMIT 1").fetchone()[:],
                         ("review", recheck.PREFIX_MISMATCH))
        self.assertEqual(len(list(self.engine.archive.records(spec.id))), 1)

    async def test_answered_service_failure_keeps_empty_recheck_prefix_and_round(self):
        spec, period = self.specs["JL238"], "2026-11-22"
        self.seed_empty(spec, period)
        transport = self.attach()
        log = ProductionLog(self.ledger, "5030-fixture")
        response = self.response(period, 2, 200, 201)
        raw_error = '{"code":5030,"message":"服务暂不可用"}'.encode()
        pages = []

        async def send(request):
            pages.append(request["match_request_body"])
            if len(pages) == 1:
                return self.response(period, 1, 200, 201)
            if len(pages) > 2:
                return response
            log.attempt = request["_pmos_attempt"]
            log.append({"event": "business_request", "sequence": 1, "method": "POST", "path": request["path"]})
            log.append({"event": "business_response", "sequence": 1, "outcome": "failed", "http_status": 200,
                        "reason": "site_service_unavailable", "message": "服务暂不可用"})
            raise Fault("site_service_unavailable", "site_data", http_status=200, business_status="5030",
                        body=raw_error, detail={"attempt": log.attempt})

        transport.send.side_effect = send
        await self.engine.collect(spec, period)
        prefix = self.engine.state.read("page_cursor")
        with self.assertRaisesRegex(Fault, "^site_service_unavailable$"):
            await self.engine.collect(spec, period)
        self.assertEqual(self.engine.state.read("page_cursor"), prefix)
        self.now += 60
        await self.engine.collect(spec, period)
        self.assertEqual(pages[1], pages[2])
        self.assertEqual(self.ledger.task(spec.id, period)["status"], "saved")
        self.assertEqual(self.ledger.db.execute("SELECT status FROM jilin_empty_rechecks").fetchone()[0], "saved")
