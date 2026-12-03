"""A scheduled recheck reads a day's lists once, using only synthetic routes."""
from contextlib import closing
from dataclasses import replace
from datetime import date
import hashlib
import json
from unittest.mock import AsyncMock, patch

from pmos import periods
from pmos.browser.option_list_mount import OPTION_LIST_MOUNT_JS
from pmos.browser.sampling import GUARD_REQUEST_GONE, guard_browser
from pmos.production_accounting import ProductionLog
from pmos.province_registry import OPTION_LIST_EMPTY_FAULT, OPTION_NOT_LISTED_FAULT

import test_production_multi_option_lists as multi
import test_production_option_list_reuse as single
from observation_helpers import CDPSession
from test_browser_guard import pause
from test_production_review import OPTION_LIST, PERIOD, ProductionRouteFixture, ReviewFixture


class OptionListRetryTests(ProductionRouteFixture):
    def setUp(self):
        self.day = date(2026, 11, 21)  # PERIOD is newest_due (lag_days = 1).
        self.enterContext(patch.object(periods, "today", side_effect=lambda: self.day))
        self.interval = 6 * 3600

    def fixture(self, dataset, *, budget=30):
        if dataset in ("HL022", "HL030"):
            return multi.MultiOptionListTests.fixture(self, dataset, native=True)
        return ReviewFixture(self, periods=[], dataset=dataset, list_mount=True, budget=budget)

    async def attach(self, fixture, *, scoped=True):
        if fixture.dataset in ("HL022", "HL030"):
            engine, gate, behavior = await multi.MultiOptionListTests.attach(self, fixture)
            scopes = sorted(key for key, _ in fixture.spec.scope_items())

            async def leaf(_):
                # A native default on entry must still be blocked. The two
                # metadata replies really are this report's selected day.
                await behavior.wire(fixture.path)
                await multi.MultiOptionListTests.leaf_lists(fixture, behavior)

            behavior.leaf = leaf
            behavior.list_paths = [fixture.path + "DataTypeList", fixture.path + "CorridorList"]
            behavior.empty_path = multi.TYPE_LIST if fixture.dataset == "HL022" else multi.CORRIDOR_LIST
            behavior.pages[behavior.empty_path] = []
        else:
            engine, gate, behavior, scopes = await single.EmptyOptionListReuseTests.bind_list(
                self, fixture, run=f"retry-fixture-{fixture.clock}", scoped=scoped)
            behavior.list_paths = [OPTION_LIST]
            behavior.preparation_defaults = 1

            async def target():
                scope = fixture.spec.scope_values(behavior.scope_to_collect)
                await behavior.wire(fixture.path, body={"date": PERIOD, **scope})

            behavior.component_wire = target

        async def reload(**_):
            behavior.mount = "b" * 32 if behavior.mount == "a" * 32 else "a" * 32
            gate.page.context.emit("framenavigated", gate.page)

        gate.page.reload = AsyncMock(side_effect=reload)
        return engine, gate, behavior, scopes

    async def defer(self, engine, fixture, scopes, day=PERIOD):
        for scope in scopes:
            engine.ledger.seed(fixture.dataset, [day], scope)
            await engine.tick()
            task = engine.ledger.task(fixture.dataset, day, scope)
            self.assertEqual((task["status"], task["reason"], task["artifact_sha256"]),
                             ("deferred", "option_list_empty", None))

    def status(self, fixture):
        code, output, error = fixture.invoke("status")
        self.assertEqual((code, error), (0, ""))
        return json.loads(output)["option_list_retries"]["datasets"][fixture.dataset]

    @staticmethod
    def history(engine):
        return [dict(row) for row in engine.ledger.db.execute("SELECT * FROM production_option_list_retries ORDER BY attempt_id")]

    async def test_empty_group_rechecks_once_then_nonempty_group_resumes_normal_collection(self):
        for dataset in ("HL022", "HL030", "HL051"):
            with self.subTest(dataset=dataset), closing(self.fixture(dataset)) as fixture:
                engine, gate, behavior, all_scopes = await self.attach(fixture)
                ledger = engine.ledger
                # Exercise the whole product for HL022 and a second independent
                # multi-list path whose corridor reply is the empty one.
                scopes = all_scopes[:3] if dataset == "HL030" else all_scopes
                async with gate:
                    await self.defer(engine, fixture, scopes)
                    old = [dict(row) for row in ledger.db.execute("SELECT * FROM production_option_list_deferrals")]
                    old_wire = [dict(row) for row in ledger.db.execute("SELECT * FROM production_requests")]
                    self.assertEqual(behavior.sent, behavior.list_paths)
                    fixture.clock += self.interval - 2
                    await engine.tick()
                    gate.page.reload.assert_not_awaited()
                    fixture.clock += 3
                    await engine.tick()
                    for _ in range(2):
                        await engine.tick()
                    gate.page.reload.assert_awaited_once()
                    empty, = self.history(engine)
                    self.assertEqual((empty["result"], empty["reopened"]), ("empty", 0))
                    self.assertEqual(behavior.sent, behavior.list_paths * 2)
                    for scope in scopes:
                        self.assertEqual(ledger.task(dataset, PERIOD, scope)["reason"], "option_list_empty")
                    # Include a different reason to prove that a nonempty recheck
                    # cannot bulk release a settled "not listed" combination.
                    terminal = "synthetic-unlisted"
                    ledger.seed(dataset, [PERIOD], terminal)
                    ledger.settle_task(dataset, PERIOD, "deferred", scope=terminal, reason="option_not_listed")

                    if dataset == "HL051":
                        present = next(key for key, values in fixture.spec.scope_items() if values["option"] == "synthetic A")
                        behavior.preparation_data = [{"name": "synthetic A"}]
                        behavior.error = OPTION_NOT_LISTED_FAULT
                    else:
                        present = next(key for key, values in fixture.spec.scope_items() if values == {
                            "corridor": "fixture 000", "dataType": "type-b"})
                        behavior.pages.update({multi.TYPE_LIST: [{"data_type": "type-a"}, {"data_type": "type-b"}],
                                               multi.CORRIDOR_LIST: [{"corridor": "fixture 000"}]})
                    fixture.clock += self.interval + 1
                    await engine.tick()
                    _, published = self.history(engine)
                    self.assertEqual((published["result"], published["reopened"]), ("nonempty", len(scopes)))
                    self.assertEqual(behavior.sent, behavior.list_paths * 3)  # Still no target query.
                    self.assertEqual(gate.page.reload.await_count, 2)
                    self.assertEqual(ledger.attempts_since_handoff(), 3 * len(behavior.list_paths))
                    self.assertEqual(old, [dict(row) for row in ledger.db.execute("SELECT * FROM production_option_list_deferrals")])
                    self.assertEqual(old_wire, [dict(row) for row in ledger.db.execute(
                        "SELECT * FROM production_requests ORDER BY rowid LIMIT ?", (len(old_wire),))])
                    self.assertEqual(ledger.task(dataset, PERIOD, terminal)["reason"], "option_not_listed")
                    for scope in scopes:
                        task = ledger.task(dataset, PERIOD, scope)
                        self.assertEqual((task["status"], task["reason"], task["attempts"]), ("pending", None, 1))
                    for run in (empty, published):
                        attempt = ledger.db.execute("SELECT kind,outcome FROM attempts WHERE id=?", (run["attempt_id"],)).fetchone()
                        self.assertEqual(tuple(attempt), ("probe", "not_sent"))
                        sources = json.loads(run["sources_json"])
                        self.assertCountEqual([row["path"] for row in sources], behavior.list_paths)
                        for source in sources:
                            digest = source["response_sha256"]
                            self.assertEqual(source["source_attempt_id"], run["attempt_id"])
                            self.assertEqual(hashlib.sha256((fixture.instance / "evidence" / digest).read_bytes()).hexdigest(), digest)

                    if dataset == "HL022":
                        # A remaining absent combination reuses the fresh wire
                        # proof; a listed one uses the ordinary native target.
                        absent = next(key for key, values in fixture.spec.scope_items() if values["corridor"] == "fixture 001")
                        selections = behavior.selections
                        await multi.MultiOptionListTests.defer(self, engine, fixture, absent, "option_not_listed")
                        self.assertEqual(behavior.selections, selections)
                        self.assertEqual(behavior.sent, behavior.list_paths * 3)
                        fixture.attempt = ledger.last_attempt("collect")["id"]
                        behavior.leaf = behavior.error = None
                        await engine.collect(fixture.spec, PERIOD, present)
                        self.assertEqual(behavior.sent[-1], fixture.path)
                        self.assertEqual(ledger.task(dataset, PERIOD, present)["status"], "saved")
                engine.release()
                if dataset == "HL022":
                    self.assertEqual(fixture.review("retry")[0], 0)

    async def test_interval_and_four_retry_limit_survive_restart(self):
        with closing(self.fixture("HL051")) as fixture:
            engine, gate, behavior, scopes = await self.attach(fixture)
            async with gate:
                await self.defer(engine, fixture, scopes)
                fixture.clock += self.interval + 1
                await engine.tick()
            engine.release()
            engine, gate, behavior, _ = await self.attach(fixture)
            async with gate:
                await engine.tick()
                gate.page.reload.assert_not_awaited()
                for _ in range(4):
                    fixture.clock += self.interval + 1
                    await engine.tick()
                    await engine.tick()
            self.assertEqual(gate.page.reload.await_count, 3)
            self.assertEqual(len(self.history(engine)), 4)
            self.assertEqual(behavior.sent, [OPTION_LIST] * 3)
            current, = self.status(fixture)["recent"]
            self.assertEqual((current["period"], current["status"], current["retries_used"], current["deferred"]),
                             (PERIOD, "retry_limit_reached", 4, len(scopes)))
            self.assertTrue(all(engine.ledger.task(fixture.dataset, PERIOD, key)["status"] == "deferred" for key in scopes))

    async def test_hl052_cancellation_in_entry_leaves_the_dated_deferral_and_no_send(self):
        with closing(self.fixture("HL052")) as fixture:
            engine, gate, behavior, scopes = await self.attach(fixture)
            ledger = engine.ledger
            session = CDPSession(gate.page, "Fetch.continueRequest")
            async with guard_browser(gate.page, gate), gate:
                await self.defer(engine, fixture, scopes)
                deferrals = ledger.db.execute("SELECT * FROM production_option_list_deferrals ORDER BY attempt_id").fetchall()
                wire = ledger.db.execute("SELECT * FROM production_requests ORDER BY rowid").fetchall()

                async def reload(**kwargs):
                    pause(session, "entry-document", network_event="Network.loadingFailed", network_fields={"canceled": True})
                    await gate.wait_idle()

                gate.page.reload.side_effect = reload
                fixture.clock += self.interval + 1
                await engine.tick()
                self.assertTrue(gate.awaiting_target_reopen)
                self.assertFalse(engine.state.blocked())
                await engine.tick()
                gate.page.reload.assert_awaited_once()

            probe, = self.history(engine)
            self.assertEqual((probe["result"], probe["sources_json"], probe["reopened"]), (None, None, None))
            attempt = ledger.db.execute("SELECT kind,outcome,reason FROM attempts WHERE id=?", (probe["attempt_id"],)).fetchone()
            self.assertEqual(tuple(attempt), ("probe", "failed", GUARD_REQUEST_GONE))
            self.assertEqual(ledger.db.execute("SELECT * FROM production_requests ORDER BY rowid").fetchall(), wire)
            self.assertEqual(ledger.db.execute("SELECT * FROM production_option_list_deferrals ORDER BY attempt_id").fetchall(), deferrals)
            self.assertEqual(behavior.sent, [OPTION_LIST])
            self.assertTrue(all(ledger.task(fixture.dataset, PERIOD, key)["reason"] == "option_list_empty" for key in scopes))

    async def test_window_is_inclusive_and_limited_by_newest_due(self):
        with closing(self.fixture("HL051")) as fixture:
            engine, gate, behavior, scopes = await self.attach(fixture)
            async with gate:
                # Some receipts predate the currently approved lag.
                fixture.spec = replace(fixture.spec, period={**fixture.spec.period, "lag_days": 0})
                fixture.spec.save()
                for day in ("2026-11-17", "2026-11-18", PERIOD, "2026-11-21"):
                    await self.defer(engine, fixture, scopes[:1], day)
                fixture.spec = replace(fixture.spec, period={**fixture.spec.period, "lag_days": 1})
                fixture.spec.save()
                fixture.clock += self.interval + 1
                for _ in range(4):
                    await engine.tick()
            self.assertEqual([row["period"] for row in self.history(engine)], [PERIOD, "2026-11-18"])
            status = self.status(fixture)
            self.assertEqual((status["newest_due"], status["outside_window"]), (PERIOD, ["2026-11-17"]))
            self.assertEqual(status["recent"][0]["status"], "not_due")

    async def test_pauses_and_terminal_absence_do_not_dispatch(self):
        with closing(self.fixture("HL051")) as fixture:
            engine, gate, behavior, scopes = await self.attach(fixture)
            async with gate:
                await self.defer(engine, fixture, scopes[:1])
                engine.ledger.seed(fixture.dataset, [PERIOD], scopes[1])
                engine.ledger.settle_task(fixture.dataset, PERIOD, "deferred", scope=scopes[1], reason="option_not_listed")
                fixture.clock += self.interval + 1
                engine.hold_dataset(fixture.dataset, "fixture_pause", "paused")
                await engine.tick()
                engine.state.remove("dataset_holds")
                engine.state.set_control(paused=True)
                await engine.tick()
                engine.state.set_control(paused=False)
                engine.state.set_control(stop_all=True)
                await engine.tick()
                engine.state.set_control(stop_all=False)
                engine.ledger.reopen(fixture.dataset, PERIOD, scopes[0])
                engine.ledger.settle_task(fixture.dataset, PERIOD, "deferred", scope=scopes[0], reason="option_not_listed")
                await engine.tick()
            self.assertEqual(self.history(engine), [])
            gate.page.reload.assert_not_awaited()

    async def test_incomplete_double_list_never_releases_other_combinations(self):
        with closing(self.fixture("HL022")) as fixture:
            engine, gate, behavior, scopes = await self.attach(fixture)
            async with gate:
                await self.defer(engine, fixture, scopes[:3])
                fixture.clock += self.interval + 1

                async def partial(_):
                    behavior.applied_day = PERIOD
                    await behavior.wire(fixture.path + "DataTypeList", body=multi.native_body(PERIOD),
                                        payload={"status": 0, "data": [{"data_type": "type-a"}]})

                behavior.leaf = partial
                behavior.error = OPTION_NOT_LISTED_FAULT
                await engine.tick()
                gate.page.reload.assert_awaited_once()
            checked, = self.history(engine)
            self.assertIsNone(checked["result"])
            self.assertIsNone(checked["reopened"])
            self.assertEqual(behavior.sent, behavior.list_paths + behavior.list_paths[:1])
            for scope in scopes[:3]:
                self.assertEqual(engine.ledger.task(fixture.dataset, PERIOD, scope)["reason"], "option_list_empty")

    async def test_a_new_empty_proof_also_serves_pending_combinations_and_review(self):
        with closing(self.fixture("HL051")) as fixture:
            engine, gate, behavior, scopes = await self.attach(fixture)
            async with gate:
                await self.defer(engine, fixture, scopes[:1])
                engine.ledger.seed(fixture.dataset, [PERIOD], scopes[1])
                fixture.clock += self.interval + 1
                await engine.tick()  # An eligible recheck takes the same-day slot first.
                refreshed, = self.history(engine)
                self.assertEqual(refreshed["result"], "empty")
                self.assertEqual(engine.ledger.task(fixture.dataset, PERIOD, scopes[1])["status"], "pending")
                behavior.preparation_path = None  # The still-mounted page would not load another list.
                await engine.tick()
            self.assertEqual(behavior.sent, [OPTION_LIST] * 2)
            self.assertEqual(engine.ledger.task(fixture.dataset, PERIOD, scopes[1])["reason"], "option_list_empty")
            fixture.attempt = engine.ledger.last_attempt("collect")["id"]
            engine.release()
            code, output, error = fixture.review("retry")
            self.assertEqual((code, error), (0, ""))
            self.assertEqual(json.loads(output)["reviewed"]["source_attempt_id"], refreshed["attempt_id"])

    async def test_default_only_spec_rechecks_its_original_dated_list(self):
        for missing_binding in (False, True):
            with self.subTest(missing_binding=missing_binding), closing(self.fixture("HL063")) as fixture:
                fixture.spec = replace(fixture.spec, period={**fixture.spec.period, "lag_days": 1})
                fixture.spec.request["match_request_body"] = {"date": "{date}"}
                binding = fixture.spec.request["prepare"][0]["args"]
                binding["dateOptionValueField"] = "name"
                engine, gate, behavior, scopes = await self.attach(fixture, scoped=False)
                async with gate:
                    self.assertEqual(scopes, [""])
                    await self.defer(engine, fixture, scopes)
                    fixture.clock += self.interval + 1
                    behavior.error = None
                    behavior.preparation_data = [{"name": "available"}]
                    if missing_binding:
                        del binding["dateOptionValueField"]
                        fixture.spec.save()
                    await engine.tick()
                task = engine.ledger.task(fixture.dataset, PERIOD)
                if missing_binding:
                    self.assertEqual(self.history(engine), [])
                    self.assertEqual(task["reason"], "option_list_empty")
                    self.assertIn(fixture.dataset, engine.dataset_holds())
                    gate.page.reload.assert_not_awaited()
                else:
                    refreshed, = self.history(engine)
                    self.assertEqual((refreshed["result"], task["status"]), ("nonempty", "pending"))
                    self.assertEqual(behavior.sent, [OPTION_LIST] * 2)

    async def test_gate91_unscoped_dated_lists_recheck_until_listed_or_four_times(self):
        # GATE-91: these tables bind their dated list with scope '' like HL063
        # and were deferred on an empty list but never rechecked before.
        for dataset in ("HL014", "HL044", "HL045", "HL047", "HL048", "HL049", "HL050", "HL061"):
            for published in (False, True):
                with self.subTest(dataset=dataset, published=published), closing(self.fixture(dataset)) as fixture:
                    fixture.spec = replace(fixture.spec, period={**fixture.spec.period, "lag_days": 1})
                    fixture.spec.request["match_request_body"] = {"date": "{date}"}
                    fixture.spec.request["prepare"][0]["args"]["dateOptionValueField"] = "name"
                    engine, gate, behavior, scopes = await self.attach(fixture, scoped=False)
                    async with gate:
                        self.assertEqual(scopes, [""])
                        await self.defer(engine, fixture, scopes)
                        fixture.clock += self.interval - 2
                        await engine.tick()
                        self.assertEqual(self.history(engine), [])  # Not before six hours.
                        if published:
                            fixture.clock += 3
                            behavior.error = None
                            behavior.preparation_data = [{"name": "available"}]
                            await engine.tick()
                        else:
                            for _ in range(5):
                                fixture.clock += self.interval + 1
                                await engine.tick()
                                await engine.tick()
                    task = engine.ledger.task(fixture.dataset, PERIOD)
                    rows = self.history(engine)
                    if published:
                        refreshed, = rows
                        self.assertEqual((refreshed["result"], refreshed["reopened"]), ("nonempty", 1))
                        self.assertEqual((task["status"], task["reason"]), ("pending", None))
                    else:
                        self.assertEqual([row["result"] for row in rows], ["empty"] * 4)
                        self.assertEqual((task["status"], task["reason"], task["attempts"]),
                                         ("deferred", "option_list_empty", 1))
                        current, = self.status(fixture)["recent"]
                        self.assertEqual((current["status"], current["retries_used"]), ("retry_limit_reached", 4))
                    self.assertNotIn(fixture.path, behavior.sent)

    async def test_unproved_or_protected_refresh_keeps_all_deferrals(self):
        for fault in ("wrong_day", "missing", "remount", "interrupted", "HTTP 401", "HTTP 403", "HTTP 412", "HTTP 429",
                      "pacing", "budget"):
            with self.subTest(fault=fault), closing(self.fixture("HL051", budget=2 if fault == "budget" else 30)) as fixture:
                engine, gate, behavior, scopes = await self.attach(fixture)
                async with gate:
                    await self.defer(engine, fixture, scopes[:1])
                    fixture.clock += self.interval + 1
                    behavior.preparation_data = [{"name": "synthetic A"}]
                    behavior.error = None
                    if fault == "wrong_day":
                        behavior.preparation_date = "2026-11-19"
                    elif fault == "missing":
                        behavior.preparation_path = None
                    elif fault == "remount":
                        evaluate = gate.page.evaluate

                        async def changed(script, args=None):
                            if script == OPTION_LIST_MOUNT_JS and behavior.sent == [OPTION_LIST, OPTION_LIST]:
                                behavior.mount = "c" * 32
                            return await evaluate(script, args)

                        gate.page.evaluate = changed
                    elif fault == "pacing":
                        engine.policy = replace(engine.policy, response_interval_seconds=8 * 3600)
                    elif fault == "budget":
                        log = ProductionLog(engine.ledger, "spent-by-other-request")
                        log.attempt = engine.ledger.begin("keepalive", fixture.dataset)
                        log.append({"event": "business_request", "sequence": 1, "method": "POST", "path": "/fixture-keeper"})
                        log.append({"event": "business_response", "sequence": 1, "outcome": "finished", "http_status": 200})
                        engine.ledger.finish(log.attempt, "success")
                    elif fault == "interrupted":
                        behavior.prepare_callback = lambda _: gate.user_stop.set()
                    elif fault.startswith("HTTP"):
                        behavior.preparation_status = int(fault[5:])
                    await engine.tick()
                rows = self.history(engine)
                self.assertEqual([row["result"] for row in rows], [] if fault in ("pacing", "budget") else [None])
                task = engine.ledger.task(fixture.dataset, PERIOD, scopes[0])
                self.assertEqual((task["status"], task["reason"], task["attempts"]), ("deferred", "option_list_empty", 1))
                identity = engine.task_identity(fixture.spec, PERIOD, scopes[0])
                self.assertFalse(engine.ledger.consumed_identity(identity.key))
                self.assertNotIn(fixture.path, behavior.sent)
                if fault.startswith("HTTP"):
                    self.assertEqual(engine.state.blocked()["reason"], "observation_http_" + fault[5:])
                if fault in ("pacing", "budget"):
                    gate.page.reload.assert_not_awaited()
