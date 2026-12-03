"""Fixture-only checks for a Jilin attachment preflight."""

import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from pmos import production
from pmos import production_jilin_attachment as preflight
from pmos.browser.jilin_navigation import ATTACHMENT_HOME_DIAGNOSTIC_JS, COMPREHENSIVE, COMPREHENSIVE_HOME, JilinNavigation
from pmos.contracts import canonical
from pmos.faults import Fault


PERIOD = "2026-11-25"
SOURCE = "a" * 64


class JilinAttachmentPreflightTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.row = {"guid": "fixture-record", "title": "Fixture title", "operateDate": 1795356000000,
                    "attachment": json.dumps([{"id": "fixture-file", "name": "fixture.pdf"}])}
        self.plan = {"status": "pending", "period": PERIOD, "source_sha256": SOURCE,
                     "approval": preflight.APPROVAL, "max_listing_queries": 1, "max_downloads": 0}
        self.spec = SimpleNamespace(id=preflight.DATASET, request={"path": "/fixture/list", "pagination": {
            "page_size": preflight.PAGE_SIZE, "records": "data.list", "total": "data.total", "page": "args.1"}},
                                    source={}, response={"kind": "json"})
        self.spec.build = Mock(return_value={"args": [PERIOD, 1, preflight.PAGE_SIZE]})

    def test_only_matching_live_record_and_file_bind(self):
        for changed in ({"guid": "different"}, {"title": "Different title"},
                        {"attachment": [{"id": "fixture-file", "name": "different.pdf"}]},
                        {"attachment": [{"id": "fixture-file", "name": "fixture.pdf"}] * 2}):
            with self.subTest(changed=changed):
                with self.assertRaisesRegex(ValueError, "source_row_not_in_live_page"):
                    preflight._reference([self.row], [{**self.row, **changed}])
        reference, native = preflight._reference([self.row], [self.row])
        self.assertEqual(reference["attachment_index"], 0)
        self.assertEqual(native["fileId"], "fixture-file")
        self.assertNotIn("fixture-file", repr(reference))

    def test_pilot_receipt_requires_the_reserved_identity_and_attempt_scope(self):
        owner = SimpleNamespace(account_alias="fixture", state=Mock(), ledger=Mock(), task_identity=Mock())
        owner.state.read.return_value = {preflight.DATASET: self.plan}
        identity = preflight.identity_for(owner.account_alias, PERIOD, SOURCE)
        row = {"identity_key": identity.key, "identity_json": canonical(identity.document()).decode(),
               "outcome": "pending"}
        owner.ledger.db.execute.return_value.fetchone.return_value = row
        fact = production.ProductionEngine._snapshot_request_fact
        self.assertIs(fact(owner, self.spec, PERIOD, 1, 123, "fixture-run", 1, reply=True, attachment_source=SOURCE), row)
        parameters = owner.ledger.db.execute.call_args.args[1]
        self.assertEqual(parameters[3], preflight.SCOPE)
        with self.assertRaisesRegex(Fault, "jilin_attachment_preflight_fact_unproven"):
            fact(owner, self.spec, PERIOD, 1, 123, "fixture-run", 1, reply=True, attachment_source="b" * 64)
        with self.assertRaisesRegex(Fault, "jilin_snapshot_request_fact_unproven"):
            fact(owner, self.spec, PERIOD, 1, 123, "fixture-run", 1, reply=True)

    def test_binding_followup_requires_the_settled_preflight_with_no_title_control(self):
        ledger = Mock()
        prior = {**self.plan, "status": "completed", "attempt": 123, "listing_sha256": "b" * 64,
                 "reference": preflight._reference([self.row], [self.row])[0],
                 "controls": {"title_control_count": 0}}
        followup = preflight._binding_followup(ledger, prior, SOURCE, 123)
        self.assertEqual(preflight.scope_for(followup), preflight.BINDING_SCOPE)
        self.assertNotEqual(preflight.identity_for("fixture", PERIOD, SOURCE, 123).key,
                            preflight.identity_for("fixture", PERIOD, SOURCE).key)
        for changed in ({"status": "review"}, {"attempt": 124}, {"after_attempt": 122},
                        {"controls": {"title_control_count": 1}}):
            with self.subTest(changed=changed):
                with self.assertRaisesRegex(ValueError, "binding_followup_unverified"):
                    preflight._binding_followup(ledger, {**prior, **changed}, SOURCE, 123)
        ledger.db.execute.return_value.fetchone.return_value = None
        with self.assertRaisesRegex(ValueError, "binding_followup_unverified"):
            preflight._binding_followup(ledger, prior, SOURCE, 123)

    def test_detail_probe_requires_a_verified_binding_on_the_previous_listing(self):
        ledger = Mock()
        prior = {**self.plan, "status": "completed", "attempt": 124, "after_attempt": 123,
                 "listing_sha256": "b" * 64, "reference": preflight._reference([self.row], [self.row])[0],
                 "controls": {"title_control_count": 0, "row_click_bound": True}}
        followup = preflight._binding_followup(ledger, prior, SOURCE, 124, probe_detail=True)
        self.assertEqual(preflight.scope_for(followup), preflight.DETAIL_SCOPE)
        self.assertEqual(ledger.db.execute.call_args.args[1][3], preflight.BINDING_SCOPE)
        prior["controls"]["row_click_bound"] = False
        with self.assertRaisesRegex(ValueError, "binding_followup_unverified"):
            preflight._binding_followup(ledger, prior, SOURCE, 124, probe_detail=True)

    def test_home_probe_requires_the_settled_control_probe_with_no_detail(self):
        ledger = Mock()
        controls = {"reason": "attachment_detail_click_not_bound", "detail_control_count": 0,
                    "requests_not_sent": []}
        prior = {**self.plan, "status": "review", "attempt": 125, "after_attempt": 124,
                 "probe_detail": True, "use_control": True, "listing_sha256": "b" * 64,
                 "reference": preflight._reference([self.row], [self.row])[0], "controls": controls}
        followup = preflight._binding_followup(ledger, prior, SOURCE, 125, probe_home=True)
        self.assertEqual(preflight.scope_for(followup), preflight.HOME_SCOPE)
        self.assertEqual(ledger.db.execute.call_args.args[1][3], preflight.CONTROL_SCOPE)
        for changed in ({"detail_control_count": 1}, {"requests_not_sent": [{"path": "/fixture"}]}):
            with self.subTest(changed=changed):
                with self.assertRaisesRegex(ValueError, "binding_followup_unverified"):
                    preflight._binding_followup(ledger, {**prior, "controls": {**controls, **changed}},
                                                SOURCE, 125, probe_home=True)

    def test_home_initialization_followup_requires_its_prior_unsent_request(self):
        ledger = Mock()
        request = {"path": preflight.HOME_INITIALIZE_PATH, "method": "POST", "same_origin": True,
                   "main_frame": True, "query": {}, "outcome": "not_sent"}
        controls = {"reason": "attachment_home_controls_unverified", "home_clicked": True, "popup_requested": False,
                    "panel": {"view_count": 0}, "requests_not_sent": [request]}
        prior = {**self.plan, "status": "review", "attempt": 126, "after_attempt": 125, "probe_home": True,
                 "listing_sha256": "b" * 64, "reference": preflight._reference([self.row], [self.row])[0],
                 "controls": controls}
        followup = preflight._binding_followup(ledger, prior, SOURCE, 126, probe_home=True)
        self.assertEqual(preflight.scope_for(followup), preflight.HOME_READY_SCOPE)
        self.assertEqual(ledger.db.execute.call_args.args[1][3], preflight.HOME_SCOPE)
        for changed in ({"same_origin": False}, {"main_frame": False}, {"query": {"unexpected": []}}, {"outcome": "finished"}):
            with self.assertRaisesRegex(ValueError, "binding_followup_unverified"):
                preflight._binding_followup(ledger, {**prior, "controls": {**controls, "requests_not_sent": [
                    {**request, **changed}]}}, SOURCE, 126, probe_home=True)

    def test_home_retry_requires_no_previous_request_or_response(self):
        ledger = Mock(path=Path("fixture/ledger.sqlite3"))
        reference = preflight._reference([self.row], [self.row])[0]
        listing_sha256 = "b" * 64
        prior = {**self.plan, "status": "review", "attempt": 127, "after_attempt": 126, "probe_home": True,
                 "home_prepare": True, "max_listing_queries": 0, "reference": reference,
                 "prior_reference": reference, "prior_listing_sha256": listing_sha256,
                 "controls": {"header_count": 0, "panel": None, "ready": False,
                              "reason": "attachment_home_controls_unverified"}}
        ledger.db.execute.return_value.fetchall.return_value = [
            (126, preflight.HOME_SCOPE, "success", None, 200),
            (127, preflight.HOME_READY_SCOPE, "not_sent", "jilin_attachment_home_inspected", None),
        ]
        ledger.db.execute.return_value.fetchone.return_value = None
        with patch.object(preflight, "archived_responses", return_value={126: listing_sha256}) as archived:
            retry = preflight._binding_followup(ledger, prior, SOURCE, 127, probe_home=True)
            self.assertEqual(preflight.scope_for(retry), preflight.HOME_RETRY_SCOPE)
            self.assertEqual(retry["source_home_attempt"], 126)
            with self.assertRaisesRegex(ValueError, "binding_followup_unverified"):
                preflight._binding_followup(ledger, {**prior, "home_ready_retry": True}, SOURCE, 127, probe_home=True)
            archived.return_value[127] = "c" * 64
            with self.assertRaisesRegex(ValueError, "binding_followup_unverified"):
                preflight._binding_followup(ledger, prior, SOURCE, 127, probe_home=True)
            del archived.return_value[127]
            ledger.db.execute.return_value.fetchone.return_value = (1,)
            with self.assertRaisesRegex(ValueError, "binding_followup_unverified"):
                preflight._binding_followup(ledger, prior, SOURCE, 127, probe_home=True)

    def test_home_click_retry_requires_reviewed_entry_requests_only(self):
        ledger = Mock(path=Path("fixture/ledger.sqlite3"))
        attempt = preflight.HOME_CLICK_PREDECESSOR
        reference = preflight._reference([self.row], [self.row])[0]
        listing_sha256 = "b" * 64
        prior = {**self.plan, "status": "review", "attempt": attempt, "source_home_attempt": 126,
                 "probe_home": True, "home_prepare": True, "home_ready_retry": True,
                 "max_listing_queries": 0, "reference": reference, "prior_reference": reference,
                 "prior_listing_sha256": listing_sha256,
                 "controls": {"panel": None, "ready": False, "reason": "attachment_home_controls_unverified"}}
        attempts = [(126, preflight.HOME_SCOPE, "success", None, 200),
                    (attempt, preflight.HOME_RETRY_SCOPE, "not_sent", "jilin_attachment_home_inspected", None)]
        with patch.object(preflight, "archived_responses", return_value={126: listing_sha256}):
            ledger.db.execute.return_value.fetchall.side_effect = [attempts, [
                ("POST", preflight.HOME_INITIALIZE_PATH, 1, "finished", 200),
                ("POST", "/fixture/cancelled", 0, "not_sent", None),
            ]]
            retry = preflight._binding_followup(ledger, prior, SOURCE, attempt, probe_home=True)
            self.assertEqual(preflight.scope_for(retry), preflight.HOME_CLICK_SCOPE)
            self.assertEqual(retry["source_home_attempt"], 126)
            for request in (("POST", "/fixture/target", 1, "finished", 200),
                            ("POST", preflight.HOME_INITIALIZE_PATH, 1, "pending", None)):
                with self.subTest(request=request):
                    ledger.db.execute.return_value.fetchall.side_effect = [attempts, [request]]
                    with self.assertRaisesRegex(ValueError, "binding_followup_unverified"):
                        preflight._binding_followup(ledger, prior, SOURCE, attempt, probe_home=True)

    def test_home_panel_retry_requires_one_settled_latest_request(self):
        ledger = Mock(path=Path("fixture/ledger.sqlite3"))
        attempt = preflight.HOME_PANEL_PREDECESSOR
        reference = preflight._reference([self.row], [self.row])[0]
        listing_sha256 = "b" * 64
        prior = {**self.plan, "status": "review", "attempt": attempt, "source_home_attempt": 126,
                 "probe_home": True, "home_prepare": True, "home_click_retry": True,
                 "max_listing_queries": 0, "reference": reference, "prior_reference": reference,
                 "prior_listing_sha256": listing_sha256,
                 "controls": {"header_count": 1, "catalogue_home_count": 1, "home_control_count": 1,
                              "home_control_ready": True, "home_clicked": True, "popup_requested": False,
                              "panel": {"view_count": 0}, "ready": False,
                              "reason": "attachment_home_controls_unverified"}}
        attempts = [(126, preflight.HOME_SCOPE, "success", None, 200),
                    (attempt, preflight.HOME_CLICK_SCOPE, "not_sent", "jilin_attachment_home_inspected", None)]
        latest = ("POST", preflight.HOME_LATEST_PATH, 1, "finished", 200)
        with patch.object(preflight, "archived_responses", return_value={126: listing_sha256}):
            ledger.db.execute.return_value.fetchall.side_effect = [attempts, [latest]]
            retry = preflight._binding_followup(ledger, prior, SOURCE, attempt, probe_home=True)
            self.assertEqual(preflight.scope_for(retry), preflight.HOME_PANEL_SCOPE)
            for requests in ([], [latest, latest], [latest, ("POST", "/fixture/download", 1, "finished", 200)]):
                with self.subTest(requests=requests):
                    ledger.db.execute.return_value.fetchall.side_effect = [attempts, requests]
                    with self.assertRaisesRegex(ValueError, "binding_followup_unverified"):
                        preflight._binding_followup(ledger, prior, SOURCE, attempt, probe_home=True)

    def test_home_search_followup_refuses_if_the_original_search_sent(self):
        attempt = preflight.HOME_SEARCH_VERIFY_PREDECESSOR
        reason = "attachment_home_download_action_unbound"
        reference = preflight._reference([self.row], [self.row])[0]
        prior = {**self.plan, "status": "review", "reason": reason, "attempt": attempt,
                 "home_prepare": True, "probe_home": True, "home_search_retry": True, "source_home_attempt": 126,
                 "reference": reference, "prior_reference": reference, "prior_listing_sha256": "b" * 64,
                 "controls": {"search": {"search_clicked": True, "matching_rows": None, "matching_row_actions": None}}}
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        db.executescript("CREATE TABLE attempts(id,dataset,kind,period,scope,outcome,reason); "
                         "CREATE TABLE production_requests(attempt_id,run,sequence,path,charged,outcome,http_status)")
        db.execute("INSERT INTO attempts VALUES (?,?,?,?,?,?,?)", (attempt, preflight.DATASET, "collect", PERIOD,
                   preflight.HOME_SEARCH_SCOPE, "not_sent", "jilin_attachment_home_inspected"))
        db.execute("INSERT INTO production_requests VALUES (?,?,?,?,?,?,?)", (attempt, "fixture", 1,
                   preflight.HOME_LATEST_PATH, 1, "finished", 200))
        ledger = SimpleNamespace(db=db, path=Path("fixture/ledger.sqlite3"))
        event = {"official_attempt_id": attempt, "run": "fixture", "sequence": 1, "event": "business_request",
                 "navigation_stage": "attachment_home"}
        with (patch.object(preflight, "archived_responses", return_value={126: "b" * 64}),
              patch("pmos.production_jilin_review._jsonl", return_value=[(1, event)])):
            result = preflight._binding_followup(ledger, prior, SOURCE, attempt, probe_home=True)
            self.assertEqual(preflight.scope_for(result), preflight.HOME_SEARCH_VERIFY_SCOPE)
            event["navigation_stage"] = "attachment_home_search"
            with self.assertRaisesRegex(ValueError, "binding_followup_unverified"):
                preflight._binding_followup(ledger, prior, SOURCE, attempt, probe_home=True)

    async def test_title_search_admits_only_one_native_request_with_the_source_title(self):
        origin = "https://fixture.test"
        page = Mock()
        frame = SimpleNamespace(url=origin + COMPREHENSIVE, page=page, is_detached=lambda: False)
        page.main_frame = frame
        gate = SimpleNamespace(stage="attachment_home_search", navigation_request={preflight.HOME_SEARCH: "Fixture"},
                               closed=False, passive=False, refusal=None, origin=origin, page=page,
                               attachment_home_paths=set(), record=Mock(), _abort=AsyncMock())
        request = SimpleNamespace(url=origin + preflight.HOME_LATEST_PATH, frame=frame, method="POST",
                                  resource_type="xhr", post_data_json={"data": {"title": "Another"}}, post_data=None)
        route = SimpleNamespace(request=request)
        handle = production.ProductionGate._comprehensive_navigation_business
        with patch.object(production.ObserveGate, "_business", new_callable=AsyncMock) as admit:
            await handle(gate, route, {}, 1)
            request.post_data_json = {"data": {"title": "Fixture"}}
            await handle(gate, route, {}, 2)
            await handle(gate, route, {}, 3)
        admit.assert_awaited_once_with(gate, route, {}, 2)
        self.assertEqual(gate._abort.await_count, 2)

    async def test_home_panel_uses_only_a_unique_visible_native_frame(self):
        origin = "https://fixture.test"
        panel = {"view_count": 0, "latest_label_count": 1, "title_inputs": 1,
                 "search_controls": 1, "panel_bound": True}
        main = SimpleNamespace(url=origin + COMPREHENSIVE, is_detached=lambda: False,
                               evaluate=AsyncMock(return_value={"view_count": 0, "latest_label_count": 0}))
        child = SimpleNamespace(url=origin + COMPREHENSIVE_HOME, is_detached=lambda: False,
                                frame_element=AsyncMock(return_value=SimpleNamespace(is_visible=AsyncMock(return_value=True))),
                                evaluate=AsyncMock(return_value=panel))
        hidden = SimpleNamespace(**vars(child))
        hidden.frame_element = AsyncMock(return_value=SimpleNamespace(is_visible=AsyncMock(return_value=False)))
        hidden.evaluate = AsyncMock()
        page = SimpleNamespace(main_frame=main, frames=[main, child, hidden])
        navigation = JilinNavigation(page, SimpleNamespace(origin=origin, policy=SimpleNamespace(request_timeout_seconds=5)), Mock())
        output = await navigation._rendered_attachment_home()
        self.assertEqual((output["frame_count"], output["latest_label_count"], output["panel_bound"]), (2, 1, True))
        hidden.evaluate.assert_not_awaited()
        main.evaluate.return_value = panel
        self.assertNotIn("latest_label_count", await navigation._rendered_attachment_home())

    @unittest.skipUnless(shutil.which("node"), "Node is required for the offline DOM fixture")
    def test_home_panel_binds_a_rendered_title_field_through_its_native_label(self):
        fixture = r"""
const visible = () => [1];
global.getComputedStyle = () => ({visibility: 'visible'});
const title = {innerText: '标题：', getClientRects: visible};
const input = {labels: [title], type: 'text', getClientRects: visible, getAttribute: () => null, closest: () => null};
const search = {innerText: '搜索', getClientRects: visible, hasAttribute: () => false};
const download = {innerText: '下载附件', getClientRects: visible, hasAttribute: () => false};
const home = {getClientRects: visible, innerText: '最新信息', childElementCount: 0, closest: () => null};
const panel = {querySelectorAll: selector => ({'button,[role=button]': [search, download], 'tbody tr': [home],
  'input': [input], 'a,button,[role=button],[download]': [search, download]})[selector] || []};
home.parentElement = panel;
global.document = {querySelector: () => null, body: {querySelectorAll: () => [home]}};
panel.parentElement = document.body;
console.log(JSON.stringify(inspect({inspectRendered: true})));
"""
        run = subprocess.run(["node", "-"], input=f"const inspect = ({ATTACHMENT_HOME_DIAGNOSTIC_JS});\n" + fixture,
                             text=True, capture_output=True, check=True, timeout=5)
        panel = json.loads(run.stdout)
        self.assertEqual((panel["panel_bound"], panel["title_inputs"], panel["download_controls"]), (True, 1, 1))

    def test_single_home_click_probe_waits_for_active_filter_but_precedes_new_round(self):
        engine = object.__new__(production.ProductionEngine)
        engine.province, engine.instance = SimpleNamespace(id="jilin"), Path("fixture")
        engine._cursor_task, engine.ledger, engine.state = Mock(return_value=None), Mock(), Mock()
        active = {"dataset": "JL272", "period": PERIOD, "scope": "fixture-filter"}
        click = {"dataset": preflight.DATASET, "period": PERIOD, "scope": preflight.HOME_CLICK_SCOPE}
        plans = {preflight.DATASET: {**self.plan, "probe_home": True, "home_click_retry": True}}
        engine.state.read.side_effect = lambda name, fallback=None: plans if name == preflight.STATE else fallback
        with patch.object(production.filter_trials, "cutover_waiting", return_value=False) as cutover, \
                patch.object(production.day_recollects, "pending_task", return_value=None), \
                patch.object(production.filter_trials, "pending_task", return_value=active) as filters:
            self.assertEqual(production.ProductionEngine._next_sendable(engine, [self.spec]), (active, set()))
            filters.assert_called_with(engine, [self.spec], started_only=True)
            filters.return_value = None
            self.assertEqual(production.ProductionEngine._next_sendable(engine, [self.spec]), (click, set()))
            cutover.return_value = True
            self.assertEqual(production.ProductionEngine._next_sendable(engine, [self.spec]), (None, set()))

    async def test_preflight_only_queries_the_listing_and_inspects_the_matching_row(self):
        plans = {preflight.DATASET: self.plan}
        engine = SimpleNamespace(account_alias="fixture", state=Mock(), ledger=Mock(), transport=Mock(),
                                 _sized=Mock(return_value=self.spec), request=AsyncMock())
        engine.state.read.return_value = plans
        engine.state._edit_state_map = lambda name: patch.dict(plans)
        engine.ledger.db.execute.return_value.fetchone.return_value = None
        engine.request.return_value = SimpleNamespace(response=SimpleNamespace(
            body=json.dumps({"data": {"list": [self.row]}}).encode(), operation={"jilin_snapshot_page": {"attempt_id": 123}}))
        engine.transport.navigation.inspect_attachment_row = AsyncMock(return_value={"ready": True})
        with patch.object(preflight, "_source_rows", return_value=[self.row]), \
                patch.object(preflight, "navigation_plan", return_value={"dataset": preflight.DATASET}), \
                patch.object(preflight.periods, "today", return_value=SimpleNamespace(isoformat=lambda: PERIOD)):
            await preflight.collect(engine, self.spec, PERIOD)
        engine.request.assert_awaited_once()
        self.assertEqual(engine.request.await_args.args[1][preflight.MARKER], SOURCE)
        self.assertEqual(engine.request.await_args.kwargs["scope"], preflight.SCOPE)
        engine.transport.navigation.inspect_attachment_row.assert_awaited_once()
        self.assertEqual(engine.state.event.call_args.kwargs["status"], "completed")
        self.assertEqual(engine.state.event.call_args.kwargs["attempt"], 123)

    async def test_initialized_home_settles_without_a_listing_response(self):
        reference = preflight._reference([self.row], [self.row])[0]
        plan = {**self.plan, "probe_home": True, "home_prepare": True, "max_listing_queries": 0,
                "prior_reference": reference, "after_attempt": 126}
        plans = {preflight.DATASET: plan}
        controls = {"ready": True, "panel": {"title_inputs": 1, "search_controls": 1}}
        fault = Fault("jilin_attachment_home_inspected", "local", unsent=True, detail={"controls": controls})
        engine = SimpleNamespace(account_alias="fixture", state=Mock(), ledger=Mock(), transport=Mock(),
                                 _sized=Mock(return_value=self.spec), request=AsyncMock(side_effect=fault))
        engine.state.read.return_value = plans
        engine.state._edit_state_map = lambda name: patch.dict(plans)
        engine.ledger.db.execute.return_value.fetchone.side_effect = [None, {"id": 127}]
        with patch.object(preflight, "_source_rows", return_value=[self.row]), \
                patch.object(preflight.periods, "today", return_value=SimpleNamespace(isoformat=lambda: PERIOD)):
            await preflight.collect(engine, self.spec, PERIOD, preflight.HOME_READY_SCOPE)
            engine.state.event.assert_called_once_with("jilin_attachment_preflight_settled", dataset=preflight.DATASET,
                                                       period=PERIOD, attempt=127, reference=reference, controls=controls,
                                                       status="completed", reason=None)
        self.assertEqual(engine.request.await_args.kwargs["scope"], preflight.HOME_READY_SCOPE)
        self.assertTrue(engine.request.await_args.args[1][preflight.HOME_PREPARE])
