"""Exercise dual-field backfill, dispatch and dated list receipts through production."""
from contextlib import closing
from copy import deepcopy
from dataclasses import replace
from datetime import date
from itertools import product
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from pmos.browser.option_list_mount import OPTION_LIST_MOUNT_JS
from pmos.engine import task_identity
from pmos.faults import Fault
from pmos.ledger import Ledger
from pmos.province_registry import OPTION_LIST_EMPTY_FAULT, OPTION_NOT_LISTED_FAULT, REQUEST_OUTSIDE_SCOPE, registration

from observation_helpers import Request, Response, Route
from test_production_review import ACCOUNT, PERIOD, PREPARE_SCRIPT, ProductionRouteFixture, ReviewFixture, tree_sha


TYPE_LIST = "/fixture-types"
CORRIDOR_LIST = "/fixture-corridors"
NEXT_DAY = "2026-11-21"
PAGE_CONFIGURATION = "/fixture-report-config"


def native_body(day, data_type=None):
    return {"date": day, "mdate": day, "corridor": None, "dataType": data_type}


class MultiOptionListTests(ProductionRouteFixture):
    def fixture(self, dataset="HL022", *, lists=False, dependent=False, scopes=None, native=False):
        target = ("/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport"
                  + {"HL022": "023", "HL030": "031"}[dataset]) if native else None
        fixture = ReviewFixture(self, periods=[], dataset=dataset, list_mount=True, target_path=target)
        original = fixture.spec.request
        args = original["prepare"][0]["args"]
        del args["dateOptionListPath"]
        args.update(dataset=dataset, periodKind="day", dateLabels=["日期", "日期"], queryText="查询")
        original["match_request_body"] = {"date": "{date}", "mdate": "{date}"}
        if scopes is None:
            scopes = [{"corridor": f"fixture {number:03d}", "dataType": kind}
                      for number, kind in product(range(113), ("type-a", "type-b"))]
        placeholders = {key: "{scope[" + key + "]}" for key in ("corridor", "dataType")}
        prepare = deepcopy(original["prepare"])
        prepare[0]["args"]["prepareChannelScope"] = placeholders
        if lists:
            body = {**original["match_request_body"], "corridor": None, "dataType": None}
            prepare[0]["args"]["dateOptionLists"] = {
                "dataType": {"path": TYPE_LIST, "valueField": "data_type", "matchRequestBody": body},
                "corridor": {"path": CORRIDOR_LIST, "valueField": "corridor", "matchRequestBody": {
                    **body, "dataType": placeholders["dataType"] if dependent else None}},
            }
        fixture.spec = replace(fixture.spec, keep_unscoped_legacy=True, scopes=scopes,
                               source={**fixture.spec.source, "menu_identity_sha256": "a" * 64},
                               period={**fixture.spec.period, "lag_days": 1}, scoped_request={
                                   "prepare": prepare,
                                   "match_request_body": {**original["match_request_body"], **placeholders}})
        fixture.spec.save()
        return fixture

    async def attach(self, fixture):
        engine, gate, behavior = await self.bind(fixture, navigation_probe=False)
        engine.policy = replace(engine.policy, response_interval_seconds=0)
        gate.interval = 0
        behavior.applied_day = None
        behavior.mount = "a" * 32
        behavior.navigate = False
        behavior.mutation = None
        behavior.native_rosters = False
        behavior.leaf = behavior.after_leaf = None
        behavior.selections = 0
        behavior.preparations = []
        behavior.pages = {TYPE_LIST: [{"data_type": "type-a"}, {"data_type": "type-b"}],
                          CORRIDOR_LIST: [{"corridor": "fixture 000"}]}
        page = gate.page
        page.main_frame = page
        page.on, page.remove_listener = page.context.on, page.context.remove_listener
        frame = SimpleNamespace(page=page, url=page.url, frame_element=AsyncMock(),
                                wait_for_function=page.wait_for_function)
        frame.frame_element.return_value.is_visible = AsyncMock(return_value=True)
        page.frames.append(frame)
        behavior.frame = frame
        evaluate = page.evaluate

        async def wire(path, status=200, *, payload=None, body=None, finish_error=None, sender=None):
            if path == fixture.path and payload is None:
                payload = {"status": 0, "data": {"records": [{"value": 3}], "total": 1, "current": None}}
            answer = Response(status=status, payload=payload, error=finish_error)
            answer.headers = {"content-type": "application/json"}
            request = Request(fixture.province.origin + path, response=answer, body=body)
            request.post_data_json = body
            request.frame = frame if sender is None else sender
            route = Route(request, before=lambda: behavior.sent.append(path))
            await page.context.handler(route)
            return route

        behavior.wire = wire

        async def select_frame(request):
            behavior.selections += 1
            behavior.last_request = request
            if behavior.navigate or behavior.leaf:
                async with gate.navigation("leaf", request):
                    if behavior.leaf:
                        await behavior.leaf(request)
            if behavior.after_leaf:
                await behavior.after_leaf()
            return frame

        async def observe(script, args=None):
            if script == OPTION_LIST_MOUNT_JS:
                self.assertEqual(args["selectCount"], 2)
                return {"mount": behavior.mount, "date_matches": behavior.applied_day == args["period"]}
            if script != PREPARE_SCRIPT:
                return await evaluate(script, args)
            behavior.preparations.append(args)
            behavior.applied_day = args["preparePeriod"]
            if behavior.native_rosters:
                period = args["preparePeriod"]
                await behavior.wire(fixture.path + "DataTypeList", body=native_body(period),
                                    payload={"status": 0, "data": behavior.pages[TYPE_LIST]})
                body = native_body(period, args["prepareChannelScope"]["dataType"])
                if behavior.mutation == "type_unbound":
                    body["dataType"] = None
                elif behavior.mutation == "other_type":
                    body["dataType"] = "type-b"
                elif behavior.mutation in ("date", "mdate"):
                    body[behavior.mutation] = NEXT_DAY
                elif behavior.mutation == "missing_date":
                    del body["mdate"]
                await behavior.wire(fixture.path + "CorridorList", body=body, payload={"status": 0, "data": behavior.pages[CORRIDOR_LIST]})
            for item in args.get("dateOptionLists", {}).values():
                path = item["path"]
                if path in behavior.pages:
                    body = dict(item["matchRequestBody"])
                    if behavior.mutation == "wrong_date" and path == TYPE_LIST:
                        body["mdate"] = NEXT_DAY
                    await behavior.wire(path, body=body, payload={"status": 0, "data": behavior.pages[path]},
                                        status=201 if behavior.mutation == "status" and path == TYPE_LIST else 200,
                                        finish_error="incomplete" if behavior.mutation == "incomplete" and path == TYPE_LIST else None)
            if behavior.mutation == "remount_after_response":
                behavior.mount = "b" * 32
            if behavior.error:
                raise RuntimeError(f"Frame.evaluate: Error: {behavior.error}")

        async def target():
            args = behavior.preparations[-1]
            period = args["preparePeriod"]
            body = {"date": period, "mdate": period, **args["prepareChannelScope"]}
            if behavior.mutation in body:
                body[behavior.mutation] += " "
            await behavior.wire(fixture.path, body=body)

        engine.transport.native.select_frame, frame.evaluate = select_frame, observe
        behavior.component_wire = target
        return engine, gate, behavior

    @staticmethod
    def list_events(gate, event="source"):
        return [row for row in map(json.loads, gate.log.path.read_text().splitlines())
                if row["event"] == "production_option_list_" + event]

    @staticmethod
    async def leaf_lists(fixture, behavior, *, day=PERIOD, data_type=None):
        behavior.applied_day = day
        for suffix, path, kind in (("DataTypeList", TYPE_LIST, None), ("CorridorList", CORRIDOR_LIST, data_type)):
            await behavior.wire(fixture.path + suffix, body=native_body(day, kind),
                                payload={"status": 0, "data": behavior.pages[path]})

    async def defer(self, engine, fixture, scope, reason):
        with self.assertRaises(Fault) as raised:
            await engine.collect(fixture.spec, PERIOD, scope)
        self.assertTrue(getattr(raised.exception, "deferred", False), raised.exception.code)
        task = engine.ledger.task(fixture.dataset, PERIOD, scope)
        self.assertEqual((task["status"], task["reason"], task["artifact_sha256"]), ("deferred", reason, None))

    async def test_leaf_empty_list_defers_all_226_scopes_without_more_requests(self):
        for dataset, empty_path in (("HL022", TYPE_LIST), ("HL030", CORRIDOR_LIST)):
            with self.subTest(dataset=dataset), closing(self.fixture(dataset, native=True)) as fixture:
                engine, gate, behavior = await self.attach(fixture)
                ledger = engine.ledger
                behavior.pages[empty_path] = []

                async def leaf(_):
                    await behavior.wire(PAGE_CONFIGURATION)
                    await self.leaf_lists(fixture, behavior)

                behavior.leaf = leaf
                # Even a successful iframe would send more requests if called
                # again, so counting transport selection is part of the check.
                scopes = [scope for scope, _ in fixture.spec.scope_items()]
                for scope in scopes:
                    ledger.seed(fixture.dataset, [PERIOD], scope)
                async with gate:
                    for scope in scopes:
                        await self.defer(engine, fixture, scope, "option_list_empty")
                self.assertEqual(len(scopes), 226)
                self.assertEqual((behavior.selections, behavior.preparations, behavior.sent), (1, [], [
                    PAGE_CONFIGURATION, fixture.path + "DataTypeList", fixture.path + "CorridorList"]))
                self.assertEqual(ledger.attempts_since_handoff(), 3)
                attempts = ledger.db.execute("SELECT * FROM attempts JOIN attempt_identities ON attempt_id=id ORDER BY id").fetchall()
                self.assertEqual({(a["outcome"], a["reason"]) for a in attempts}, {("not_sent", OPTION_LIST_EMPTY_FAULT)})
                self.assertFalse(any(ledger.consumed_identity(a["identity_key"]) for a in attempts))
                sources = self.list_events(gate)
                self.assertEqual(len(sources), 2)
                self.assertEqual({(source["official_attempt_id"], source["option_list_source_stage"], source["request_period"])
                                  for source in sources}, {(attempts[0]["id"], "leaf", PERIOD)})
                empty, = (source for source in sources if source.get("option_list_empty"))
                digest = empty["response_sha256"]
                self.assertEqual({r[0] for r in ledger.db.execute("SELECT response_sha256 FROM production_option_list_deferrals")},
                                 {digest})
                self.assertEqual(ledger.db.execute("SELECT COUNT(*) FROM production_option_list_deferral_sources").fetchone()[0], 452)
                self.assertEqual(len(self.list_events(gate, "reused")), 450)
                self.assertEqual(ledger.reopen_deferred(fixture.clock + 86400), 0)
                self.assertEqual(engine.dataset_holds(), {})
                self.assertIsNone(engine.state.blocked())
                source_wire, = ledger.db.execute("SELECT path FROM production_requests WHERE run=? AND sequence=?",
                                                 (empty["run"], empty["sequence"]))
                self.assertEqual(source_wire[0], empty["path"])
                engine.release()

                fixture.attempt = attempts[-1]["id"]
                log = gate.log.path.read_text()
                events = list(map(json.loads, log.splitlines()))
                for event in events:
                    if event["event"] == "business_request" and event["sequence"] == empty["sequence"]:
                        event["navigation_stage"] = "entry"
                gate.log.path.write_text("".join(json.dumps(event) + "\n" for event in events))
                self.assertEqual(fixture.review("retry")[2], "error: review_request_evidence_mismatch\n")
                gate.log.path.write_text(log)
                code, output, error = fixture.review("retry")
                self.assertEqual((code, error), (0, ""))
                reviewed = json.loads(output)["reviewed"]
                self.assertEqual((reviewed["reason"], reviewed["response_sha256"]), ("option_list_empty", digest))
                self.assertEqual({proof["source_attempt_id"] for proof in reviewed["list_sources"].values()}, {attempts[0]["id"]})
                with closing(Ledger(fixture.database, read_only=True)) as reopened:
                    self.assertEqual(reopened.task(fixture.dataset, PERIOD, scopes[-1])["status"], "pending")
                    self.assertEqual(reopened.task(fixture.dataset, PERIOD, scopes[0])["status"], "deferred")

    async def test_wrong_leaf_date_needs_fresh_lists_after_preparation(self):
        for reload_lists in (False, True):
            with self.subTest(reload_lists=reload_lists), closing(self.fixture(native=True)) as fixture:
                engine, gate, behavior = await self.attach(fixture)
                scope, _ = fixture.spec.scope_items()[0]

                async def leaf(_):
                    behavior.applied_day = NEXT_DAY
                    for suffix, date_field in (("DataTypeList", "date"), ("CorridorList", "mdate")):
                        body = {**native_body(PERIOD), date_field: NEXT_DAY}
                        await behavior.wire(fixture.path + suffix, body=body, payload={"status": 0, "data": []})

                behavior.leaf, behavior.native_rosters = leaf, reload_lists
                behavior.pages[TYPE_LIST] = []
                behavior.error = OPTION_LIST_EMPTY_FAULT
                engine.ledger.seed(fixture.dataset, [PERIOD], scope)
                async with gate:
                    await engine.tick()
                task = engine.ledger.task(fixture.dataset, PERIOD, scope)
                self.assertEqual((task["status"], task["reason"]), ("deferred", "option_list_empty") if reload_lists else ("pending", None))
                self.assertEqual(len(behavior.preparations), 1)
                self.assertEqual(len(self.list_events(gate)), 2 if reload_lists else 0)
                for entry in map(json.loads, gate.log.path.read_text().splitlines()):
                    if entry["event"] == "business_request" and entry.get("navigation_stage") == "leaf":
                        self.assertNotIn("option_list_period", entry)
                engine.release()

    async def test_nonempty_leaf_lists_defer_absent_choice_and_send_listed_target(self):
        scopes = [{"corridor": name, "dataType": kind} for name, kind in (
            ("fixture 001", "type-a"), ("fixture 002", "type-b"), ("fixture 000", "type-b"))]
        with closing(self.fixture(native=True, scopes=scopes)) as fixture:
            engine, gate, behavior = await self.attach(fixture)
            absent, also_absent, present = (scope for scope, _ in fixture.spec.scope_items())

            async def leaf(_):
                await self.leaf_lists(fixture, behavior)

            behavior.leaf = leaf
            for scope in (absent, also_absent, present):
                engine.ledger.seed(fixture.dataset, [PERIOD], scope)
            async with gate:
                await self.defer(engine, fixture, absent, "option_not_listed")
                await self.defer(engine, fixture, also_absent, "option_not_listed")
                self.assertEqual(behavior.selections, 1)
                behavior.leaf, behavior.error = None, None
                await engine.collect(fixture.spec, PERIOD, present)
            self.assertEqual(behavior.sent, [fixture.path + "DataTypeList", fixture.path + "CorridorList", fixture.path])
            self.assertEqual(behavior.selections, 2)
            self.assertEqual(len(behavior.preparations), 1)
            self.assertEqual(engine.ledger.task(fixture.dataset, PERIOD, present)["status"], "saved")
            self.assertEqual(len(self.list_events(gate)), 2)
            engine.release()

    async def test_leaf_list_needs_bound_date_same_frame_and_settled_success(self):
        for change in ("visible_date", "different_frame", "framenavigated", "framedetached", "main_document",
                       "incomplete", "http_status", "business_status", "missing_list", "late_wrong_date"):
            with self.subTest(change=change), closing(self.fixture(native=True)) as fixture:
                engine, gate, behavior = await self.attach(fixture)
                scope, _ = fixture.spec.scope_items()[0]
                engine.ledger.seed(fixture.dataset, [PERIOD], scope)
                behavior.error = OPTION_LIST_EMPTY_FAULT

                async def leaf(_):
                    behavior.applied_day = NEXT_DAY if change == "visible_date" else PERIOD
                    await behavior.wire(fixture.path + "DataTypeList", body=native_body(PERIOD),
                                        payload={"status": 0, "data": []})
                    if change == "missing_list":
                        return
                    sender = (SimpleNamespace(page=gate.page, url=behavior.frame.url)
                              if change == "different_frame" else behavior.frame)
                    await behavior.wire(fixture.path + "CorridorList", body=native_body(PERIOD), sender=sender,
                                        payload={"status": 5000 if change == "business_status" else 0, "data": []},
                                        status=201 if change == "http_status" else 200,
                                        finish_error="incomplete" if change == "incomplete" else None)
                    if change in ("framenavigated", "framedetached", "main_document"):
                        event = "framedetached" if change == "framedetached" else "framenavigated"
                        gate.page.context.emit(event, gate.page if change == "main_document" else behavior.frame)

                async def after_leaf():
                    if change == "late_wrong_date":
                        await behavior.wire(fixture.path + "CorridorList", body=native_body(NEXT_DAY),
                                            payload={"status": 0, "data": []})

                behavior.leaf, behavior.after_leaf = leaf, after_leaf
                async with gate:
                    await engine.tick()
                self.assertEqual(engine.ledger.task(fixture.dataset, PERIOD, scope)["status"], "pending")
                self.assertFalse(engine.ledger._table_exists("production_option_list_deferral_sources"))
                self.assertEqual((engine.state.blocked() or {}).get("reason"),
                                 "observation_unknown_request" if change == "incomplete" else None)
                self.assertNotIn(fixture.path, behavior.sent)
                engine.release()

    async def test_latest_leaf_request_replaces_prior_list_before_binding(self):
        for replacement_empty in (False, True):
            with self.subTest(replacement_empty=replacement_empty), closing(self.fixture(native=True)) as fixture:
                engine, gate, behavior = await self.attach(fixture)
                scope, _ = fixture.spec.scope_items()[0]
                engine.ledger.seed(fixture.dataset, [PERIOD], scope)
                behavior.error = None if not replacement_empty else OPTION_LIST_EMPTY_FAULT

                async def leaf(_):
                    behavior.pages[CORRIDOR_LIST] = [{"corridor": "fixture 000"}] if replacement_empty else []
                    await self.leaf_lists(fixture, behavior)
                    rows = [] if replacement_empty else [{"corridor": "fixture 000"}]
                    await behavior.wire(fixture.path + "CorridorList", body=native_body(PERIOD),
                                        payload={"status": 0, "data": rows})

                behavior.leaf = leaf
                async with gate:
                    await engine.tick()
                self.assertEqual(engine.ledger.task(fixture.dataset, PERIOD, scope)["status"],
                                 "deferred" if replacement_empty else "saved")
                corridor, = [e for e in self.list_events(gate) if e["path"] == fixture.path + "CorridorList"]
                self.assertEqual(corridor["sequence"], 3)
                self.assertEqual(corridor.get("option_list_empty", False), replacement_empty)
                engine.release()

    async def test_reuse_stops_after_mount_or_list_changes(self):
        for changed in ("mount", "frame", "hidden", "day", "new_list", "lost_body"):
            with self.subTest(changed=changed), closing(self.fixture(native=True)) as fixture:
                engine, gate, behavior = await self.attach(fixture)
                first, second = [scope for scope, _ in fixture.spec.scope_items()][:2]
                ledger = engine.ledger
                for scope in (first, second):
                    ledger.seed(fixture.dataset, [PERIOD], scope)
                behavior.pages[CORRIDOR_LIST] = []

                async def leaf(_):
                    await self.leaf_lists(fixture, behavior)

                behavior.leaf = leaf
                async with gate:
                    await self.defer(engine, fixture, first, "option_list_empty")
                    behavior.leaf = None
                    behavior.error = OPTION_LIST_EMPTY_FAULT
                    if changed == "mount":
                        behavior.mount = "b" * 32
                    elif changed == "frame":
                        gate.page.context.emit("framenavigated", behavior.frame)
                    elif changed == "hidden":
                        behavior.frame.frame_element.return_value.is_visible.return_value = False
                    elif changed == "day":
                        behavior.applied_day = NEXT_DAY
                    elif changed == "new_list":
                        # An idle request is refused; its arrival still
                        # supersedes the previous path's proof.
                        await behavior.wire(fixture.path + "CorridorList", body=native_body(PERIOD))
                    elif changed == "lost_body":
                        empty, = (source for source in self.list_events(gate) if source.get("option_list_empty"))
                        (fixture.instance / "evidence" / empty["response_sha256"]).unlink()
                    with self.assertRaises(Fault) as raised:
                        await engine.collect(fixture.spec, PERIOD, second)
                    self.assertFalse(getattr(raised.exception, "deferred", False))
                self.assertEqual((behavior.selections, len(behavior.preparations)), (2, 1))
                self.assertEqual(ledger.task(fixture.dataset, PERIOD, second)["status"], "pending")
                self.assertEqual(self.list_events(gate, "reused"), [])
                engine.release()

    async def test_backfill_dry_run_accepts_226_scopes_per_day_for_each_channel_table(self):
        for dataset in ("HL022", "HL030"):
            with self.subTest(dataset=dataset), closing(self.fixture(dataset, native=True)) as fixture:
                before = tree_sha(fixture.instance)
                with patch("pmos.periods.today", return_value=date(2026, 11, 26)):
                    options = ("backfill-scopes", "--datasets", dataset, "--dry-run")
                    code, output, error = fixture.invoke(*options)
                    self.assertEqual((code, error), (0, ""))
                    plan = json.loads(output)["datasets"][dataset]
                    self.assertEqual((plan["new_scopes"], plan["periods"], plan["new_tasks"]), (226, 329, 74354))
                    self.assertEqual(tree_sha(fixture.instance), before)
                    fixture.spec.scoped_request["match_request_body"].pop("dataType")
                    fixture.spec.save()
                    self.assertEqual(fixture.invoke(*options)[2], f"error: scope_backfill_option_binding_required:{dataset}\n")
        self.assertFalse(registration("jilin").production_multi_field_options)

    async def test_native_channel_list_requires_two_dates_and_accepts_null_or_matching_type(self):
        for dataset, mutation in (("HL022", None), ("HL030", "type_unbound"), ("HL030", "other_type"),
                                  ("HL022", "date"), ("HL030", "mdate"), ("HL022", "missing_date")):
            with self.subTest(dataset=dataset, mutation=mutation), closing(self.fixture(dataset, native=True, scopes=[
                    {"corridor": "fixture 001", "dataType": "type-a"}])) as fixture:
                engine, gate, behavior = await self.attach(fixture)
                scope, _ = fixture.spec.scope_items()[0]
                engine.ledger.seed(fixture.dataset, [PERIOD], scope)
                behavior.error, behavior.mutation = OPTION_NOT_LISTED_FAULT, mutation
                behavior.native_rosters = True
                async with gate:
                    await engine.tick()
                task = engine.ledger.task(fixture.dataset, PERIOD, scope)
                self.assertEqual((task["status"], task["reason"]),
                                 ("deferred", "option_not_listed") if mutation in (None, "type_unbound") else ("pending", None))
                self.assertEqual(behavior.sent, [fixture.path + "DataTypeList", fixture.path + "CorridorList"])
                engine.release()

    async def test_wire_matches_both_scope_fields_and_both_dates(self):
        for changed in (None, "corridor", "dataType", "mdate"):
            with self.subTest(changed=changed), closing(self.fixture()) as fixture:
                engine, gate, behavior = await self.attach(fixture)
                scope, values = fixture.spec.scope_items()[1]
                engine.ledger.seed(fixture.dataset, [PERIOD], scope)
                behavior.error, behavior.mutation = None, changed
                async with gate:
                    await engine.tick()
                expected = {"date": PERIOD, "mdate": PERIOD, **values}
                self.assertEqual(behavior.last_request["match_request_body"], expected)
                self.assertEqual(behavior.preparations[0]["prepareChannelScope"], values)
                attempt = engine.ledger.last_attempt("collect")
                self.assertEqual((attempt["outcome"], attempt["reason"], behavior.sent),
                                 ("success", None, [fixture.path]) if changed is None
                                 else ("not_sent", REQUEST_OUTSIDE_SCOPE, []))
                engine.release()

    async def test_missing_combinations_reuse_two_receipts_and_review_checks_both(self):
        fixture = self.fixture(lists=True, scopes=[{"corridor": name, "dataType": "type-a"}
            for name in ("fixture 000", "fixture 001", "fixture 002")])
        engine, gate, behavior = await self.attach(fixture)
        present, absent, also_absent = (key for key, _ in fixture.spec.scope_items())
        ledger = engine.ledger
        for key in (absent, present, also_absent):
            ledger.seed(fixture.dataset, [PERIOD], key)
        async with gate:
            # Prove the lists during a successful query, then use them on two
            # other choices without rerunning the native preparation.
            behavior.error = None
            await engine.collect(fixture.spec, PERIOD, present)
            behavior.error = OPTION_NOT_LISTED_FAULT
            behavior.pages = {}
            for key in (absent, also_absent):
                with self.assertRaises(Fault) as fault:
                    await engine.collect(fixture.spec, PERIOD, key)
                self.assertTrue(fault.exception.deferred)
        first, second, third = ledger.db.execute("SELECT * FROM attempts ORDER BY id").fetchall()
        self.assertEqual((len(behavior.preparations), behavior.sent), (1, [TYPE_LIST, CORRIDOR_LIST, fixture.path]))
        self.assertEqual(ledger.task(fixture.dataset, PERIOD, present)["status"], "saved")
        for key in (absent, also_absent):
            task = ledger.task(fixture.dataset, PERIOD, key)
            self.assertEqual((task["status"], task["reason"]), ("deferred", "option_not_listed"))
            self.assertFalse(ledger.consumed_identity(task_identity(fixture.province.id, ACCOUNT, fixture.spec, PERIOD, key).key))
        rows = ledger.db.execute("SELECT * FROM production_option_list_deferral_sources WHERE attempt_id=?", (second["id"],)).fetchall()
        self.assertEqual({row["scope_field"] for row in rows}, {"corridor", "dataType"})
        self.assertEqual(len({row["mount_generation"] for row in rows}), 1)
        self.assertEqual(ledger.attempts_since_handoff(), 3)
        self.assertEqual(engine.dataset_holds(), {})
        self.assertIsNone(engine.state.blocked())
        engine.release()
        fixture.attempt = second["id"]
        raw = fixture.instance / "evidence" / next(row["response_sha256"] for row in rows if row["scope_field"] == "dataType")
        body = raw.read_bytes()
        raw.write_bytes(body + b"\n")
        self.assertEqual(fixture.review("retry")[2], "error: review_request_evidence_mismatch\n")
        raw.write_bytes(body)
        code, output, error = fixture.review("retry")
        self.assertEqual((code, error), (0, ""))
        sources = json.loads(output)["reviewed"]["list_sources"]
        self.assertEqual({field: proof["source_attempt_id"] for field, proof in sources.items()},
                         {"corridor": first["id"], "dataType": first["id"]})
        with closing(Ledger(fixture.database, read_only=True)) as reopened:
            self.assertEqual(reopened.task(fixture.dataset, PERIOD, second["scope"])["status"], "pending")
            self.assertEqual(reopened.task(fixture.dataset, PERIOD, third["scope"])["status"], "deferred")

    async def test_date_mount_and_requested_type_limit_reuse(self):
        for change in ("day", "mount", "navigation", "type"):
            with self.subTest(change=change), closing(self.fixture(lists=True, dependent=True, scopes=[
                    {"corridor": "fixture 001", "dataType": "type-a"},
                    {"corridor": "fixture 002", "dataType": "type-" + ("b" if change == "type" else "a")},
            ])) as fixture:
                engine, gate, behavior = await self.attach(fixture)
                first, second = (key for key, _ in fixture.spec.scope_items())
                next_day = NEXT_DAY if change == "day" else PERIOD
                engine.ledger.seed(fixture.dataset, [PERIOD], first)
                engine.ledger.seed(fixture.dataset, [next_day], second)
                behavior.error = OPTION_NOT_LISTED_FAULT
                async with gate:
                    with self.assertRaises(Fault) as fault:
                        await engine.collect(fixture.spec, PERIOD, first)
                    self.assertTrue(fault.exception.deferred)
                    attempt = engine.ledger.last_attempt("collect")["id"]
                    if change == "mount":
                        behavior.mount = "b" * 32
                    elif change == "navigation":
                        behavior.navigate = True
                    elif change == "type":
                        del behavior.pages[TYPE_LIST]  # Its independent dated response can still be used.
                    with self.assertRaises(Fault) as fault:
                        await engine.collect(fixture.spec, next_day, second)
                    self.assertTrue(fault.exception.deferred)
                self.assertEqual(len(behavior.preparations), 2)
                events = [entry for entry in map(json.loads, gate.log.path.read_text().splitlines())
                          if entry["event"] == "production_option_list_reused"]
                self.assertEqual([(entry["path"], entry["source_attempt_id"]) for entry in events],
                                 [(TYPE_LIST, attempt)] if change == "type" else [])
                engine.release()

    async def test_incomplete_wrong_dated_or_remounted_lists_do_not_prove_absence(self):
        for changed in ("missing", "wrong_date", "status", "incomplete", "remount_after_response", "present"):
            with self.subTest(changed=changed), closing(self.fixture(lists=True, scopes=[
                    {"corridor": "fixture 001", "dataType": "type-a"}])) as fixture:
                engine, gate, behavior = await self.attach(fixture)
                scope, _ = fixture.spec.scope_items()[0]
                engine.ledger.seed(fixture.dataset, [PERIOD], scope)
                behavior.error, behavior.mutation = OPTION_NOT_LISTED_FAULT, changed
                if changed == "missing":
                    del behavior.pages[TYPE_LIST]
                elif changed == "present":
                    behavior.pages[CORRIDOR_LIST] = [{"corridor": "fixture 001"}]
                async with gate:
                    await engine.tick()
                self.assertEqual(engine.ledger.task(fixture.dataset, PERIOD, scope)["status"], "pending")
                self.assertFalse(engine.ledger._table_exists("production_option_list_deferral_sources"))
                self.assertEqual((engine.state.blocked() or {}).get("reason"),
                                 "observation_unknown_request" if changed == "incomplete" else None)
                engine.release()
