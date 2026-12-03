"""Explicit Heilongjiang calls and dated list reuse with synthetic browser routes."""
import asyncio
from contextlib import closing
from dataclasses import replace
import hashlib
import json
from types import SimpleNamespace

from observation_helpers import Request, Response, Route
from pmos.browser.production_component import PINNED_PREPARE
from pmos.contracts import canonical
from pmos.engine import task_identity
from pmos.faults import Fault
from pmos.ledger import Ledger
from pmos.production import TARGET_NOT_SENT
from pmos.province_registry import OPTION_NOT_LISTED_FAULT, REQUEST_OUTSIDE_SCOPE
from test_production_review import (
    ACCOUNT, APPROVAL, DIRECTORY_CONFIG, DIRECTORY_TARGET, INITIAL_DEFAULT, OPTION_LIST, PAGE_CLICK, PERIOD, PREPARE_SCRIPT,
    ProductionRouteFixture, ReviewFixture,
)


FOREIGN = DIRECTORY_TARGET + "JY"
FOREIGN_ABORT = "production_foreign_dataset_not_sent"
DUPLICATE = "production_duplicate_target_not_sent"
PAGER = {"page": 1, "size": 20}


def encrypted(payload):
    return {"publicKey": "fixture-key", "authKey": {"sm2": payload, "sm4": payload}}


class QueryHookFixture(ProductionRouteFixture):
    async def bind_hook(self, fixture, *, run="prep-fixture"):
        engine, gate, behavior = await self.bind(fixture, navigation_probe=False, run=run)
        gate.dataset_paths.update({DIRECTORY_TARGET, FOREIGN})
        engine.policy = replace(engine.policy, response_interval_seconds=0)
        gate.interval = 0
        page = gate.page
        page.main_frame = page
        page.is_detached = lambda: False
        page.on, page.remove_listener = page.context.on, page.context.remove_listener
        frame_source = {"page": page, "frame": page}
        callbacks = {}
        behavior.epoch = "fixture-epoch"
        behavior.view = "fixture-view"
        behavior.error = behavior.prepared = None
        behavior.keep_mounted = False

        async def expose(name, callback):
            self.assertEqual(callbacks, {})  # One page binding across attempts.
            callbacks[name] = callback

        async def hook(action, value, *, source=None, audit=None):
            audit = audit or behavior.last_prepare["pmosQueryAudit"]
            self.assertEqual(audit["mount"], behavior.view)
            return await callbacks[audit["binding"]](source or frame_source, audit["token"], action, value)

        page.expose_binding = expose
        behavior.hook = hook
        behavior.mark = lambda: hook("query", PAGER)
        native = engine.transport.native
        select_frame, evaluate = native.select_frame, page.evaluate

        async def select(request):
            if behavior.keep_mounted:
                behavior.last_request = request
                frame = page
            else:
                frame = await select_frame(request)
            gate.query_report_ready(frame, request, behavior.epoch, behavior.view, PAGER)
            return frame

        async def evaluate_with_hook(script, args=None):
            if script == native.scripts.get(PINNED_PREPARE):
                behavior.last_prepare["pmosQueryAudit"] = args["audit"]
                return True
            value = await evaluate(script, args)
            if script == PREPARE_SCRIPT and behavior.prepared:
                await behavior.prepared()
            return value

        native.select_frame, page.evaluate = select, evaluate_with_hook
        return engine, gate, behavior

    @staticmethod
    def evidence(fixture, *events):
        journal = fixture.instance / "evidence/production_requests.jsonl"
        return [entry for entry in map(json.loads, journal.read_text().splitlines()) if entry["event"] in events]


class ProductionUnhookedForeignTests(QueryHookFixture):
    async def test_unhooked_call_aborts_foreign_before_target_but_keeps_existing_rules_after_send(self):
        for repeated_path in (DIRECTORY_TARGET, FOREIGN):
            with self.subTest(path=repeated_path), closing(ReviewFixture(self, directory=True)) as fixture:
                engine, gate, behavior = await self.bind(fixture)
                gate.dataset_paths.add(FOREIGN)
                behavior.error = None

                async def query():
                    first = await behavior.wire(FOREIGN)
                    self.assertEqual((first.continue_calls, first.abort_calls), (0, 1))
                    self.assertFalse(gate.closed)
                    self.assertEqual((await behavior.wire(fixture.path)).continue_calls, 1)
                    self.assertEqual((await behavior.wire(repeated_path)).abort_calls, 1)

                behavior.component_wire = query
                async with gate:
                    await engine.tick()
                    self.assertEqual(gate.reason, REQUEST_OUTSIDE_SCOPE)
                self.assertEqual(behavior.sent, [PAGE_CLICK, fixture.path])
                aborted = self.evidence(fixture, "business_aborted")
                self.assertEqual([(event["path"], event["reason"]) for event in aborted],
                                 [(FOREIGN, FOREIGN_ABORT), (repeated_path, REQUEST_OUTSIDE_SCOPE)])
                self.assertTrue(engine.ledger.consumed_identity(fixture.identity.key))

    async def test_unhooked_foreign_response_already_sent_keeps_province_protection(self):
        for status in (200, 401, 403, 412, 429):
            with self.subTest(status=status), closing(ReviewFixture(self, directory=True)) as fixture:
                engine, gate, behavior = await self.bind(fixture, navigation_probe=False)
                gate.dataset_paths.add(FOREIGN)
                behavior.error = None

                async def untracked():
                    actual = Request(fixture.province.origin + FOREIGN, response=Response(status))
                    actual.frame = gate.page
                    gate.page.context.emit("response", actual.answer)

                behavior.component_wire = untracked
                async with gate:
                    await engine.tick()
                reason = "observation_untracked_business" if status == 200 else f"observation_http_{status}"
                self.assertEqual(fixture.state.blocked()["reason"], reason)
                self.assertEqual(self.evidence(fixture, "production_dataset_request_rejected"), [])

    async def test_unhooked_preparation_429_stops_all_requests(self):
        fixture = ReviewFixture(self, directory=True)
        engine, gate, behavior = await self.bind(fixture)
        gate.dataset_paths.add(FOREIGN)
        behavior.error = None
        behavior.preparation_path, behavior.preparation_status = DIRECTORY_CONFIG, 429
        async with gate:
            await engine.tick()
        self.assertEqual(behavior.sent, [PAGE_CLICK, DIRECTORY_CONFIG])
        self.assertEqual(fixture.state.blocked()["reason"], "observation_http_429")


class ProductionQueryHookTests(QueryHookFixture):
    async def test_directory_defaults_and_identical_encrypted_duplicate_do_not_stop_the_selected_target(self):
        for defaults in (1, 2):
            with self.subTest(defaults=defaults), closing(ReviewFixture(self, directory=True, dataset="HL081", query_hook=True)) as fixture:
                engine, gate, behavior = await self.bind_hook(fixture)
                behavior.preparation_path = DIRECTORY_CONFIG

                async def query():
                    # The matcher is already armed, but the native click has not happened.
                    for _ in range(defaults):
                        early = await behavior.wire(fixture.path, body=encrypted("initial"))
                        self.assertEqual((early.continue_calls, early.abort_calls), (0, 1))
                    self.assertIs(await behavior.mark(), True)
                    async with gate._serial:
                        target = asyncio.create_task(behavior.wire(fixture.path, body=encrypted("target")))
                        await asyncio.sleep(0)
                        self.assertIsNotNone(gate.target)
                        self.assertFalse(gate.target_sent)
                        second = await behavior.wire(fixture.path, body=encrypted("target"))
                        self.assertEqual((second.continue_calls, second.abort_calls), (0, 1))
                        self.assertFalse(gate.closed)
                    self.assertEqual((await target).continue_calls, 1)

                behavior.component_wire = query
                async with gate:
                    await engine.tick()
                    self.assertFalse(gate.closed)
                self.assertEqual(behavior.sent, [DIRECTORY_CONFIG, fixture.path])
                self.assertEqual(engine.ledger.last_attempt("collect")["outcome"], "success")
                self.assertIsNone(fixture.state.blocked())
                rows = engine.ledger.db.execute("SELECT charged,outcome,reason FROM production_requests ORDER BY sequence")
                self.assertEqual([tuple(row) for row in rows], [(1, "finished", None), *([(0, "not_sent", INITIAL_DEFAULT)] * defaults),
                                                               (1, "finished", None), (0, "not_sent", DUPLICATE)])
                events = self.evidence(fixture, "production_explicit_click", "production_target_selected", "production_dataset_request_rejected")
                self.assertEqual([e["stage_sequence"] for e in events], list(range(1, defaults + 4)))
                self.assertEqual([e["event"] for e in events[-3:]],
                                 ["production_explicit_click", "production_target_selected", "production_dataset_request_rejected"])
                self.assertEqual({e["pager_state"]["page"] for e in events}, {1})
                self.assertEqual({e["menu_sha256"] for e in events}, {"a" * 64})
                self.assertEqual(len({e["mount_generation"] for e in events}), 1)
                self.assertEqual([e["explicit_click_stage_sequence"] for e in events], [None] * defaults + [defaults + 1] * 3)
                engine.release()

    async def test_plain_requests_must_have_identical_bodies(self):
        for equal in (True, False):
            with self.subTest(equal=equal), closing(ReviewFixture(self, directory=True, query_hook=True)) as fixture:
                engine, gate, behavior = await self.bind_hook(fixture)

                async def query():
                    self.assertIs(await behavior.mark(), True)
                    async with gate._serial:
                        target = asyncio.create_task(behavior.wire(fixture.path, body={"page": 1}))
                        await asyncio.sleep(0)
                        second = await behavior.wire(fixture.path, body={"page": 1 if equal else 2})
                        self.assertEqual(second.abort_calls, 1)
                    self.assertEqual((await target).continue_calls, int(equal))

                behavior.component_wire = query
                async with gate:
                    await engine.tick()
                self.assertEqual(engine.ledger.last_attempt("collect")["outcome"], "success" if equal else "not_sent")
                rejections = self.evidence(fixture, "production_dataset_request_rejected")
                self.assertEqual([row["reason"] for row in rejections], [DUPLICATE if equal else REQUEST_OUTSIDE_SCOPE])
                engine.release()

    async def test_foreign_path_is_aborted_before_the_target_in_both_directions(self):
        for dataset, target, foreign in (("HL282", FOREIGN, DIRECTORY_TARGET), ("HL283", DIRECTORY_TARGET, FOREIGN)):
            with self.subTest(dataset=dataset), closing(ReviewFixture(self, directory=True, dataset=dataset,
                                                                      target_path=target, query_hook=True)) as fixture:
                engine, gate, behavior = await self.bind_hook(fixture)

                async def prepare():
                    wrong = await behavior.wire(foreign)
                    self.assertEqual((wrong.continue_calls, wrong.abort_calls), (0, 1))

                async def configure():
                    response = Response(payload={"status": 0, "data": []}, hold=True)
                    response.headers = {"content-type": "application/json"}
                    request = Request(fixture.province.origin + DIRECTORY_CONFIG, response=response)
                    request.frame = gate.page
                    route = Route(request, before=lambda: behavior.sent.append(DIRECTORY_CONFIG))
                    config = asyncio.create_task(gate.page.context.handler(route))
                    try:
                        await asyncio.wait_for(route.continued.wait(), 1)
                        self.assertEqual(gate.inflight, 1)
                        await prepare()
                    finally:
                        response.ended.set()
                        await config

                async def query():
                    self.assertIs(await behavior.mark(), True)
                    await prepare()
                    self.assertEqual((await behavior.wire(target)).continue_calls, 1)

                behavior.prepared, behavior.component_wire = configure, query
                async with gate:
                    await engine.tick()
                    self.assertFalse(gate.closed)
                self.assertEqual(behavior.sent, [DIRECTORY_CONFIG, target])
                self.assertEqual(engine.ledger.last_attempt("collect")["outcome"], "success")
                self.assertIsNone(fixture.state.blocked())
                for event in self.evidence(fixture, "business_aborted"):
                    self.assertEqual((event["path"], event["reason"], event["outcome"]), (foreign, FOREIGN_ABORT, "not_sent"))
                rejected = self.evidence(fixture, "production_dataset_request_rejected")
                self.assertEqual([e["operation_phase"] for e in rejected], ["preparation", "call"])
                self.assertTrue(all(e["mount_generation"] for e in rejected))
                engine.release()

    async def test_foreign_path_without_target_cools_only_the_dataset_and_reopens(self):
        for outer_timeout in (False, True):
            with self.subTest(outer_timeout=outer_timeout), closing(ReviewFixture(self, directory=True, query_hook=True)) as fixture:
                next_spec = replace(fixture.spec, id="HL282", path=fixture.spec.path.with_name("HL282.json"),
                                    request={**fixture.spec.request, "path": FOREIGN})
                next_spec.save()
                with closing(Ledger(fixture.database)) as ledger:
                    ledger.extend_scope([fixture.dataset, next_spec.id], [], APPROVAL)
                    ledger.seed(next_spec.id, [fixture.period])
                engine, gate, behavior = await self.bind_hook(fixture)
                gate.navigation_registration = replace(gate.navigation_registration, production_target_start_timeout_seconds=0.025)
                if outer_timeout:
                    gate.timeout = 0.01
                behavior.preparation_path = DIRECTORY_CONFIG
                old_audit = None

                async def query():
                    nonlocal old_audit
                    if old_audit is None:
                        old_audit = behavior.last_prepare["pmosQueryAudit"]
                        self.assertIs(await behavior.mark(), True)
                        await behavior.wire(FOREIGN)
                        if outer_timeout:
                            await asyncio.Future()  # The page call does not return before the outer deadline.
                    else:
                        self.assertIsNone(await behavior.hook("query", PAGER, audit=old_audit))
                        self.assertIs(await behavior.mark(), True)
                        await behavior.wire(FOREIGN)

                behavior.component_wire = query
                async with gate:
                    await asyncio.wait_for(engine.tick(), 2)
                    self.assertTrue(gate.awaiting_target_reopen)
                    late = await behavior.wire(fixture.path)
                    self.assertEqual((late.continue_calls, late.abort_calls), (0, 1))
                    attempt = engine.ledger.last_attempt("collect")
                    self.assertEqual((attempt["dataset"], attempt["outcome"], attempt["reason"]),
                                     (fixture.dataset, "not_sent", TARGET_NOT_SENT))
                    self.assertFalse(engine.ledger.consumed_identity(fixture.identity.key))
                    self.assertEqual(list(engine.dataset_holds()), [fixture.dataset])
                    await asyncio.wait_for(engine.tick(), 2)
                    self.assertFalse(gate.closed)
                self.assertEqual(behavior.sent, [DIRECTORY_CONFIG, DIRECTORY_CONFIG, FOREIGN])
                self.assertEqual(engine.ledger.task(next_spec.id, fixture.period)["status"], "saved")
                self.assertIsNone(fixture.state.blocked())
                engine.release()

    async def test_after_target_send_and_untracked_responses_keep_existing_protections(self):
        for wrong_path in (DIRECTORY_TARGET, FOREIGN):
            with self.subTest(path=wrong_path), closing(ReviewFixture(self, directory=True, query_hook=True)) as fixture:
                engine, gate, behavior = await self.bind_hook(fixture)

                async def query():
                    self.assertIs(await behavior.mark(), True)
                    await behavior.wire(fixture.path)
                    self.assertEqual((await behavior.wire(wrong_path)).abort_calls, 1)

                behavior.component_wire = query
                async with gate:
                    await engine.tick()
                    self.assertEqual(gate.reason, REQUEST_OUTSIDE_SCOPE)
                    self.assertTrue(gate.closed)
                self.assertEqual(behavior.sent, [fixture.path])
                self.assertTrue(engine.ledger.consumed_identity(fixture.identity.key))
                engine.release()

        fixture = ReviewFixture(self, directory=True, query_hook=True)
        engine, gate, behavior = await self.bind_hook(fixture)

        async def untracked():
            await behavior.mark()
            request = Request(fixture.province.origin + FOREIGN, response=Response())
            request.frame = gate.page
            gate.page.context.emit("response", request.answer)

        behavior.component_wire = untracked
        async with gate:
            await engine.tick()
        self.assertEqual(fixture.state.blocked()["reason"], "observation_untracked_business")

    async def test_wrong_frame_and_navigation_invalidate_the_click_authority(self):
        fixture = ReviewFixture(self, directory=True, query_hook=True)
        engine, gate, behavior = await self.bind_hook(fixture)

        async def query():
            other_frame = SimpleNamespace(url=gate.page.url, page=gate.page)
            self.assertIsNone(await behavior.hook("query", PAGER, source={"page": gate.page, "frame": other_frame}))
            self.assertEqual((await behavior.wire(fixture.path)).abort_calls, 1)
            self.assertIs(await behavior.mark(), True)
            async with gate._serial:
                selected = asyncio.create_task(behavior.wire(fixture.path))
                await asyncio.sleep(0)
                self.assertIsNotNone(gate.target)
                gate.page.context.emit("framenavigated", gate.page)
                self.assertIsNone(await behavior.mark())
                self.assertEqual((await selected).abort_calls, 1)

        behavior.component_wire = query
        async with gate:
            await engine.tick()
        self.assertEqual(behavior.sent, [])
        self.assertEqual(engine.ledger.last_attempt("collect")["outcome"], "not_sent")
        self.assertIsNone(fixture.state.blocked())

    async def test_preparation_429_blocks_before_any_click(self):
        fixture = ReviewFixture(self, directory=True, query_hook=True)
        engine, gate, behavior = await self.bind_hook(fixture)
        behavior.preparation_path, behavior.preparation_status = DIRECTORY_CONFIG, 429
        async with gate:
            await engine.tick()
        self.assertEqual(behavior.sent, [DIRECTORY_CONFIG])
        self.assertEqual(self.evidence(fixture, "production_explicit_click"), [])
        self.assertEqual(fixture.state.blocked()["reason"], "observation_http_429")

    async def bind_scoped_list(self, fixture, *, second_period=PERIOD):
        (source, missing, _) = fixture.add_options()
        with closing(Ledger(fixture.database)) as ledger:
            ledger.seed(fixture.dataset, [PERIOD], source[0])
        engine, gate, behavior = await self.bind_hook(fixture)
        native = engine.transport.native
        prepare = native._prepare
        names = [source[1]["option"]]
        behavior.ticket = None
        behavior.reuse = None

        async def prime_or_reuse(args):
            if args["prepareOptionValue"] == names[0]:
                body = {"date": args["preparePeriod"]}
                await behavior.wire(OPTION_LIST, body=body, payload={"status": 0, "data": [{"name": names[0]}]})
                self.assertIsNone(await behavior.hook("remember_list", "0" * 64))
                behavior.ticket = await behavior.hook("remember_list", hashlib.sha256(canonical(names)).hexdigest())
                self.assertIsInstance(behavior.ticket, str)
            else:
                behavior.reuse = await behavior.hook("reuse_list", behavior.ticket)
                # The same deferral applies if a navigator already knows the target was never called.
                raise Fault(OPTION_NOT_LISTED_FAULT, "local", unsent=True)

        async def wrapped_prepare(frame, steps):
            await prepare(frame, steps)
            await prime_or_reuse(behavior.last_prepare)

        async def query():
            args = behavior.last_prepare
            self.assertIs(await behavior.hook("query", None), True)
            await behavior.wire(fixture.path, body={"date": args["preparePeriod"], "option": args["prepareOptionValue"]})

        native._prepare = wrapped_prepare
        behavior.component_wire = query

        def seed_missing():
            engine.ledger.seed(fixture.dataset, [second_period], missing[0])

        return engine, gate, behavior, source[0], missing[0], seed_missing

    async def test_reused_source_is_audited_and_review_can_reopen_only_the_missing_option(self):
        fixture = ReviewFixture(self, periods=[], dataset="HL051", query_hook=True)
        engine, gate, behavior, source, missing, seed_missing = await self.bind_scoped_list(fixture)
        ledger = engine.ledger
        async with gate:
            await engine.tick()
            original = ledger.last_attempt("collect")["id"]
            self.assertEqual(ledger.task(fixture.dataset, PERIOD, source)["status"], "saved")
            seed_missing()
            await engine.tick()
        self.assertIs(behavior.reuse, True)
        self.assertEqual(behavior.sent, [OPTION_LIST, fixture.path])
        attempt = ledger.last_attempt("collect")
        self.assertEqual((attempt["scope"], attempt["outcome"], attempt["reason"]), (missing, "not_sent", OPTION_NOT_LISTED_FAULT))
        self.assertEqual(ledger.task(fixture.dataset, PERIOD, missing)["status"], "deferred")
        self.assertFalse(ledger.consumed_identity(task_identity(fixture.province.id, ACCOUNT, fixture.spec, PERIOD, missing).key))
        receipt, = ledger.db.execute("SELECT * FROM production_option_list_deferrals")
        self.assertEqual((receipt["attempt_id"], receipt["request_run"], receipt["request_sequence"]), (attempt["id"], gate.log.run, 1))
        record, reused = self.evidence(fixture, "production_option_list_source", "production_option_list_reused")
        self.assertEqual((reused["source_attempt_id"], reused["source_run"], reused["source_sequence"]), (original, gate.log.run, 1))
        self.assertEqual((record["mount_generation"], record["response_sha256"]),
                         (reused["mount_generation"], receipt["response_sha256"]))
        engine.release()
        fixture.attempt = attempt["id"]
        journal = fixture.instance / "evidence/production_requests.jsonl"
        evidence = journal.read_text()
        journal.write_text(evidence.replace(f'"source_attempt_id": {original}', '"source_attempt_id": 0'))
        self.assertEqual(fixture.review("retry"), (2, "", "error: review_request_evidence_mismatch\n"))
        journal.write_text(evidence)
        code, output, err = fixture.review("retry")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(output)["reviewed"]["source_attempt_id"], original)
        with closing(Ledger(fixture.database, read_only=True)) as ledger:
            self.assertEqual(ledger.task(fixture.dataset, PERIOD, missing)["status"], "pending")
            self.assertEqual(ledger.task(fixture.dataset, PERIOD, source)["status"], "saved")
            self.assertEqual(ledger.attempts_since_handoff(), 2)

    async def test_no_deferral_for_a_different_day_mount_or_unverified_sha(self):
        for difference in ("date", "mount", "sha"):
            with self.subTest(difference=difference), closing(ReviewFixture(self, periods=[], dataset="HL051", query_hook=True)) as fixture:
                day = "2026-11-19" if difference == "date" else PERIOD
                engine, gate, behavior, _, missing, seed_missing = await self.bind_scoped_list(fixture, second_period=day)
                async with gate:
                    await engine.tick()
                    self.assertIsInstance(behavior.ticket, str)
                    if difference == "mount":
                        behavior.view = "different-mount"
                    if difference == "sha":
                        event, = self.evidence(fixture, "production_option_list_source")
                        gate.log.path.write_text(gate.log.path.read_text().replace(event["response_sha256"], "0" * 64))
                    seed_missing()
                    await engine.tick()
                self.assertIsNone(behavior.reuse)
                self.assertEqual(self.evidence(fixture, "production_option_list_reused"), [])
                self.assertEqual(engine.ledger.task(fixture.dataset, day, missing)["status"], "pending")
                self.assertIsNone(fixture.state.blocked())
                engine.release()
