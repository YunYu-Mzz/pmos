"""Synthetic preparation failures through the production gate and real fixture ledger."""
import asyncio
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from pmos import production, production_recheck as rechecks
from pmos.browser.sampling import ComponentSampler
from pmos.faults import Fault
from pmos.production_accounting import ProductionLog
from observation_helpers import Page, Request, Response, Route
from sampling_helpers import DECODER, profile
from test_production import ACCOUNT, TRIAL, approve, sample, set_production


class JilinPreparationTests(unittest.IsolatedAsyncioTestCase):
    async def prepare(self, *, code="jilin_native_date_picker_missing", leaf_target=False,
                      companion_status=200, companion_error=None, companion_payload=None, page_flags=None, empty_recheck=False,
                      report_month=False):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        province, plan = profile(root, pages=(1,) if empty_recheck else (2,))
        self.assertTrue((await sample(province, plan, root, empty=empty_recheck, total=2))["completed_all"])
        set_production(province)
        spec = province.datasets()["fixture"]
        frame = "/fixture-report/#/fixture"
        spec.source["menu_path"] = ["信息披露", "合成报表"]
        spec.request.update(frame=frame, prepare=[{"script": "jilin_bind_query", "args": {"dataset": spec.id}}])
        if empty_recheck:
            spec.request["match_request_body"] = {"date": "{date}"}
        spec.save()
        script = f"args => {{ throw new Error('{code}'); }}"
        script_path = province.directory / "scripts/jilin_bind_query.js"
        script_path.parent.mkdir()
        script_path.write_text(script)

        with patch.dict(os.environ, PMOS_DATA=str(root / "production")):
            approve(province, root, 10)
            engine = production.ProductionEngine(province, ACCOUNT, DECODER)
            self.addCleanup(engine.release)
            engine.state.set_control(collect=True)

            page = Page()
            page.url = province.origin + frame
            page.page = page
            page.is_closed = lambda: False
            evaluate = page.evaluate

            async def fixture_evaluate(source, argument=None):
                if source == script:
                    page.flags.update(page_flags or {})
                    raise RuntimeError(f"Frame.evaluate: Error: {code}")
                return await evaluate(source, argument)

            page.evaluate = fixture_evaluate
            gate = production.ProductionGate(page, engine, ProductionLog(engine.ledger, "prep-fixture"),
                                             asyncio.Event(), dataset_paths={spec.request["path"]},
                                             background_paths=(), telemetry_paths=())

            async def route(path, *, status=200, error=None, payload=None):
                answer = Response(status=status, error=error, payload=payload)
                answer.headers = {"content-type": "application/json"}
                browser_request = Request(province.origin + path, response=answer)
                browser_request.frame = page
                await page.context.handler(Route(browser_request))

            async def select_frame(request):
                if report_month:
                    request["_jilin_native_report_month"] = "2026-10"
                async with gate.navigation("leaf", request):
                    await route("/pageClick", status=companion_status, error=companion_error, payload=companion_payload)
                    if leaf_target:
                        await route(request["path"])
                async with gate.navigation("controls", request):
                    await route(request["path"])
                return page

            native = ComponentSampler(page, province, gate)
            native.select_frame = select_frame
            engine.transport = production.ProductionTransport(native, gate)
            async with gate:
                await engine.tick()
                if empty_recheck:
                    self.assertFalse(gate.closed)
        return engine, spec

    async def test_bound_month_cancels_the_leaf_default_before_preparing_the_selected_month(self):
        engine, spec = await self.prepare(leaf_target=True, report_month=True)
        attempt = engine.ledger.last_attempt("collect")
        self.assertIsNone(engine.state.blocked())
        self.assertEqual((attempt["outcome"], attempt["reason"]), ("not_sent", "jilin_native_date_picker_missing"))
        requests = engine.ledger.db.execute("SELECT path,charged,outcome FROM production_requests ORDER BY sequence")
        self.assertEqual(list(map(tuple, requests)), [("/pageClick", 1, "finished"),
                         (spec.request["path"], 0, "not_sent"), (spec.request["path"], 0, "not_sent")])

    async def test_proven_unsent_preparation_hold_leaves_the_task_pending_and_identity_unspent(self):
        for code in ("jilin_native_date_picker_missing", "jilin_native_page_size_unlisted", "jilin_native_member_scope_missing"):
            with self.subTest(code=code):
                engine, spec = await self.prepare(code=code)
                self.assertIsNone(engine.state.blocked())
                holds = engine.dataset_holds()
                self.assertEqual(set(holds), {spec.id})
                self.assertEqual((holds[spec.id]["reason"], holds[spec.id]["status"]), (f"unsent:{code}", "paused"))
                if code == "jilin_native_member_scope_missing":
                    self.assertNotIn("until", holds[spec.id])
                attempt = engine.ledger.last_attempt("collect")
                self.assertEqual((attempt["outcome"], attempt["reason"]), ("not_sent", code))
                self.assertEqual(engine.ledger.task(spec.id, TRIAL)["status"], "pending")
                identity = engine.ledger.db.execute("SELECT identity_key FROM attempt_identities WHERE attempt_id=?",
                                                    (attempt["id"],)).fetchone()[0]
                self.assertFalse(engine.ledger.consumed_identity(identity))
                outcomes = engine.ledger.db.execute("SELECT path,charged,outcome FROM production_requests ORDER BY sequence")
                self.assertEqual(list(map(tuple, outcomes)), [("/pageClick", 1, "finished"),
                                                              (spec.request["path"], 0, "not_sent")])

    async def test_preparation_hold_preserves_one_shot_empty_period_recheck_reservation(self):
        code = "jilin_native_date_picker_missing"
        engine, spec = await self.prepare(code=code, leaf_target=True, empty_recheck=True)
        self.assertIsNone(engine.state.blocked())
        attempt = engine.ledger.last_attempt("collect")
        self.assertEqual((attempt["outcome"], attempt["reason"]), ("not_sent", code))
        identity = engine.ledger.db.execute("SELECT identity_key FROM attempt_identities WHERE attempt_id=?",
                                            (attempt["id"],)).fetchone()[0]
        self.assertTrue(engine.ledger.consumed_identity(identity))  # The original sampling tombstone stays active.
        self.assertIsNone(rechecks.formal_page_attempt(engine.ledger.db, identity))
        self.assertEqual(rechecks.recorded_attempt(engine.ledger.db, identity)["attempt_id"], attempt["id"])
        self.assertEqual(engine.ledger.task(spec.id, TRIAL)["status"], "pending")
        holds = engine.dataset_holds()
        self.assertEqual((holds[spec.id]["reason"], holds[spec.id]["status"]), (f"unsent:{code}", "paused"))
        self.assertNotIn("until", holds[spec.id])
        requests = [tuple(row) for row in engine.ledger.db.execute(
            "SELECT path,charged,outcome FROM production_requests ORDER BY sequence")]
        self.assertEqual(requests, [("/pageClick", 1, "finished"), (spec.request["path"], 0, "not_sent"),
                                    (spec.request["path"], 0, "not_sent")])

        engine.state.remove("dataset_holds")
        with self.assertRaises(Fault) as failure:
            await engine.collect(spec, TRIAL)
        self.assertEqual(failure.exception.code, code)
        self.assertTrue(failure.exception.unsent)
        self.assertEqual(engine.dataset_holds()[spec.id]["reason"], f"unsent:{code}")
        self.assertEqual(engine.ledger.last_attempt("collect")["id"], attempt["id"])
        self.assertEqual(engine.ledger.db.execute("SELECT COUNT(*) FROM production_requests").fetchone()[0], len(requests))

    async def test_forwarded_default_on_target_path_retains_province_block(self):
        for code in ("jilin_native_date_picker_missing", "jilin_native_member_scope_missing"):
            with self.subTest(code=code):
                engine, spec = await self.prepare(code=code, leaf_target=True)
                attempt = engine.ledger.last_attempt("collect")
                self.assertEqual(attempt["outcome"], "failed")
                self.assertEqual(engine.state.blocked()["reason"], code)
                self.assertEqual(engine.dataset_holds(), {})
                row = engine.ledger.db.execute("SELECT charged,outcome FROM production_requests WHERE path=? ORDER BY sequence",
                                               (spec.request["path"],)).fetchone()
                self.assertEqual(tuple(row), (1, "finished"))

    async def test_unknown_companion_response_retains_province_block(self):
        engine, _ = await self.prepare(code="jilin_native_member_scope_missing", companion_error="synthetic unfinished response")
        self.assertEqual(engine.state.blocked()["reason"], "observation_unknown_request")
        row = engine.ledger.db.execute("SELECT charged,outcome FROM production_requests WHERE path='/pageClick'").fetchone()
        self.assertEqual(tuple(row), (1, "unknown"))

    async def test_auth_permission_and_rate_protections_retain_province_block(self):
        for status in (401, 403, 412, 429):
            with self.subTest(status=status):
                engine, _ = await self.prepare(companion_status=status)
                self.assertEqual(engine.state.blocked()["reason"], f"observation_http_{status}")
        for flag, reason in (("captcha", "observation_captcha"), ("login_form", "observation_login_form"),
                             ("frequent", "observation_rate_limited")):
            with self.subTest(flag=flag):
                engine, _ = await self.prepare(page_flags={flag: True})
                self.assertEqual(engine.state.blocked()["reason"], reason)

    async def test_unreviewed_local_error_retains_province_block(self):
        engine, _ = await self.prepare(code="jilin_frame_route_changed")
        self.assertEqual(engine.state.blocked()["reason"], "jilin_frame_route_changed")
        self.assertEqual(engine.dataset_holds(), {})

    async def test_rate_limit_reports_trigger_category_and_bounded_message(self):
        real_record = production.ProductionGate.record
        for code, message, category in ((5030, "合成夹具：稍后再试", "retry_later"),
                                         (5030, "访问频繁", "too_frequent"),
                                         (429, "合成状态", "business_status")):
            with self.subTest(category=category):
                with patch.object(production.ProductionGate, "record", autospec=True) as record:
                    record.side_effect = real_record
                    engine, _ = await self.prepare(companion_payload={"code": code, "message": message, "data": None})
                self.assertEqual(engine.state.blocked()["reason"], "observation_rate_limited")
                fields, = [call.kwargs for call in record.call_args_list if "rate_limit_trigger" in call.kwargs]
                self.assertEqual(fields["rate_limit_trigger"], category)
                self.assertEqual(fields["message"], message[:200])
