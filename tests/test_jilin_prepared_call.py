"""Exercise the real component transport and gate using synthetic pages only."""
import asyncio
from contextlib import closing
import fcntl
import hashlib
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from pmos import periods, production
from pmos.browser import ui
from pmos.browser.jilin_navigation import (
    FILTER_EMPTY_VIEW_JS, JilinNavigation, MENU_DIAGNOSTIC_JS, MENU_JS, MENU_LEAF_NOT_LOADED, PAGE_PERIOD_REVIEW,
    PORTAL, VIEW_JS,
)
from pmos.browser.sampling import ComponentSampler, SampleGate, _matches
from pmos.browser.transport import _CHECK_JS, _COMPONENT_JS
from pmos.contracts import TaskIdentity
from pmos.engine import Engine, collection_page_scope
from pmos.faults import Fault
from pmos.ledger import Ledger
from pmos.production_accounting import ProductionLog, initialize_accounting
from pmos.production_jilin_filter_coverage import (
    APPROVAL, admit_filter_proofs, coverage_status, evidence_directory, proof_scope, replay_witness, schedule_survey,
)
from pmos.production_jilin_filter_trial import (
    TRIALS, _reviewed_fixed_member_inventory, _reviewed_member_option, _reviewed_member_preflight, _trial_id,
    pending_task, schedule_inventory, schedule_trial,
)
from pmos.spec import DatasetSpec
from pmos.state import StateStore
from observation_helpers import Page, Request, Response, Route
from sampling_helpers import DECODER, fake_guard, profile
from test_production import ACCOUNT, approve, sample, set_production


JILIN = Path(__file__).resolve().parents[1] / "provinces/jilin"
ORIGIN = "https://example.invalid"
PATH = "/synthetic-dataset"
OTHER_PATH = "/another-synthetic-dataset"
REPORT_ROUTE = "/pxf-newSpottrade-out/fixture-report"
REPORT_FRAME = "/pxf-newSpottrade-out/#" + REPORT_ROUTE


class MonthWireTests(unittest.TestCase):
    def test_jl295_requires_the_requested_month_in_a_native_string(self):
        frame = Page()
        match = {"method": "POST", "path": PATH, "_jilin_native_report_month": "2026-10"}
        for month, accepted in (("202610", True), ("2026-10", True), ("202611", False),
                                (202610, False), ("2026-10-01", False), (None, False)):
            with self.subTest(month=month):
                fields = {"month": month} if month is not None else {}
                request = Request(ORIGIN + PATH, body=fields, method="POST")
                request.post_data_json = fields
                self.assertIs(_matches(request, frame, frame, match), accepted)


class PreparedPage(Page):
    """Stand in for the Vue fixture at the evaluate/route boundary."""

    def __init__(self, script, *, formal_date, prepare_date=None):
        super().__init__()
        self.page = self
        self.script = script
        self.formal_date = formal_date
        self.prepare_date = prepare_date
        self.prepared = None
        self.calls = []
        self.routes = []

    async def _emit(self, date):
        request = Request(ORIGIN + PATH, body={"date": date})
        request.frame = self
        request.post_data_json = json.loads(request.post_data)
        request.answer.headers = {"content-type": "application/json"}
        route = Route(request)
        self.routes.append(route)
        await self.context.handler(route)

    async def evaluate(self, script, argument=None):
        if script == self.script:
            if self.prepare_date is not None:
                await self._emit(self.prepare_date)
            self.prepared = argument
            return True
        if script == _CHECK_JS:
            return self.prepared is not None
        if script == _COMPONENT_JS:
            self.calls.append(argument)
            await self._emit(self.formal_date)
            return True
        raise AssertionError("unrecognized fixture script")

    async def wait_for_function(self, script, *, timeout):
        if script != ui._BUSY_JS:
            raise AssertionError("unrecognized fixture wait")
        return SimpleNamespace(dispose=AsyncMock())


class JilinPreparedCallTests(unittest.IsolatedAsyncioTestCase):
    async def invoke(self, dataset, period, **page_options):
        spec = DatasetSpec.load(JILIN / f"datasets/{dataset}.json")
        # Render the real spec to test its prep and formal date together, then
        # substitute a synthetic frame and path; the fixture never opens a site.
        request = {**spec.build(period), "frame": "/#/home", "path": PATH}
        script = (JILIN / "scripts/jilin_bind_query.js").read_text(encoding="utf-8")
        page = PreparedPage(script, **page_options)
        province = SimpleNamespace(origin=ORIGIN, policy=SimpleNamespace(request_timeout_seconds=1),
                                   scripts=lambda: {"jilin_bind_query": script})
        with tempfile.TemporaryDirectory() as directory:
            gate = SampleGate(page, ORIGIN, directory, max_business_requests=2, dataset_paths={PATH})
            transport = ComponentSampler(page, province, gate)
            transport.select_frame = AsyncMock(return_value=page)
            async with gate:
                gate.begin_operation(request)
                await transport.invoke(request)
            evidence = [json.loads(line) for line in (Path(directory) / "evidence/observe.jsonl").read_text().splitlines()]
            events = [item for item in evidence if item["event"].startswith("business_")]
        return page, gate, events

    async def test_silent_prepare_then_one_matching_formal_day_or_month_request(self):
        for dataset, period, wire_date in (("JL237", "2026-02-12", "2026-02-12"),
                                           ("JL275", "2026-02-12", "2026-02-12"),
                                           ("JL263", "2026-02", "202602")):
            with self.subTest(dataset=dataset):
                page, gate, events = await self.invoke(dataset, period, formal_date=wire_date)
                self.assertEqual(page.prepared["preparePeriod"], period)
                self.assertEqual(page.prepared["preparePageSize"], 200)
                self.assertEqual([call["args"] for call in page.calls], [[period, 1, 200]])
                self.assertEqual([(route.continue_calls, route.abort_calls) for route in page.routes], [(1, 0)])
                self.assertTrue(gate.target_sent)
                self.assertIsNone(gate.reason)
                self.assertEqual(gate.reply.status, 200)
                self.assertEqual([item["event"] for item in events], ["business_request", "business_response"])
                self.assertEqual(events[-1]["outcome"], "finished")

    async def test_prepare_cannot_forward_a_dataset_request_even_if_its_date_matches(self):
        page, gate, events = await self.invoke("JL275", "2026-02-12", formal_date="2026-02-12",
                                               prepare_date="2026-02-12")
        self.assertEqual(page.calls, [])
        self.assertIsNone(gate.operation)
        self.assert_not_sent(page, gate, events, "sampling_data_before_call")

    async def test_formal_request_with_wrong_month_is_stopped_before_forwarding(self):
        page, gate, events = await self.invoke("JL263", "2026-02", formal_date="202603")
        self.assertEqual(len(page.calls), 1)
        self.assertIsNotNone(gate.operation)
        self.assert_not_sent(page, gate, events, "sampling_request_outside_scope")

    def assert_not_sent(self, page, gate, events, reason):
        self.assertEqual([(route.continue_calls, route.abort_calls) for route in page.routes], [(0, 1)])
        self.assertFalse(gate.target_sent)
        self.assertIsNone(gate.reply)
        self.assertEqual(gate.reason, reason)
        self.assertEqual([(item["event"], item["outcome"], item["reason"]) for item in events],
                         [("business_aborted", "not_sent", reason)])


class PagerShell(Page):
    def __init__(self):
        super().__init__()
        self.url = ORIGIN + PORTAL
        self.main_frame = self
        self.menu_reads = 0
        self.report_to_mount = None

    async def evaluate(self, script, argument=None):
        if script == MENU_JS:
            self.menu_reads += 1
            if argument["action"] == "prepare-click":
                return {"count": 1, "id": "fixture-report", "prepared": True}
            if argument["action"] == "click-only" and self.report_to_mount is not None:
                self.frames.append(self.report_to_mount)
                self.report_to_mount = None
                return {"count": 1, "id": "fixture-report", "clicked": True}
            return {"count": 1, "id": "fixture-report", "selected": self.report_to_mount is None}
        return await super().evaluate(script, argument)

    def is_closed(self):
        return False

    def is_detached(self):
        return False


class PagerReport(PreparedPage):
    def __init__(self, shell, script, ledger, period, *, total=23, wrong_date_page=None, status=200, race=False,
                 delayed_default=None, resume_refusal=None, resume_size=None, resume_page_failure=None, duplicates=False):
        super().__init__(script, formal_date=period)
        self.page = shell
        self.context = shell.context
        self.url = ORIGIN + REPORT_FRAME
        shell.frames.append(self)
        self.ledger, self.wrong_date_page, self.status, self.race = ledger, wrong_date_page, status, race
        self.total = total
        self.duplicates = duplicates
        self.delayed_default = delayed_default
        self.charged_before_send = []
        self.rendered_views = 0
        self.preparations = []
        self.displayed_period = period
        self.displayed_size = 10
        self.resume_refusal = resume_refusal
        self.resume_size = resume_size
        self.size_loading = False
        self.resume_page_failure = resume_page_failure

    async def frame_element(self):
        return self

    def is_detached(self):
        return False

    async def emit_default(self, *, path=PATH, frame=None):
        request = Request(ORIGIN + path, body={"date": self.formal_date, "page": 1, "size": 10})
        request.post_data_json = json.loads(request.post_data)
        request.frame = self if frame is None else frame
        route = Route(request)
        self.routes.append(route)
        await self.context.handler(route)

    async def emit_page(self, mode, period, page, size):
        self.calls.append((mode, period, page, size))
        if page == 2 and self.resume_page_failure == "no_request":
            return True
        status = self.status if page == 2 else 200
        total = self.total
        count = min(size, max(0, total - (page - 1) * size))
        first = 0 if self.duplicates else (page - 1) * size
        values = list(range(first, first + count))
        if self.duplicates and page == 2 and count > 1:
            values[-1] = values[0]
        choice = getattr(self, "filter_choice", None)
        if choice is not None:
            values = [] if getattr(self, "empty_options", False) else [choice]
            total = len(values)
        response = Response(status=status, payload={"status": 0, "data": {
            "records": [{"value": value} for value in values], "total": total, "current": page, "size": size}})
        response.headers = {"content-type": "application/json"}
        date = "2026-02-13" if page == self.wrong_date_page else period
        body = {"date": date, "page": page, "size": size}
        if choice is not None:
            body["kind"] = choice
        elif getattr(self, "blank_default", False):
            body["kind"] = ""
        if (group := getattr(self, "filter_group", None)) is not None:
            body["group"] = group
        request = Request(ORIGIN + PATH, body=body, response=response)
        request.post_data_json = json.loads(request.post_data)
        request.frame = self

        def admitted():
            row = self.ledger.db.execute("SELECT charged,outcome FROM production_requests WHERE path=? AND outcome='pending'",
                                         (PATH,)).fetchone()
            self.charged_before_send.append(tuple(row) if row else None)

        route = Route(request, before=admitted)
        self.routes.append(route)
        if self.race and page == 1:
            # The route handler durably completes while evaluate is still pending.
            task = asyncio.create_task(self.context.handler(route))
            await asyncio.shield(task)
            await asyncio.Event().wait()
        else:
            await self.context.handler(route)
        return True

    async def evaluate(self, script, argument=None):
        if script == VIEW_JS:
            if argument["action"] == "size" and self.resume_size:
                if self.resume_size == "refused":
                    return False
                await self.emit_default()
                self.displayed_size = argument["desired"]["size"]
                self.size_loading = True
                return True
            if argument["action"] not in ("read", "inspect"):
                raise AssertionError("date recovery must use the same binder as page one")
            self.rendered_views += 1
            if self.size_loading:
                return None
            return {"generation": 1, "period": self.displayed_period, "pageSize": self.displayed_size, "fingerprint": 1}
        if script == self.script:
            if current := argument.get("paginationNext"):
                self.assert_continuation(current)
                if self.displayed_period != current["period"] or self.displayed_size != current["size"]:
                    return False
                return await self.emit_page("next", current["period"], current["page"], current["size"])
            self.preparations.append(argument)
            if self.delayed_default is not None:
                await self.delayed_default(self)
            if self.displayed_period != argument["preparePeriod"]:
                if self.resume_refusal:
                    raise RuntimeError(f"Frame.evaluate: Error: {self.resume_refusal}")
                # Model the report triggering a default page-one request on date
                # change. The production gate must abort it before dispatch.
                await self.emit_default()
                self.displayed_period = argument["preparePeriod"]
            if self.resume_page_failure and argument["paginationSession"]["page"] > 1:
                if self.resume_page_failure == "timeout":
                    await asyncio.Event().wait()
                    raise AssertionError("the overall preparation timeout did not cancel this call")
                raise RuntimeError(f"Frame.evaluate: Error: {self.resume_page_failure}")
        if script == _COMPONENT_JS:
            if argument["args"][0] != self.displayed_period:
                raise AssertionError("formal page attempted before the date was restored")
            return await self.emit_page("prepare", *argument["args"])
        if "PMOS_OBSERVE_SIGNALS" in script:
            return await Page.evaluate(self, script, argument)
        return await super().evaluate(script, argument)

    def assert_continuation(self, current):
        previous = self.preparations[-1]["paginationSession"]
        if current["token"] != previous["token"] or current["page"] != self.calls[-1][2] + 1:
            raise AssertionError("fixture did not get an adjacent page in the retained view")


class JilinContinuedCallTests(unittest.IsolatedAsyncioTestCase):
    def configure_pager(self, province):
        spec = province.datasets()["outside"]
        spec.status = "enabled"
        spec.source["menu_path"] = ["信息披露", "合成报表"]
        spec.request.update(path=PATH, frame=REPORT_FRAME, component="*", call="__pmosJilinQuery",
                            args=["{date}", 1, 10], match={"__pmosJilinDataset": spec.id},
                            match_request_body={"date": "{date}"},
                            prepare=[{"script": "jilin_bind_query", "args": {"dataset": spec.id,
                                      "route": REPORT_ROUTE, "component": None,
                                      "periodKind": "day", "dateInputCount": 1, "dateLabels": ["选择日期"],
                                      "preparePeriod": "{date}", "preparePageSize": 10}}])
        spec.request["pagination"]["page_size"] = 10
        spec.save()
        script_path = province.directory / "scripts/jilin_bind_query.js"
        script_path.parent.mkdir()
        script_path.write_text("args => true")
        return spec, script_path.read_text()

    async def collect(self, *, total=23, wrong_date_page=None, status=200, race=False, delayed_default=None,
                      resume_on=None, resume_refusal=None, resume_size=None, resume_page_failure=None,
                      before_page_two=None, tick_page_two=False, missing_leaf=False, duplicates=False, survey=False,
                      proof=False, proof_reinventory=False, proof_branches=False, proof_empty_options=False,
                      inventory_has_filter=None, proof_blank_default=False, inventory_late_default=False):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        province, plan = profile(root, pages=(1,))
        self.assertTrue((await sample(province, plan, root))["completed_all"])
        set_production(province)
        spec, script = self.configure_pager(province)
        period = "2026-02-12"
        if proof:
            binding = {"filter_1": "group", "filter_2": "kind"} if proof_branches else {"filter_1": "kind"}
            mode = "blank" if proof_blank_default else "absent"
            spec.source.update({"native_filter_default_" + mode: True}, native_filter_request_binding=binding,
                               decoder_contract={"kind": "json", "shape": "mybatis_page"})
            spec.save()

        with patch.dict(os.environ, PMOS_DATA=str(root / "production")):
            approve(province, root, 10, datasets="fixture,outside", trial_date=period)
            engine = production.ProductionEngine(province, ACCOUNT, DECODER)
            self.addCleanup(engine.release)
            engine.acquire()
            engine.seed()
            shell = PagerShell()
            report = PagerReport(shell, script, engine.ledger, period,
                                 total=total, wrong_date_page=wrong_date_page, status=status, race=race,
                                 delayed_default=delayed_default, resume_refusal=resume_refusal,
                                 resume_size=resume_size, resume_page_failure=resume_page_failure, duplicates=duplicates)
            report.blank_default = proof_blank_default
            if delayed_default is not None:
                shell.frames.remove(report)
                shell.report_to_mount = report
            gate = production.ProductionGate(shell, engine, ProductionLog(engine.ledger, "pager-fixture"),
                                             asyncio.Event(), dataset_paths={PATH, OTHER_PATH},
                                             background_paths=(), telemetry_paths=())
            navigation = JilinNavigation(shell, province, gate)
            if inventory_late_default:
                original_prepare_filters = navigation.prepare_filters

                async def prepare_with_late_default(frame, request):
                    if request.get("_jilin_filter_inventory"):
                        await report.emit_default()
                    await original_prepare_filters(frame, request)

                navigation.prepare_filters = prepare_with_late_default
            if resume_size:
                navigation.timeout = 0.75
            if missing_leaf:
                shell.frames.remove(report)
                evaluate = shell.evaluate

                async def missing_menu(script, argument=None):
                    if script == MENU_JS:
                        return {"count": 0}
                    if script == MENU_DIAGNOSTIC_JS:
                        return {"level": 1, "matches": 0, "rendered_children": ["Synthetic child"]}
                    return await evaluate(script, argument)

                shell.evaluate = missing_menu
                navigation.timeout = 0.2
            native = ComponentSampler(shell, province, gate)
            native.select_frame = navigation.ensure_frame
            native.before_call = navigation.prepare_filters
            engine.transport = production.ProductionTransport(native, gate, navigation=navigation)
            if survey or proof or inventory_has_filter is not None:
                if survey:
                    record = unittest.mock.Mock()
                    state = schedule_survey(province, spec.id, period, APPROVAL, record=record)
                    self.assertEqual(state["status"], "scheduled_with_default_query")
                    record.assert_called_once_with()
                navigation._filter_controls = "synthetic_filter_survey"
                evaluate = report.evaluate
                report.filter_choice = None
                report.filter_group = None
                report.empty_options = proof_empty_options

                async def reload_fixture(*_args, **_kwargs):
                    report.filter_choice = None
                    report.filter_group = None

                shell.reload = reload_fixture

                async def survey_controls(script, argument=None):
                    if script == FILTER_EMPTY_VIEW_JS and report.empty_options and report.filter_choice is not None:
                        return "empty_placeholder"
                    if script == navigation._filter_controls:
                        if argument["action"] == "inventory":
                            if inventory_has_filter is False:
                                return [{"position": 1, "pagination": True}]
                            if proof_branches:
                                return [{"position": position, "pagination": False, "disabled": False,
                                         "multiple": False, "kind": "element", "label": f"Fixture {position}",
                                         "text": "", "modelBound": True, "placeholder": "", "nativeValue": value}
                                        for position, value in enumerate((report.filter_group, report.filter_choice), 1)]
                            return [{"position": 1, "pagination": False, "disabled": False, "multiple": False,
                                     "kind": "element", "label": "Fixture", "text": "", "modelBound": not proof_reinventory,
                                     "placeholder": "", "nativeValue": report.filter_choice}]
                        if argument["action"] == "open":
                            await report.emit_default()
                            return True
                        if argument["action"] == "options":
                            if proof_branches:
                                if argument["position"] == 1:
                                    values = ("Synthetic A", "Synthetic B")
                                else:
                                    values = (0,) if report.filter_group == "Synthetic A" else (1,)
                                return [{"label": str(value), "value": value, "disabled": False} for value in values]
                            if proof:
                                return [{"label": f"Fixture {choice}", "value": None if proof_reinventory else choice,
                                         "disabled": False}
                                        for choice in (0, 1)]
                            return [{"label": "Fixture option", "value": "private-fixture", "disabled": False}]
                        if argument["action"] == "choose":
                            if proof_branches and argument["position"] == 1:
                                report.filter_group = argument["choice"]["value"]
                                report.filter_choice = None
                            else:
                                report.filter_choice = argument["choice"]["value"]
                            await report.emit_default()
                        return True
                    return await evaluate(script, argument)

                report.evaluate = survey_controls
            error = None
            async with gate:
                for index in range(max(1, (total + 9) // 10)):
                    if index == 1 and resume_on:
                        report.displayed_period = resume_on
                    if index == 1 and resume_size:
                        report.displayed_size = 20
                    if index == 1:
                        if resume_page_failure in ("timeout", "no_request"):
                            gate.timeout = 0.2
                        if before_page_two:
                            before_page_two(engine, gate)
                    wait = engine.spacing_wait("collect")
                    if wait > 0:
                        await asyncio.sleep(wait + 0.005)
                    try:
                        if index == 1 and tick_page_two:
                            engine.state.set_control(collect=True)
                            await engine.tick()
                            break
                        if await engine.collect(spec, period) is None:
                            break
                    except Fault as caught:
                        error = caught
                        break
                if proof or inventory_has_filter is not None:
                    default_record = dict(engine.ledger.task(spec.id, period))

                    async def run_trial(steps):
                        for _ in range(steps):
                            wait = engine.spacing_wait("collect")
                            if wait > 0:
                                await asyncio.sleep(wait + 0.005)
                            trial = pending_task(engine, [spec])
                            self.assertIsNotNone(trial)
                            await engine.collect(spec, trial["period"], trial["scope"])

                    if proof:
                        schedule_trial(province, spec.id, period, 3, APPROVAL, record=lambda: None)
                        if proof_reinventory:
                            await run_trial(2)
                            reviewed = engine.state.read(TRIALS)[spec.id]
                            self.assertEqual(reviewed["reason"], "jilin_filter_coverage_native_filter_model_not_bound")
                            self.assertEqual(len(reviewed["queries"][""]["pages"]), 1)
                            proof_reinventory = False
                            resumed = schedule_trial(province, spec.id, period, 3, APPROVAL, record=lambda: None)
                            self.assertEqual(resumed["retained_default_pages"], 1)
                        await run_trial(5 if proof_branches else 4)
                    else:
                        scheduled = schedule_inventory(province, spec.id, period, APPROVAL, record=lambda: None)
                        self.assertEqual(scheduled["max_queries"], 0)
                        await run_trial(1 if inventory_has_filter else 2)
                    self.assertEqual(dict(engine.ledger.task(spec.id, period)), default_record)
            requests = [dict(row) for row in engine.ledger.db.execute("SELECT * FROM production_requests ORDER BY sequence")]
            evidence = [json.loads(line) for line in (engine.instance / "evidence/production_requests.jsonl").read_text().splitlines()]
        return SimpleNamespace(report=report, requests=requests, error=error, gate=gate, evidence=evidence,
                               steps=[event for event in evidence if event["event"] == "jilin_page_step"],
                               task=engine.ledger.task(spec.id, period), period=period, engine=engine)

    async def test_survey_runs_inside_formal_attempt_and_never_sends_an_automatic_data_query(self):
        run = await self.collect(total=1, survey=True)
        self.assertIsNone(run.error)
        self.assertEqual(run.task["status"], "saved")
        self.assertEqual([(row["outcome"], row["charged"]) for row in run.requests], [("not_sent", 0), ("finished", 1)])
        survey, = [row for row in run.evidence if row["event"] == "jilin_filter_survey"]
        self.assertTrue(survey["complete"])
        self.assertNotIn("private-fixture", json.dumps(run.evidence))
        directory = run.engine.instance / "state/jilin_filter_surveys" / run.task["dataset"]
        artifact = json.loads((directory / (survey["sha256"] + ".json")).read_bytes())
        self.assertEqual(artifact["opened"][0]["options"][0]["value"], "private-fixture")

    async def test_survey_priority_selects_only_the_reserved_default(self):
        run = await self.collect(total=1)
        engine = run.engine
        spec = engine._production_specs()[run.task["dataset"]]
        newest, reserved = "2026-02-14", "2026-02-13"
        engine.ledger.seed(spec.id, [newest, reserved])
        engine.state.write("jilin_filter_survey_plan", {"approval": APPROVAL, "periods": {spec.id: reserved}})
        self.assertEqual(engine._next_sendable([spec])[0]["period"], reserved)
        engine.ledger.settle_task(spec.id, reserved, "empty")
        self.assertEqual(engine._next_sendable([spec])[0]["period"], newest)

    async def test_same_day_proof_waits_for_period_close(self):
        run = await self.collect(total=1, proof=True)
        engine = run.engine
        spec = engine._production_specs()[run.task["dataset"]]
        plan = engine.state.read(TRIALS)[spec.id]
        engine.state.write(TRIALS, {spec.id: {**plan, "status": "pending", "native": None, "queries": {},
                                             "dirty": False, "wait_for_period_close": True}})
        with patch.object(periods, "today", return_value=periods.parse("day", run.period)):
            self.assertIsNone(pending_task(engine, [spec]))
        with patch.object(periods, "today", return_value=periods.parse("day", "2026-02-13")):
            self.assertEqual(pending_task(engine, [spec])["period"], run.period)

    async def test_coverage_trial_keeps_default_and_checks_two_options_via_the_formal_gate(self):
        run = await self.collect(total=2, proof=True)
        plan = run.engine.state.read(TRIALS)[run.task["dataset"]]
        self.assertEqual((plan["status"], plan.get("result")), ("completed", "default_union"), plan)
        self.assertEqual(sum(row["charged"] for row in run.requests), 4)
        self.assertEqual(len(set(row["attempt_id"] for row in run.requests if row["charged"])), 4)
        self.assertEqual(run.report.charged_before_send, [(1, "pending")] * 4)

    async def test_coverage_trial_matches_blank_default_and_native_options_separately(self):
        run = await self.collect(total=2, proof=True, proof_blank_default=True)
        plan = run.engine.state.read(TRIALS)[run.task["dataset"]]
        self.assertEqual((plan["status"], plan.get("result")), ("completed", "default_union"), plan)
        sent = [route.request.post_data_json["kind"] for route in run.report.routes if route.continued.is_set()]
        self.assertCountEqual(sent, ["", "", 0, 1])

    async def test_cutover_lock_defers_new_trials_but_finishes_an_active_trial_or_page_cursor(self):
        run = await self.collect(total=2, proof=True)
        engine = run.engine
        dataset = run.task["dataset"]
        spec = engine._production_specs()[dataset]
        new_spec = SimpleNamespace(id="JL999")
        completed = engine.state.read(TRIALS)[dataset]
        first = {**completed, "status": "pending", "native": None, "queries": {}, "dirty": False}
        untouched = {**first, "proof_id": "a" * 64}
        engine.state.write(TRIALS, {dataset: first, new_spec.id: untouched})
        specs = [new_spec, spec]
        self.assertEqual(engine._next_sendable(specs)[0]["dataset"], new_spec.id)

        with (engine.instance / ".jilin-planned-cutover.lock").open("a") as owner:
            fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(engine._next_sendable(specs), (None, set()))
            engine.state.write(TRIALS, {dataset: {**first, "native": completed["native"]}, new_spec.id: untouched})
            self.assertEqual(engine._next_sendable(specs)[0]["dataset"], dataset)
            cursor = {"dataset": "cursor"}
            with patch.object(engine, "_cursor_task", return_value=cursor):
                self.assertEqual(engine._next_sendable(specs)[0], cursor)

        engine.state.write(TRIALS, {dataset: completed, new_spec.id: untouched})
        self.assertEqual(engine._next_sendable(specs)[0]["dataset"], new_spec.id)

    async def test_large_recollection_only_runs_when_its_dataset_reaches_normal_turn(self):
        run = await self.collect(total=2, proof=True)
        engine = run.engine
        small, large = {"dataset": "JL295"}, {"dataset": "JL254"}
        recollection = {**large, "period": "2026-08-21"}
        specs = [SimpleNamespace(id=task["dataset"]) for task in (small, large)]
        with patch.object(Engine, "_next_sendable", return_value=(small, set())) as normal, patch.object(
                production.day_recollects, "pending_task", side_effect=lambda ledger, enabled:
                recollection if "JL254" in enabled else None):
            self.assertEqual(engine._next_sendable(specs), (small, set()))
            normal.return_value = large, set()
            self.assertEqual(engine._next_sendable(specs), (recollection, set()))
            normal.return_value = None, set()
            self.assertEqual(engine._next_sendable(specs), (recollection, set()))

    async def test_late_leaf_default_does_not_stop_a_bound_filter_option(self):
        async def late_default(report):
            if len(report.preparations) > 2:
                await report.emit_default()

        run = await self.collect(total=2, proof=True, delayed_default=late_default)
        plan = run.engine.state.read(TRIALS)[run.task["dataset"]]
        self.assertEqual((plan["status"], plan.get("result")), ("completed", "default_union"), plan)
        for scope, query in plan["queries"].items():
            if not scope:
                continue
            attempt = query["pages"][0]["attempt"]
            self.assertEqual([(row["charged"], row["outcome"], row["reason"]) for row in run.requests
                              if row["attempt_id"] == attempt and row["reason"] != "production_navigation_default_not_sent"],
                             [(0, "not_sent", "production_preparation_default_not_sent"), (1, "finished", None)])

    async def test_coverage_trial_binds_empty_table_to_each_charged_option(self):
        run = await self.collect(total=2, proof=True, proof_empty_options=True)
        plan = run.engine.state.read(TRIALS)[run.task["dataset"]]
        self.assertEqual((plan["status"], plan.get("result")), ("completed", "default_covers_options"), plan)
        views = [entry["pages"][0]["empty_view"] for scope, entry in plan["queries"].items() if scope]
        self.assertEqual(len(set(views)), 2)
        self.assertEqual(run.report.charged_before_send, [(1, "pending")] * 4)

    async def test_two_filters_verify_the_options_under_each_native_parent(self):
        run = await self.collect(total=2, proof=True, proof_branches=True)
        dataset = run.task["dataset"]
        plan = run.engine.state.read(TRIALS)[dataset]
        self.assertEqual((plan["status"], plan.get("result")), ("completed", "default_union"), plan)
        self.assertEqual(sum(row["charged"] for row in run.requests), 4)
        inventory, = run.engine.ledger.db.execute("SELECT id,outcome,reason FROM attempts WHERE scope LIKE '%.inventory'")
        self.assertEqual((inventory["outcome"], inventory["reason"]), ("not_sent", "jilin_filter_inventory_finished"))
        self.assertTrue(all(row["charged"] == 0 for row in run.requests if row["attempt_id"] == inventory["id"]))
        self.assertEqual(run.report.charged_before_send, [(1, "pending")] * 4)

    async def test_unsent_filter_trial_can_use_a_different_settled_period(self):
        run = await self.collect(total=2)
        engine = run.engine
        province = engine.province
        dataset = run.task["dataset"]
        old_period = "2026-02-11"
        spec = province.datasets()[dataset]
        spec.source.update(native_filter_request_binding={"filter_1": "kind"}, native_filter_default_absent=True)
        spec.save()
        proof_id = _trial_id(spec, old_period)
        old_scope = collection_page_scope(proof_scope(proof_id, {}), 1)
        identity = TaskIdentity("jilin", ACCOUNT, dataset, {"kind": "day", "label": old_period},
                                {"_page_size": 10, "_jilin_filter_proof": proof_id}, 1)
        attempt = engine.ledger.begin("collect", dataset, old_period, old_scope, identity=identity)
        engine.ledger.finish(attempt, "not_sent", reason="production_target_not_sent")
        old_plan = {"status": "review", "reason": "production_target_not_sent", "period": old_period,
                    "proof_id": proof_id, "approval": APPROVAL, "max_queries": 3, "native": None, "queries": {}}
        engine.state.write(TRIALS, {dataset: old_plan})
        record = unittest.mock.Mock()
        with patch.dict(os.environ, PMOS_DATA=str(engine.instance.parent)):
            engine.ledger.db.execute(
                "INSERT INTO production_requests(run,sequence,attempt_id,started_at,ended_at,charged,outcome,method,path) "
                "VALUES('fixture',1,?,1,2,1,'finished','POST',?)", (attempt, PATH),
            )
            with self.assertRaisesRegex(ValueError, "jilin_filter_trial_already_reserved"):
                schedule_trial(province, dataset, run.period, 3, APPROVAL, record=record)
            record.assert_not_called()
            self.assertEqual(engine.state.read(TRIALS)[dataset], old_plan)
            engine.ledger.db.execute("DELETE FROM production_requests WHERE run='fixture' AND sequence=1")
            replacement = schedule_trial(province, dataset, run.period, 3, APPROVAL, record=record)
        record.assert_called_once_with()
        self.assertEqual(replacement["replacement_for"], {"attempt": attempt, "period": old_period, "proof_id": proof_id})
        self.assertNotEqual(replacement["proof_id"], proof_id)
        self.assertEqual(engine.state.read(TRIALS)[dataset]["replacement_for"], replacement["replacement_for"])
        retained = engine.ledger.db.execute("SELECT outcome,reason FROM attempts WHERE id=?", (attempt,)).fetchone()
        self.assertEqual(tuple(retained), ("not_sent", "production_target_not_sent"))

    def test_member_preflight_replacement_requires_exact_unsent_attempt_and_settled_navigation(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        ledger = Ledger(Path(temporary.name) / "ledger.sqlite3")
        self.addCleanup(ledger.close)
        initialize_accounting(ledger)
        period = "2026-02-12"
        for dataset, budget in (("JL594", 7), ("JL595", 0)):
            with self.subTest(dataset=dataset):
                inventory = budget == 0
                spec = SimpleNamespace(
                    id=dataset, period={"kind": "snapshot"}, request={"path": PATH, "pagination": {"page_size": 20}},
                    source={"native_filter_member_page_size": 500,
                            "native_filter_request_binding": {"filter_1": "data.generatorType"}},
                )
                proof_id = _trial_id(spec, period, inventory_only=inventory)
                proof = proof_scope(proof_id, {})
                scope = proof + ".inventory" if inventory else collection_page_scope(proof, 1)
                dimension = "_jilin_filter_inventory" if inventory else "_jilin_filter_proof"
                identity = TaskIdentity("jilin", ACCOUNT, dataset, {"kind": "snapshot", "label": period},
                                        {"_page_size": 20 if inventory else 500, dimension: proof_id}, 1)
                attempt = ledger.begin("collect", dataset, period, scope, identity=identity)
                started_at = ledger.db.execute("SELECT started_at FROM attempts WHERE id=?", (attempt,)).fetchone()[0]
                ledger.finish(attempt, "not_sent", reason=MENU_LEAF_NOT_LOADED)
                previous = {"proof_id": proof_id, "period": period, "status": "review", "approval": APPROVAL,
                            "reason": MENU_LEAF_NOT_LOADED, "max_queries": budget, "inventory_only": inventory}
                wire = ("INSERT INTO production_requests(run,sequence,attempt_id,started_at,ended_at,charged,outcome,method,path,http_status) "
                        "VALUES(?,1,?,?,?,1,'finished','POST',?,200)")
                ledger.db.execute(wire, (dataset, attempt, started_at, started_at, PATH))
                with self.assertRaisesRegex(ValueError, "jilin_member_preflight_attempt_unverified"):
                    _reviewed_member_preflight(ledger, spec, previous, period, budget, ACCOUNT, attempt)
                ledger.db.execute("UPDATE production_requests SET path=? WHERE run=?", (OTHER_PATH, dataset))
                with self.assertRaisesRegex(ValueError, "jilin_member_preflight_attempt_unverified"):
                    _reviewed_member_preflight(ledger, spec, previous, period, budget, ACCOUNT, attempt + 1)
                replacement = _reviewed_member_preflight(ledger, spec, previous, period, budget, ACCOUNT, attempt)
                self.assertEqual(replacement, _trial_id(spec, period, inventory_only=inventory, member_preflight=attempt))
                self.assertNotEqual(replacement, proof_id)
                with self.assertRaisesRegex(ValueError, "jilin_member_preflight_not_reviewable"):
                    _reviewed_member_preflight(ledger, spec, {**previous, "replaces_member_preflight": attempt},
                                               period, budget, ACCOUNT, attempt)

    def test_publication_inventory_replacement_refuses_a_sent_target_or_business_failure(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        now = 1000
        ledger = Ledger(Path(temporary.name) / "ledger.sqlite3", clock=lambda: now)
        self.addCleanup(ledger.close)
        initialize_accounting(ledger)
        spec = DatasetSpec.load(JILIN / "datasets/JL466.json")
        period = "2026-02-12"
        proof_id = _trial_id(spec, period, inventory_only=True)
        scope = proof_scope(proof_id, {}) + ".inventory"
        identity = TaskIdentity("jilin", ACCOUNT, spec.id, {"kind": "snapshot", "label": period},
                                {"_page_size": spec.request["pagination"]["page_size"],
                                 "_jilin_filter_inventory": proof_id}, 1)
        attempt = ledger.begin("collect", spec.id, period, scope, identity=identity)
        reason = "jilin_report_view_not_ready"
        ledger.finish(attempt, "not_sent", reason=reason)
        previous = {"proof_id": proof_id, "period": period, "status": "review", "approval": APPROVAL,
                    "reason": reason, "max_queries": 0, "inventory_only": True}
        ledger.db.execute("INSERT INTO production_requests(run,sequence,attempt_id,started_at,ended_at,charged,"
                          "outcome,method,path,http_status) VALUES('fixture',1,?,?,?,1,'finished','POST',?,200)",
                          (attempt, now, now, OTHER_PATH))
        self.assertEqual(_reviewed_member_preflight(ledger, spec, previous, period, 0, ACCOUNT, attempt),
                         _trial_id(spec, period, inventory_only=True, member_preflight=attempt))
        with self.assertRaisesRegex(ValueError, "jilin_member_preflight_not_reviewable"):
            _reviewed_member_preflight(ledger, spec, {**previous, "reason": "observation_unexpected_business_status"},
                                       period, 0, ACCOUNT, attempt)
        ledger.db.execute("UPDATE production_requests SET path=?", (spec.request["path"],))
        with self.assertRaisesRegex(ValueError, "jilin_member_preflight_attempt_unverified"):
            _reviewed_member_preflight(ledger, spec, previous, period, 0, ACCOUNT, attempt)

    def test_member_option_replacement_keeps_default_identity_and_refuses_a_sent_option(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        ledger = Ledger(Path(temporary.name) / "ledger.sqlite3")
        self.addCleanup(ledger.close)
        initialize_accounting(ledger)
        period = "2026-02-12"
        spec = SimpleNamespace(id="JL594", period={"kind": "snapshot"}, request={"path": PATH}, source={
            "native_filter_member_page_size": 500, "native_filter_request_binding": {"filter_1": "data.generatorType"},
        })
        proof_id = _trial_id(spec, period, member_preflight=7)
        selected = {"filter_1": "option_" + "a" * 64}
        scope = collection_page_scope(proof_scope(proof_id, selected), 1)
        identity = TaskIdentity("jilin", ACCOUNT, spec.id, {"kind": "snapshot", "label": period},
                                {**selected, "_page_size": 500, "_jilin_filter_proof": proof_id}, 1)
        attempt = ledger.begin("collect", spec.id, period, scope, identity=identity)
        started_at = ledger.db.execute("SELECT started_at FROM attempts WHERE id=?", (attempt,)).fetchone()[0]
        reason = "jilin_filter_option_not_committed"
        ledger.finish(attempt, "not_sent", reason=reason)
        default_attempt, digest = 42, "b" * 64
        previous = {"proof_id": proof_id, "period": period, "status": "review", "approval": APPROVAL, "reason": reason,
                    "max_queries": 7, "native": "c" * 64, "replaces_member_preflight": 7,
                    "queries": {"": {"expected": 1, "pages": [{"attempt": default_attempt, "sha256": digest}]}}}
        module = "pmos.production_jilin_filter_trial"
        with (patch(f"{module}._next_query", return_value=(selected, 1, None)),
              patch(f"{module}.ledger_query", return_value=500) as verify,
              patch(f"{module}.archived_responses", return_value={default_attempt: digest}), patch(f"{module}._artifact")):
            self.assertEqual(_reviewed_member_option(ledger, spec, previous, period, 7, ACCOUNT, attempt),
                             {"attempt": attempt, "scope": scope})
            verify.assert_called_once_with(ledger, spec, period, {}, 1, default_attempt, proof_id)
            ledger.db.execute("UPDATE attempts SET reason=? WHERE id=?", (MENU_LEAF_NOT_LOADED, attempt))
            finished_at = ledger.db.execute("SELECT finished_at FROM attempts WHERE id=?", (attempt,)).fetchone()[0]
            previous.update(reason=MENU_LEAF_NOT_LOADED,
                            member_option_preflight={"attempt": 41, "scope": "another-reviewed-option"})
            with patch.object(ledger, "clock", return_value=finished_at + 1799):
                with self.assertRaisesRegex(ValueError, "jilin_member_option_preflight_cooling_down"):
                    _reviewed_member_option(ledger, spec, previous, period, 7, ACCOUNT, attempt)
            with patch.object(ledger, "clock", return_value=finished_at + 1800):
                self.assertEqual(_reviewed_member_option(ledger, spec, previous, period, 7, ACCOUNT, attempt),
                                 {"attempt": attempt, "scope": scope})
            with self.assertRaisesRegex(ValueError, "jilin_member_option_preflight_not_reviewable"):
                _reviewed_member_option(ledger, spec, {**previous, "member_option_preflight": {"attempt": attempt, "scope": scope}},
                                        period, 7, ACCOUNT, attempt)
            ledger.db.execute("INSERT INTO production_requests VALUES('fixture',1,?,?,?,1,'finished','POST',?,200,NULL)",
                              (attempt, started_at, started_at, PATH))
            with self.assertRaisesRegex(ValueError, "jilin_member_option_preflight_attempt_unverified"):
                _reviewed_member_option(ledger, spec, previous, period, 7, ACCOUNT, attempt)

    def test_fixed_member_filter_replacement_and_replay_require_an_unsent_inventory(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        instance = Path(temporary.name)
        ledger = Ledger(instance / "ledger.sqlite3")
        self.addCleanup(ledger.close)
        initialize_accounting(ledger)
        directory = evidence_directory(instance)
        originals = directory / "originals"
        originals.mkdir(parents=True)
        period = "2026-02-12"
        menu_path = ["合成测试"]
        spec = SimpleNamespace(id="JL595", period={"kind": "snapshot"}, scopes=[], source={"menu_path": menu_path},
                               request={"path": PATH, "pagination": {"page_size": 20}})
        member = {"label": "主体类型", "kind": "element", "modelBound": True, "disabled": True,
                  "multiple": False, "nativeValue": 2, "position": 1, "pagination": False}

        def record(proof_id, *, fixed=None):
            identity = TaskIdentity("jilin", ACCOUNT, spec.id, {"kind": "snapshot", "label": period},
                                    {"_page_size": 20, "_jilin_filter_inventory": proof_id}, 1)
            attempt = ledger.begin("collect", spec.id, period, proof_scope(proof_id, {}) + ".inventory",
                                   identity=identity)
            ledger.finish(attempt, "not_sent", reason="jilin_filter_inventory_finished")
            survey = {"dataset": spec.id, "period": period, "menu_path": menu_path, "attempt": attempt,
                      "complete": fixed is not None, "control_count": int(fixed is None),
                      "controls": [member, {"pagination": True}], "opened": []}
            if fixed is not None:
                survey["fixed_member_type"] = fixed
            raw = json.dumps(survey).encode()
            digest = hashlib.sha256(raw).hexdigest()
            (originals / digest).write_bytes(raw)
            return attempt, digest

        proof_id = _trial_id(spec, period, inventory_only=True)
        old_attempt, native = record(proof_id)
        previous = {"proof_id": proof_id, "period": period, "status": "review", "approval": APPROVAL,
                    "reason": "jilin_filter_inventory_requires_option_proof", "max_queries": 0, "inventory_only": True,
                    "native": native, "queries": {}}
        replacement = _reviewed_fixed_member_inventory(ledger, spec, previous, period, old_attempt)
        self.assertEqual(replacement, _trial_id(spec, period, inventory_only=True, member_preflight=old_attempt))
        with self.assertRaisesRegex(ValueError, "jilin_fixed_member_inventory_not_reviewable"):
            _reviewed_fixed_member_inventory(ledger, spec, previous, period, old_attempt + 1)
        _, wrong_native = record(replacement, fixed="3")
        witness = {"proof_id": replacement, "period": period, "queries": {}, "inventory_only": True}
        with self.assertRaisesRegex(ValueError, "fixed_member_type_unverified"):
            replay_witness(spec, directory, {**witness, "native": wrong_native}, ledger=ledger)
        _, native = record(replacement, fixed="2")
        self.assertEqual(replay_witness(spec, directory, {**witness, "native": native}, ledger=ledger)["mode"], "no_filters")
        with self.assertRaisesRegex(ValueError, "native_evidence_context_mismatch"):
            replay_witness(spec, directory, {**witness, "native": native, "inventory_only": False}, ledger=ledger)
        started_at = ledger.db.execute("SELECT started_at FROM attempts WHERE id=?", (old_attempt,)).fetchone()[0]
        ledger.db.execute("INSERT INTO production_requests VALUES('fixture',1,?,?,?,1,'finished','POST',?,200,NULL)",
                          (old_attempt, started_at, started_at, PATH))
        with self.assertRaisesRegex(ValueError, "jilin_fixed_member_inventory_not_reviewable"):
            _reviewed_fixed_member_inventory(ledger, spec, previous, period, old_attempt)

    async def test_filter_inventory_refresh_uses_original_default_and_never_sends_another_target(self):
        run = await self.collect(total=2, proof=True, proof_reinventory=True)
        dataset = run.task["dataset"]
        plan = run.engine.state.read(TRIALS)[dataset]
        self.assertEqual((plan["status"], plan.get("result")), ("completed", "default_union"), plan)
        self.assertNotEqual(plan["previous_native"], plan["native"])
        self.assertEqual(sum(row["charged"] for row in run.requests), 4)
        attempt, = run.engine.ledger.db.execute("SELECT outcome,reason FROM attempts WHERE scope LIKE '%.inventory'").fetchall()
        self.assertEqual(tuple(attempt), ("not_sent", "jilin_filter_inventory_finished"))
        province = run.engine.province
        with patch.dict(os.environ, PMOS_DATA=str(run.engine.instance.parent)):
            spec = province.datasets()[dataset]
            record = unittest.mock.Mock()
            with self.assertRaisesRegex(ValueError, "admission_trial_unverified"):
                admit_filter_proofs(province, [dataset], APPROVAL, record=record)
            record.assert_not_called()
            spec.source["filter_coverage_sha256"] = plan["receipt_sha256"]
            spec.save()
            with self.assertRaisesRegex(ValueError, "admission_existing_receipt_conflict"):
                admit_filter_proofs(province, [dataset], APPROVAL, record=record)
            record.assert_not_called()
            (evidence_directory(run.engine.instance) / (dataset + ".json")).unlink()
            self.assertEqual(admit_filter_proofs(province, [dataset], APPROVAL, record=record), {
                "datasets": {dataset: {"mode": "default_union", "sha256": plan["receipt_sha256"]}}})
            record.assert_called_once_with()
            self.assertEqual(coverage_status(province, {dataset: spec}), {dataset: "default_union"})

    async def test_inventory_only_proves_no_filters_and_leaves_unexpected_filter_for_proof(self):
        for has_filter in (False, True):
            with self.subTest(has_filter=has_filter):
                run = await self.collect(total=2, inventory_has_filter=has_filter)
                plan = run.engine.state.read(TRIALS)[run.task["dataset"]]
                self.assertEqual(plan["controls"], int(has_filter))
                self.assertEqual(sum(row["charged"] for row in run.requests), 1)
                if has_filter:
                    self.assertEqual(plan["status"], "review")
                    self.assertEqual(plan["reason"], "jilin_filter_inventory_requires_option_proof")
                else:
                    self.assertEqual((plan["status"], plan["result"]), ("completed", "no_filters"))

    async def test_inventory_cancels_exact_late_default_after_leaf_preparation(self):
        run = await self.collect(total=2, inventory_has_filter=False, inventory_late_default=True)
        plan = run.engine.state.read(TRIALS)[run.task["dataset"]]
        self.assertEqual((plan["status"], plan["result"]), ("completed", "no_filters"))
        attempt, = run.engine.ledger.db.execute("SELECT id FROM attempts WHERE scope LIKE '%.inventory'")
        self.assertEqual([(wire["charged"], wire["outcome"], wire["reason"]) for wire in run.requests
                          if wire["attempt_id"] == attempt["id"]],
                         [(0, "not_sent", "production_preparation_default_not_sent")])

    async def test_inventory_binding_can_change_only_before_an_attempt_or_survey(self):
        run = await self.collect(total=2)
        engine = run.engine
        province = engine.province
        dataset = run.task["dataset"]
        record = unittest.mock.Mock()
        with patch.dict(os.environ, PMOS_DATA=str(engine.instance.parent)):
            original = schedule_inventory(province, dataset, run.period, APPROVAL, record=record)
            proof_id = original["proof_id"]
            spec = province.datasets()[dataset]
            spec.source["native_filter_request_binding"] = {"filter_1": "synthetic"}
            spec.save()
            survey_dir = engine.instance / "state" / "jilin_filter_surveys" / dataset
            survey_dir.mkdir(parents=True)
            marker = survey_dir / (proof_id + "-inventory.json")
            marker.touch()
            with self.assertRaisesRegex(ValueError, "jilin_filter_inventory_previous_attempt_recorded"):
                schedule_inventory(province, dataset, run.period, APPROVAL, record=record)
            marker.unlink()
            replacement = schedule_inventory(province, dataset, run.period, APPROVAL, record=record)
            with self.assertRaisesRegex(ValueError, "jilin_filter_trial_already_reserved"):
                schedule_inventory(province, dataset, run.period, APPROVAL, record=record)
        self.assertEqual(record.call_count, 2)
        self.assertNotEqual(replacement["proof_id"], proof_id)
        self.assertEqual(replacement["replaces_unsent_inventory"], proof_id)

    async def test_inventory_binding_change_preserves_a_previous_attempt(self):
        run = await self.collect(total=2)
        engine = run.engine
        province = engine.province
        dataset = run.task["dataset"]
        with patch.dict(os.environ, PMOS_DATA=str(engine.instance.parent)):
            original = schedule_inventory(province, dataset, run.period, APPROVAL, record=lambda: None)
            old_scope = proof_scope(original["proof_id"], {}) + ".inventory"
            attempt = engine.ledger.begin("collect", dataset, run.period, old_scope)
            engine.ledger.finish(attempt, "not_sent", reason="synthetic_inventory_attempt")
            spec = province.datasets()[dataset]
            spec.source["native_filter_request_binding"] = {"filter_1": "new_synthetic"}
            spec.save()
            record = unittest.mock.Mock()
            with self.assertRaisesRegex(ValueError, "jilin_filter_inventory_previous_attempt_recorded"):
                schedule_inventory(province, dataset, run.period, APPROVAL, record=record)
        record.assert_not_called()
        self.assertEqual(engine.state.read(TRIALS)[dataset]["proof_id"], original["proof_id"])

    async def test_unsent_menu_cools_down_twice_with_durable_streak_then_stays_held(self):
        run = await self.collect(missing_leaf=True)
        self.assertEqual(run.error.code, MENU_LEAF_NOT_LOADED)
        self.assertEqual(run.requests, [])
        diagnostic, = [row for row in run.evidence if row["event"] == "jilin_menu_path_diagnostic"]
        self.assertEqual(diagnostic["rendered_children"], ["Synthetic child"])
        engine = run.engine
        clock = engine.clock()
        engine.clock = lambda: clock
        first = run.error.detail[production.JILIN_MENU_HOLD_ATTEMPT]
        dataset = run.task["dataset"]
        spec = engine._production_specs()[dataset]
        identity = engine.task_identity(spec, run.period, page=1)

        def attempt(outcome="not_sent", reason=MENU_LEAF_NOT_LOADED, period=run.period):
            key = identity if period == run.period else engine.task_identity(spec, period, page=1)
            number = engine.ledger.begin("collect", dataset, period, "p0001", identity=key)
            if outcome == "not_sent":
                engine.ledger.not_sent(number, reason)
            else:
                engine.ledger.finish(number, outcome, http_status=200)
            return number

        for expected, number in enumerate((first, None, None), start=1):
            if number is None:
                number = attempt()
            engine._hold_unsent(dataset, MENU_LEAF_NOT_LOADED, {production.JILIN_MENU_HOLD_ATTEMPT: number})
            hold = engine.dataset_holds()[dataset]
            self.assertEqual((hold["streak"], hold["attempt_id"]), (expected, number))
            engine.state = StateStore(engine.state.root)
            if expected == 3:
                self.assertNotIn("until", hold)
                clock += 3600
                self.assertEqual(engine.dataset_holds()[dataset], hold)
                break
            self.assertEqual(hold["until"], clock + 1800)
            clock += 1799
            self.assertIn(dataset, engine.dataset_holds())
            clock += 1
            self.assertNotIn(dataset, engine.dataset_holds())

        with engine.state.edit_dataset_holds() as holds:
            del holds[dataset]
        attempt(reason="synthetic_other_failure")
        self.assertEqual(engine._jilin_menu_failure_streak(dataset, attempt()), 1)
        attempt(outcome="success")
        engine.ledger.seed(dataset, ["2026-02-11"])
        self.assertEqual(engine._jilin_menu_failure_streak(dataset, attempt(period="2026-02-11")), 1)

    async def test_unsent_menu_with_retained_original_does_not_retry(self):
        run = await self.collect(missing_leaf=True)
        self.assertEqual(run.error.code, MENU_LEAF_NOT_LOADED)
        self.assertIn(production.JILIN_MENU_HOLD_ATTEMPT, run.error.detail)
        dataset = run.task["dataset"]
        run.engine.archive.store(dataset, run.period, b'{}', '.json', scope='p0001')
        run.engine._hold_unsent(dataset, MENU_LEAF_NOT_LOADED, run.error.detail)
        hold = run.engine.dataset_holds()[dataset]
        self.assertEqual(hold["reason"], "unsent:" + MENU_LEAF_NOT_LOADED)
        self.assertNotIn("until", hold)
        self.assertNotIn("streak", hold)

    async def test_continuation_uses_real_gate_and_archives_exact_pages(self):
        run = await self.collect()
        self.assertIsNone(run.error)
        self.assertEqual([call[0] for call in run.report.calls], ["prepare", "next", "next"])
        self.assertEqual([call[2] for call in run.report.calls], [1, 2, 3])
        self.assertEqual(len(run.report.preparations), 1)
        self.assertEqual(run.report.rendered_views, 2)
        self.assertEqual(run.report.charged_before_send, [(1, "pending")] * 3)
        self.assertEqual([(row["charged"], row["outcome"]) for row in run.requests], [(1, "finished")] * 3)
        self.assertTrue(all(right["started_at"] - left["ended_at"] >= 0.199
                            for left, right in zip(run.requests, run.requests[1:])))
        self.assertEqual(run.gate.max_inflight, 1)
        self.assertEqual((run.task["status"], run.task["reason"]), ("saved", "pages=3,records=23"))
        self.assertEqual([step["page_mode"] for step in run.steps], ["prepare", "next", "next"])

    async def test_continuation_keeps_original_wrong_date_guard(self):
        run = await self.collect(wrong_date_page=2)
        self.assertEqual([call[0] for call in run.report.calls], ["prepare", "next"])
        self.assertEqual([(route.continue_calls, route.abort_calls) for route in run.report.routes], [(1, 0), (0, 1)])
        self.assertIsNone(run.error)
        self.assertIsNone(run.gate.reason)
        self.assertEqual((run.task["status"], run.task["reason"]), ("failed", f"isolated:{PAGE_PERIOD_REVIEW}"))
        event, = [item for item in run.evidence if item["event"] == PAGE_PERIOD_REVIEW]
        self.assertEqual(event["refusal_reason"], "sampling_request_outside_scope")
        self.assertEqual([step["page_number"] for step in run.steps], [1])

    async def test_cross_page_duplicates_isolate_period_without_dropping_originals(self):
        run = await self.collect(duplicates=True)
        self.assertIsNone(run.error)
        self.assertIsNone(run.engine.state.blocked())
        self.assertIsNone(run.engine.state.read("page_cursor"))
        self.assertEqual((run.task["status"], run.task["reason"]), ("failed", production.JILIN_CROSS_PAGE_REVIEW))
        self.assertEqual([record["records"] for record in run.engine.archive.records(run.task["dataset"])], [10, 10, 3])
        event, = [json.loads(line) for line in (run.engine.state.root / "events.jsonl").read_text().splitlines()
                  if production.JILIN_CROSS_PAGE_REVIEW.removeprefix("isolated:") in line]
        self.assertEqual((event["across"], event["within"]), (12, 1))

    async def test_accept_continues_after_isolating_same_page_refusals(self):
        for reason in ("sampling_request_outside_scope", "sampling_data_before_call"):
            with self.subTest(reason=reason):
                await self.assert_accept_scope_refusal(reason, continues=True)

    async def test_accept_exits_on_request_from_another_page(self):
        await self.assert_accept_scope_refusal("sampling_other_page_request", continues=False)

    async def assert_accept_scope_refusal(self, reason, *, continues):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            first, second = "2026-02-12", "2026-02-11"
            province, plan = profile(root, pages=(1,))
            self.assertTrue((await sample(province, plan, root))["completed_all"])
            set_production(province)
            spec, script = self.configure_pager(province)
            shell = PagerShell()
            reports = []
            navigation = production.JilinNavigation
            inject_prebind = reason != "sampling_request_outside_scope"
            evaluate = shell.evaluate

            class TwoPeriodReport(PagerReport):
                async def emit_page(self, mode, period, page, size):
                    if period == second:
                        self.total = 1
                    return await super().emit_page(mode, period, page, size)

            async def evaluate_shell(script, argument=None):
                nonlocal inject_prebind
                if script == MENU_JS and reports and reports[0].calls and inject_prebind:
                    inject_prebind = False
                    report = reports[0]
                    frame = (SimpleNamespace(page=object(), url=report.url, is_detached=lambda: False)
                             if reason == "sampling_other_page_request" else report)
                    await report.emit_default(frame=frame)
                    # The gate stops while the preflight evaluation is pending.
                    await asyncio.Event().wait()
                return await evaluate(script, argument)

            def navigator(page, config, gate):
                reports.append(TwoPeriodReport(page, script, gate.engine.ledger, first,
                               wrong_date_page=2 if reason == "sampling_request_outside_scope" else None))
                return navigation(page, config, gate)

            shell.evaluate = evaluate_shell
            attach = AsyncMock(return_value=(SimpleNamespace(stop=AsyncMock()), shell))
            with patch.dict(os.environ, PMOS_DATA=str(root / "production")):
                approve(province, root, 2, datasets=spec.id, trial_date=first)
                instance = province.instance()
                with closing(Ledger(instance / "ledger.sqlite3")) as ledger:
                    ledger.seed(spec.id, [second])
                    handoff = ledger.handoff()
                with patch.object(production, "JilinNavigation", side_effect=navigator):
                    result = await asyncio.wait_for(production.accept(province, handoff, attach=attach,
                                                    stopped=asyncio.Event(), decoder=DECODER, browser_guard=fake_guard), 6)
                self.assertIsNone(result["block"])
                self.assertEqual(StateStore(instance / "state").read("dataset_holds", {}), {})
                with closing(Ledger(instance / "ledger.sqlite3")) as ledger:
                    first_task, second_task = (ledger.task(spec.id, period) for period in (first, second))
                    self.assertEqual((first_task["status"], first_task["reason"]),
                                     ("failed", f"isolated:{PAGE_PERIOD_REVIEW}"))
                    self.assertEqual(second_task["status"], "saved" if continues else "pending")
                    facts = ledger.db.execute("SELECT r.charged,r.outcome,r.reason,a.period,a.scope,r.started_at,r.ended_at "
                                              "FROM production_requests r JOIN attempts a ON r.attempt_id=a.id "
                                              "ORDER BY r.sequence").fetchall()
                expected = [(1, "finished", None, first, "p0001"), (0, "not_sent", reason, first, "p0002")]
                if continues:
                    expected.extend([(0, "not_sent", "production_preparation_default_not_sent", second, "p0001"),
                                     (1, "finished", None, second, "p0001")])
                    self.assertGreaterEqual(facts[-1][5] - facts[0][6], 0.199)
                self.assertEqual([tuple(row)[:5] for row in facts], expected)
                self.assertEqual(result["attempts"], 2 if continues else 1)
                self.assertEqual(result["status"]["phase"], "handoff_request_budget_exhausted" if continues else reason)
                events = [json.loads(line) for line in
                          (instance / "evidence/production_requests.jsonl").read_text().splitlines()]
                self.assertIn(reason, [event.get("reason") for event in events if event["event"] == "observation_stopped"])
                resumed = [event for event in events if event["event"] == "production_jilin_page_gate_resumed"]
                self.assertEqual([(event["reason"], event["page_number"]) for event in resumed],
                                 [(reason, 2)] if continues else [])

    async def test_period_drift_reprepares_through_native_picker_and_never_resends_the_first_page(self):
        run = await self.collect(resume_on="2026-02-13")
        self.assertIsNone(run.error)
        self.assertEqual([(mode, page) for mode, _, page, _ in run.report.calls],
                         [("prepare", 1), ("prepare", 2), ("next", 3)])
        self.assertEqual([(row["charged"], row["outcome"], row["reason"]) for row in run.requests], [
            (1, "finished", None), (0, "not_sent", "production_preparation_default_not_sent"),
            (1, "finished", None), (1, "finished", None),
        ])
        self.assertEqual((run.task["status"], run.task["reason"]), ("saved", "pages=3,records=23"))

    async def test_native_date_refusal_records_that_period_without_sending_the_resumed_page(self):
        previous = "2026-02-13"
        source = "jilin_native_date_picker_readonly"
        run = await self.collect(resume_on=previous, resume_refusal=source)
        self.assertIsNone(run.error)
        details = {"observed_period": previous, "wanted_period": run.period, "refusal_reason": source}
        event, = [item for item in run.evidence if item["event"] == PAGE_PERIOD_REVIEW]
        self.assertEqual((event["dataset"], event["page_number"]), ("outside", 2))
        self.assertEqual({key: event[key] for key in details}, details)
        self.assertEqual([call[2] for call in run.report.calls], [1])
        self.assertEqual([(row["charged"], row["outcome"]) for row in run.requests], [(1, "finished")])
        self.assertEqual((run.task["status"], run.task["reason"]), ("failed", f"isolated:{PAGE_PERIOD_REVIEW}"))
        attempt = run.engine.ledger.last_attempt("collect")
        self.assertEqual((attempt["outcome"], attempt["reason"]), ("not_sent", PAGE_PERIOD_REVIEW))
        self.assertEqual(len(run.engine.archive.records("outside")), 1)
        self.assertEqual(run.engine.dataset_holds(), {})

    async def test_page_size_failures_isolate_only_the_resumed_period(self):
        for behavior, reason, expected_requests in (
                ("refused", "jilin_page_size_requires_review", [(1, "finished", None)]),
                ("loading", "jilin_page_size_not_set", [
                    (1, "finished", None), (0, "not_sent", "production_navigation_default_not_sent")]),
        ):
            with self.subTest(behavior=behavior):
                run = await self.collect(resume_size=behavior)
                self.assert_period_preparation_isolated(run, reason, expected_requests)
                self.assertEqual(len(run.report.preparations), 1)

    async def test_missing_numbered_page_isolates_period_before_formal_binding(self):
        reason = "jilin_native_page_target_unavailable"
        run = await self.collect(resume_on="2026-02-13", resume_page_failure=reason)
        self.assert_period_preparation_isolated(run, reason, [
            (1, "finished", None), (0, "not_sent", "production_preparation_default_not_sent"),
        ])

    async def test_overall_preparation_timeout_isolates_the_resumed_period_when_no_target_sent(self):
        run = await self.collect(resume_on="2026-02-13", resume_page_failure="timeout")
        self.assert_period_preparation_isolated(run, "production_page_preparation_timeout", [
            (1, "finished", None), (0, "not_sent", "production_preparation_default_not_sent"),
        ])

    async def test_bound_page_without_a_route_isolates_even_at_high_unsent_streak(self):
        other_period = "2026-02-11"

        def set_prior_streak(engine, gate):
            engine.state.write("unsent_streaks", {"outside": 4, "fixture": 2})
            engine.ledger.seed("outside", [other_period])

        run = await self.collect(resume_page_failure="no_request", before_page_two=set_prior_streak, tick_page_two=True)
        self.assertIsNone(run.error)
        self.assertEqual([(mode, page) for mode, _, page, _ in run.report.calls], [("prepare", 1), ("next", 2)])
        self.assertEqual([(row["charged"], row["outcome"]) for row in run.requests], [(1, "finished")])
        self.assertEqual((run.task["status"], run.task["reason"]), ("failed", f"isolated:{PAGE_PERIOD_REVIEW}"))
        self.assertEqual(run.engine.ledger.task("outside", other_period)["status"], "pending")
        self.assertEqual(run.engine.state.read("unsent_streaks"), {"outside": 4, "fixture": 2})
        self.assertEqual(run.engine.dataset_holds(), {})
        self.assertIsNone(run.engine.state.read("page_cursor"))
        original, = run.engine.archive.records("outside")
        self.assertTrue(run.engine.archive.verify(original))

    async def test_unknown_in_this_run_or_pending_in_any_run_refuses_isolation(self):
        for outcome, same_run, isolates in (("unknown", True, False), ("pending", False, False), ("unknown", False, True)):
            with self.subTest(outcome=outcome, same_run=same_run):
                def add_request_fact(engine, gate):
                    now = engine.clock()
                    engine.ledger.db.execute(
                        "INSERT INTO production_requests VALUES(?,99,NULL,?,?,1,?,'POST','/fixture-companion',NULL,NULL)",
                        (gate.log.run if same_run else "previous-run", now, None if outcome == "pending" else now, outcome),
                    )

                run = await self.collect(resume_page_failure="no_request", before_page_two=add_request_fact)
                if isolates:
                    self.assertIsNone(run.error)
                    self.assertEqual(run.task["status"], "failed")
                else:
                    self.assertEqual(run.error.code, "jilin_page_period_evidence_conflict")
                    self.assertEqual(run.task["status"], "pending")
                    self.assertEqual(run.engine.state.read("page_cursor")["page"], 2)

    async def test_ledger_rechecks_that_exact_target_wasnt_sent_before_isolating(self):
        def add_conflicting_target_fact(engine, gate):
            not_sent = engine.ledger.not_sent

            def settle(attempt, reason):
                now = engine.clock()
                engine.ledger.db.execute(
                    "INSERT INTO production_requests VALUES(?,99,?,?,?,1,'finished','POST',?,200,NULL)",
                    (gate.log.run, attempt, now, now, PATH),
                )
                not_sent(attempt, reason)

            engine.ledger.not_sent = settle

        run = await self.collect(resume_page_failure="no_request", before_page_two=add_conflicting_target_fact,
                                 tick_page_two=True)
        self.assertEqual(run.task["status"], "pending")
        self.assertEqual(run.engine.state.read("page_cursor")["page"], 2)
        block = run.engine.state.blocked()
        self.assertEqual((block["reason"], block["category"]), ("jilin_page_period_evidence_conflict", "unknown"))

    async def test_local_failure_without_unsent_flag_requires_proof_that_binding_never_happened(self):
        for bound in (False, True):
            with self.subTest(bound=bound):
                def fail_locally(engine, gate):
                    async def fail(native, request):
                        if bound:
                            gate.expect(gate.page, request)
                        raise Fault("component_missing", "local")

                    engine.transport.navigation.invoke = fail

                run = await self.collect(before_page_two=fail_locally)
                if bound:
                    self.assertEqual(run.error.code, "component_missing")
                    self.assertEqual(run.task["status"], "pending")
                else:
                    self.assert_period_preparation_isolated(run, "component_missing", [(1, "finished", None)])

    async def test_interval_budget_and_stop_deferrals_preserve_the_page_cursor(self):
        for code in ("production_pacing_wait", "handoff_request_budget_exhausted", "stop_all_requested"):
            with self.subTest(code=code):
                def defer(engine, gate):
                    engine.transport.navigation.invoke = AsyncMock(side_effect=Fault(code, "local", unsent=True))

                run = await self.collect(before_page_two=defer)
                self.assertEqual(run.error.code, code)
                self.assertEqual(run.task["status"], "pending")
                self.assertEqual(run.engine.state.read("page_cursor")["page"], 2)

    def assert_period_preparation_isolated(self, run, reason, expected_requests):
        self.assertIsNone(run.error)
        self.assertEqual([call[2] for call in run.report.calls], [1])
        self.assertEqual([(row["charged"], row["outcome"], row["reason"]) for row in run.requests], expected_requests)
        event, = [item for item in run.evidence if item["event"] == PAGE_PERIOD_REVIEW]
        self.assertEqual((event["dataset"], event["page_number"], event["refusal_reason"]), ("outside", 2, reason))
        self.assertEqual((run.task["status"], run.task["reason"]), ("failed", f"isolated:{PAGE_PERIOD_REVIEW}"))
        self.assertEqual(len(run.engine.archive.records("outside")), 1)
        self.assertIsNone(run.engine.state.blocked())
        self.assertEqual(run.engine.dataset_holds(), {})

    async def test_continuation_preserves_province_http_protection(self):
        for status in (401, 403, 412, 429):
            with self.subTest(status=status):
                run = await self.collect(status=status)
                self.assertEqual([call[2] for call in run.report.calls], [1, 2])
                self.assertEqual(run.error.code, f"observation_http_{status}")
                self.assertEqual(run.engine.state.blocked()["reason"], run.error.code)
                self.assertEqual(run.requests[-1]["http_status"], status)
                self.assertEqual([step["page_number"] for step in run.steps], [1])
                self.assertEqual(run.task["status"], "pending")

    async def test_ready_reply_before_evaluator_return_is_saved_without_replaying_page(self):
        run = await self.collect(race=True)
        self.assertIsNone(run.error)
        self.assertEqual([call[0] for call in run.report.calls], ["prepare", "prepare", "next"])
        self.assertEqual([call[2] for call in run.report.calls], [1, 2, 3])
        self.assertEqual((run.task["status"], run.task["reason"]), ("saved", "pages=3,records=23"))
        self.assertEqual([step["page_number"] for step in run.steps], [2, 3])

    async def test_late_leaf_default_is_refused_before_one_formal_send(self):
        run = await self.collect(total=3, delayed_default=PagerReport.emit_default)
        self.assertIsNone(run.error)
        self.assertEqual([call[2] for call in run.report.calls], [1])
        self.assertEqual([(route.continue_calls, route.abort_calls) for route in run.report.routes], [(0, 1), (1, 0)])
        self.assertEqual(run.report.charged_before_send, [(1, "pending")])
        self.assertEqual([(row["charged"], row["outcome"], row["reason"]) for row in run.requests],
                         [(0, "not_sent", "production_preparation_default_not_sent"), (1, "finished", None)])
        self.assertEqual([e["stage"] for e in run.evidence if e["event"] == "production_navigation_intent"], ["leaf"])
        self.assertEqual((run.task["status"], run.task["reason"]), ("saved", "pages=1,records=3"))

    async def test_preparation_from_other_frame_or_path_still_stops_before_send(self):
        async def other_frame(report):
            sibling = SimpleNamespace(page=report.page, url=report.url, is_detached=lambda: False)
            await report.emit_default(frame=sibling)

        async def other_path(report):
            await report.emit_default(path=OTHER_PATH)

        for default in (other_frame, other_path):
            with self.subTest(default=default.__name__):
                run = await self.collect(total=3, delayed_default=default)
                self.assertEqual(run.error.code, "sampling_data_before_call")
                self.assertEqual(run.report.calls, [])
                self.assertEqual([(route.continue_calls, route.abort_calls) for route in run.report.routes], [(0, 1)])
                self.assertEqual([(row["charged"], row["outcome"], row["reason"]) for row in run.requests],
                                 [(0, "not_sent", "sampling_data_before_call")])

    async def test_formal_binding_still_refuses_wrong_date_after_default_is_refused(self):
        run = await self.collect(total=3, wrong_date_page=1, delayed_default=PagerReport.emit_default)
        self.assertEqual([call[2] for call in run.report.calls], [1])
        self.assertEqual(run.error.code, "sampling_request_outside_scope")
        self.assertEqual([(route.continue_calls, route.abort_calls) for route in run.report.routes], [(0, 1), (0, 1)])
        self.assertEqual([(row["charged"], row["outcome"], row["reason"]) for row in run.requests],
                         [(0, "not_sent", "production_preparation_default_not_sent"),
                          (0, "not_sent", "sampling_request_outside_scope")])
        self.assertEqual(run.task["status"], "pending")
