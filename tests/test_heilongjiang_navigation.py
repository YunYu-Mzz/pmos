"""Offline navigation and query binding tests. All page identities are synthetic."""
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from pmos.browser.heilongjiang_navigation import (
    ACTIVE_JS, COMPREHENSIVE, DISCLOSURE_TREE_JS, OPEN_DISCLOSURE_JS, OPEN_JS, PORTAL, REPORT_READY_JS,
    REPORT_SELECTION_DIAGNOSTIC_JS, TREE_JS, HeilongjiangNavigation, same_route,
)
from pmos.browser.sampling import _matches
from pmos.faults import Fault
from pmos.paging import apply
from pmos.production_recheck import has_period_matcher, period_matcher
from pmos.province_registry import OPTION_LIST_EMPTY_FAULT, registration
from pmos.production_accounting import dated_option_list, scoped_option_binding
from pmos.spec import DatasetSpec, SpecError, load_all
from provinces.heilongjiang.large_table_options import build_production_spec as build_large_spec
from provinces.heilongjiang.small_table_options import build_candidate, build_production_spec
from observation_helpers import Request, Response, Route
from test_production_review import PAGE_CLICK, PERIOD, PREPARE_SCRIPT, ProductionRouteFixture, ReviewFixture

PROVINCE = Path(__file__).resolve().parents[1] / 'provinces' / 'heilongjiang'
ORIGIN = 'https://fixture.invalid'


class HeilongjiangDateOptionGateTests(ProductionRouteFixture):
    async def bind_hl014(self):
        source = DatasetSpec.load(PROVINCE / 'datasets/HL014.json')
        fixture = ReviewFixture(self, dataset=source.id, target_path=source.request['path'])
        request = deepcopy(source.request)
        request['prepare'][0]['script'] = fixture.spec.request['prepare'][0]['script']
        fixture.spec = replace(fixture.spec, request=request)
        fixture.spec.save()
        engine, gate, behavior = await self.bind(fixture, default=True)
        engine.policy = replace(engine.policy, response_interval_seconds=0)
        gate.interval = 0
        behavior.preparation_path = fixture.path + 'NameList'
        return fixture, engine, gate, behavior

    async def test_hl014_empty_dated_list_defers_without_unsent_streak(self):
        fixture, engine, gate, behavior = await self.bind_hl014()
        behavior.error = OPTION_LIST_EMPTY_FAULT
        async with gate:
            await engine.tick()
        task = engine.ledger.task(fixture.dataset, PERIOD)
        self.assertEqual((task['status'], task['reason']), ('deferred', 'option_list_empty'))
        attempt = engine.ledger.last_attempt('collect')
        self.assertEqual((attempt['outcome'], attempt['reason']), ('not_sent', OPTION_LIST_EMPTY_FAULT))
        receipt, = engine.ledger.db.execute('SELECT * FROM production_option_list_deferrals')
        self.assertEqual((receipt['attempt_id'], receipt['target_path']), (attempt['id'], fixture.path))
        body = (fixture.instance / 'evidence' / receipt['response_sha256']).read_bytes()
        self.assertEqual(json.loads(body), {'status': 0, 'data': []})
        self.assertEqual(sha256(body).hexdigest(), receipt['response_sha256'])
        self.assertFalse(engine.ledger.consumed_identity(fixture.identity.key))
        self.assertEqual(behavior.sent, [PAGE_CLICK, behavior.preparation_path])
        self.assertEqual(engine.dataset_holds(), {})
        self.assertIsNone(engine.state.read('unsent_streaks'))
        self.assertIsNone(engine.state.blocked())

    async def test_hl014_nonempty_dated_list_allows_only_the_prepared_target(self):
        fixture, engine, gate, behavior = await self.bind_hl014()
        behavior.error = None
        behavior.preparation_data = [{'NAME': 'synthetic first'}, {'NAME': 'synthetic second'}]

        async def target():
            await behavior.wire(fixture.path, body={'date': PERIOD, 'name': 'synthetic first'})

        behavior.component_wire = target
        async with gate:
            await engine.tick()
        self.assertEqual(engine.ledger.task(fixture.dataset, PERIOD)['status'], 'saved')
        self.assertEqual(engine.ledger.last_attempt('collect')['outcome'], 'success')
        self.assertEqual(behavior.sent, [PAGE_CLICK, behavior.preparation_path, fixture.path])
        self.assertEqual(behavior.last_request['_pmos_period_matcher'], {'date': PERIOD})

    async def test_precise_option_list_is_charged_during_preparation_then_target_is_bound(self):
        fixture = ReviewFixture(self)
        engine, gate, behavior = await self.bind(fixture, default=True)
        page = gate.page
        evaluate = page.evaluate
        path = fixture.path + 'DataNameList'
        behavior.error = None

        async def prepare(script, args=None):
            if script == PREPARE_SCRIPT:
                self.assertIsNone(gate.stage)
                self.assertIsNone(gate.operation)
                answer = Response(status=200, payload={'status': 0, 'data': [{'dataName': 'fixture choice'}]})
                answer.headers = {'content-type': 'application/json'}
                request = Request(fixture.province.origin + path, response=answer)
                request.frame = page
                await page.context.handler(Route(request, before=lambda: behavior.sent.append(path)))
                self.assertFalse(gate.target_sent)
            return await evaluate(script, args)

        page.evaluate = prepare
        async with gate:
            await engine.tick()
        self.assertEqual(behavior.sent, [PAGE_CLICK, path, fixture.path])
        self.assertEqual(engine.ledger.last_attempt('collect')['outcome'], 'success')
        rows = engine.ledger.db.execute('SELECT path, charged, outcome FROM production_requests ORDER BY sequence')
        self.assertEqual([tuple(row) for row in rows], [
            (PAGE_CLICK, 1, 'finished'), (fixture.path, 0, 'not_sent'),
            (path, 1, 'finished'), (fixture.path, 1, 'finished'),
        ])


class HeilongjiangNavigationTests(unittest.IsolatedAsyncioTestCase):
    def test_large_scopes_bind_native_choices_and_keep_default(self):
        for dataset in ('HL022', 'HL030', 'HL024', 'HL025', 'HL062', 'HL063'):
            with self.subTest(dataset=dataset):
                channel = dataset in ('HL022', 'HL030')
                values = [f'fixture-{i}' for i in range(113 if channel else 705)]
                options = {'data_types': ['fixture A', 'fixture B']} if channel else {}
                spec = build_large_spec(dataset, values, **options)
                base = DatasetSpec.load(PROVINCE / 'datasets' / f'{dataset}.json')
                day = '2026-11-20'
                self.assertEqual(spec.build(day), base.build(day))
                self.assertEqual(len(spec.scope_index()), 227 if channel else 706)
                _, scope = spec.scope_items()[-1]
                request = spec.build(day, scope)
                args = request['prepare'][0]['args']
                self.assertEqual(request['match_request_body'], {**base.build(day)['match_request_body'], **scope})
                if channel:
                    self.assertEqual(args['prepareChannelScope'], scope)
                    self.assertIsNone(scoped_option_binding(request, day, scope))
                else:
                    self.assertEqual(scoped_option_binding(request, day, scope), args)
                    if dataset == 'HL063':
                        listed = dated_option_list(args, request['path'], day)
                        self.assertEqual((listed['field'], listed['value']), ('NAME', values[-1]))

    async def test_directory_audit_binds_the_stable_mount_after_navigation(self):
        nav, request, frame, events = self._portal_fixture(load_leaf=True)
        request['_heilongjiang_navigation']['query_hook'] = True
        nav.gate.uses_query_hook = lambda actual: actual is request
        nav.gate.query_report_ready = lambda f, r, epoch, mount, pager: events.append(('proof', f, r, mount, pager))
        frame.evaluate.side_effect = [True, {'mount': 'temporary', 'pager': None},
                                      {'mount': 'stable', 'pager': None},
                                      {'mount': 'stable', 'pager': {'page': 1, 'size': 20}}]
        nav.timeout = 1
        with patch.object(nav, '_check', new_callable=AsyncMock):
            self.assertIs(await nav.ensure_frame(request), frame)
        self.assertEqual(events[-1], ('proof', frame, request, 'stable', {'page': 1, 'size': 20}))
        self.assertEqual(len([event for event in events if isinstance(event, tuple)]), 1)

    def test_small_table_release_overlay_retains_default_and_binds_older_scoped_periods(self):
        known_day, historical_day = '2026-11-19', '2026-01-02'
        for dataset in ('HL002', 'HL006', 'HL042', 'HL046', 'HL051', 'HL052', 'HL060'):
            with self.subTest(dataset=dataset):
                base = DatasetSpec.load(PROVINCE / 'datasets' / f'{dataset}.json')
                spec = build_production_spec(dataset, known_day, ['fixture {B}', 'fixture A'])
                self.assertIsNone(spec.path)
                self.assertEqual((spec.status, spec.period, spec.history), (base.status, base.period, base.history))
                self.assertEqual(spec.build(historical_day, spec.scope_values('')), base.build(historical_day))
                self.assertEqual(spec.source['decoder_contract'], base.source['decoder_contract'])
                for _, scope in spec.scope_items():
                    request = spec.build(historical_day, scope)
                    binding = scoped_option_binding(request, historical_day, scope)
                    self.assertIsNotNone(binding)
                    if dataset not in ('HL002', 'HL006', 'HL042'):
                        self.assertIsNotNone(dated_option_list(binding, request['path'], historical_day))
                    else:
                        self.assertNotIn('dateOptionListPath', binding)
                if dataset == 'HL060':
                    reviewed = spec.source['scoped_decoder_contract']['reviewed_profile']
                    self.assertEqual(reviewed['profiles'][reviewed['menus'][dataset]]['choice_field'], 'NAME')

    def test_small_table_candidates_bind_date_and_exact_wire_option_without_replacing_default(self):
        day = '2026-11-19'
        registry = registration('heilongjiang')
        for dataset, wire in {'HL002': 'sysName', 'HL006': 'name', 'HL042': 'name', 'HL046': 'name',
                              'HL051': 'dataName', 'HL052': 'dataName', 'HL060': 'name'}.items():
            with self.subTest(dataset=dataset):
                spec = build_candidate(dataset, day, ['fixture A', 'fixture {B}'])
                self.assertEqual(spec.status, 'candidate')
                self.assertEqual(spec.period['start'], day)
                self.assertEqual(spec.period['end'], day)
                self.assertEqual(registry.plan(spec)['dataset'], dataset)
                key, _ = spec.scope_items()[1]
                scope = spec.scope_values(key)
                req = spec.build(day, scope)
                self.assertEqual(req['prepare'][0]['args']['prepareOptionValue'], 'fixture {B}')
                required = period_matcher(registry, spec, day, scope)
                self.assertEqual(required[wire], 'fixture {B}')
                self.assertIn(day, required.values())
                req['_pmos_period_matcher'] = required
                frame = object()
                for supplied, matches in [('fixture {B}', True), ('fixture A', False), (None, False)]:
                    wire_request = SimpleNamespace(url=ORIGIN + req['path'], method=req['method'],
                        post_data_json={**required, wire: supplied})
                    self.assertEqual(_matches(wire_request, frame, frame, req), matches)
                wire_request = SimpleNamespace(url=ORIGIN + req['path'], method=req['method'],
                    post_data_json={key: '2026-01-02' if value == day else value for key, value in required.items()})
                self.assertFalse(_matches(wire_request, frame, frame, req))
        for values in ([], ['same', 'same'], ['  '], [True]):
            with self.assertRaisesRegex(SpecError, 'option_values_invalid'):
                build_candidate('HL002', day, values)

    def test_route_rejects_other_origin_and_prefix_matches(self):
        self.assertTrue(same_route(ORIGIN + COMPREHENSIVE + '?v=1', COMPREHENSIVE, ORIGIN))
        for url in ('https://other.invalid' + COMPREHENSIVE, ORIGIN + COMPREHENSIVE + 'Other'):
            self.assertFalse(same_route(url, COMPREHENSIVE, ORIGIN))

    def test_rendered_specs_preserve_query_arguments(self):
        gate = registration('heilongjiang')
        dated_options = {'HL044', 'HL045', 'HL047', 'HL048', 'HL049', 'HL050', 'HL051', 'HL052'}
        for spec in load_all(PROVINCE / 'datasets').values():
            with self.subTest(dataset=spec.id):
                plan = gate.plan(spec)
                self.assertEqual(plan['dataset'], spec.id)
                kind = spec.period['kind']
                period = '2032-08' if kind == 'month' else '2032-08-09'
                query = spec.build(period)
                args = query['prepare'][0]['args']
                suffix, field = (('DataNameList', 'dataName') if spec.id in dated_options else
                                 ('NameList', 'NAME') if spec.id in {'HL014', 'HL061', 'HL063'} else (None, None))
                expected_list = spec.request['path'] + suffix if suffix else None
                self.assertEqual(args.get('dateOptionListPath'), expected_list)
                self.assertEqual(args.get('dateOptionValueField'), field)
                self.assertEqual(query['args'], [args['preparePeriod'], 1, args['preparePageSize']])
                self.assertEqual(has_period_matcher(spec), kind in ('day', 'month'))
                if kind in ('day', 'month'):
                    self.assertTrue(args['dateLabels'])
                    matcher = period_matcher(gate, spec, period, {})
                    expected_wire_period = period.replace('-', '') if kind == 'month' else period
                    self.assertEqual(set(matcher.values()), {expected_wire_period})
                    self.assertTrue(set(matcher) <= {'date', 'mdate'})
                    query['_pmos_period_matcher'] = matcher
                    frame = object()
                    request = SimpleNamespace(url=ORIGIN + query['path'], method=query['method'],
                                              post_data_json=dict(matcher))
                    self.assertTrue(_matches(request, frame, frame, query))
                    for field in matcher:
                        request.post_data_json = {**matcher, field: '2032-07' if kind == 'month' else '2032-08-08'}
                        self.assertFalse(_matches(request, frame, frame, query), field)
                if plan['paginated']:
                    self.assertEqual(apply(query, spec.request['pagination'], 2)['args'][1:], [2, args['preparePageSize']])

    def test_trial_queries_reject_wrong_date_or_page_on_the_same_endpoint(self):
        specs = load_all(PROVINCE / 'datasets')
        gate = registration('heilongjiang')
        date = '2032-08-09'
        bound_frame = object()
        daily = specs['HL021'].build(date)
        daily['_pmos_period_matcher'] = period_matcher(gate, specs['HL021'], date, {})
        request = SimpleNamespace(url=ORIGIN + daily['path'], method='POST', post_data_json={'date': date})
        self.assertTrue(_matches(request, bound_frame, bound_frame, daily))
        self.assertFalse(_matches(request, object(), bound_frame, daily))
        request.post_data_json = {'date': '2032-08-08'}
        self.assertFalse(_matches(request, bound_frame, bound_frame, daily))

        directory = specs['HL236']
        plan = gate.plan(directory)
        self.assertEqual(plan['binding']['periodKind'], 'snapshot')
        self.assertIsNone(period_matcher(gate, directory, date, {}))
        page = apply(directory.build(date), directory.request['pagination'], 3)
        for key, value in zip(plan['binding']['wirePageFields'], page['args'][1:]):
            page.setdefault('match_request_body', {})[key] = value
        request = SimpleNamespace(url=ORIGIN + page['path'], method='POST', post_data_json={
            'data': {}, 'pageInfo': {'pageNum': 3, 'pageSize': 20},
        })
        self.assertTrue(_matches(request, bound_frame, bound_frame, page))
        for field, wrong in (('pageNum', 1), ('pageNum', '3'), ('pageSize', 10)):
            with self.subTest(field=field, wrong=wrong):
                request.post_data_json['pageInfo'] = {'pageNum': 3, 'pageSize': 20, field: wrong}
                self.assertFalse(_matches(request, bound_frame, bound_frame, page))

    async def test_disclosure_selects_identity_under_gate_and_uses_native_frame(self):
        menu = {'id': 'fixture-menu', 'path': ['disclosure', 'Fixture']}
        other = dict(menu, id='other-menu')
        fixture_route = ORIGIN + COMPREHENSIVE
        frame = SimpleNamespace(url=fixture_route, evaluate=AsyncMock(return_value=True), is_detached=lambda: False)
        events = []
        active = False

        async def evaluate(script, args=None):
            nonlocal active
            if script == DISCLOSURE_TREE_JS:
                return {'menus': [other, menu]}
            if script == ACTIVE_JS:
                self.assertEqual(args['menuId'], 'fixture-menu')
                return active
            if script == OPEN_DISCLOSURE_JS:
                self.assertEqual(events[-1], 'open:leaf')
                self.assertEqual(args, menu)
                active = True
                return {'opened': True}

        @asynccontextmanager
        async def gate_stage(stage, request):
            events.append('open:' + stage)
            yield
            events.append('close:' + stage)

        page = SimpleNamespace(url=fixture_route, frames=[frame], main_frame=frame,
                               evaluate=evaluate, is_closed=lambda: False)
        province = SimpleNamespace(origin=ORIGIN, policy=SimpleNamespace(request_timeout_seconds=0.1))
        gate = SimpleNamespace(inflight=False, navigation=gate_stage)
        nav = HeilongjiangNavigation(page, province, gate)
        plan = {'path': menu['path'], 'menu_sha256': sha256(menu['id'].encode()).hexdigest(),
                'disclosure': True, 'entry': COMPREHENSIVE,
                'binding': {'wirePageFields': ['pageInfo.pageNum', 'pageInfo.pageSize'], 'queryText': 'Query'}}
        req = {'frame': COMPREHENSIVE, 'args': [None, 3, 20], '_heilongjiang_navigation': plan}
        with patch.object(nav, '_check', new_callable=AsyncMock):
            self.assertIs(await nav.ensure_frame(req), frame)
            self.assertEqual(events, ['open:leaf', 'close:leaf'])
            self.assertEqual(req['match_request_body'], {'pageInfo.pageNum': 3, 'pageInfo.pageSize': 20})
            plan['menu_sha256'] = '0' * 64
            with self.assertRaisesRegex(Fault, 'menu_not_loaded'):
                await nav.ensure_frame(req)

    async def test_portal_opens_visible_folder_and_leaf_after_matching_permission(self):
        directory = {'id': 'fixture-dir', 'path': ['Folder'], 'source': 'loaded_component_or_router'}
        menu = {'id': 'fixture-leaf', 'path': ['Folder', 'Report'], 'source': 'loaded_component_or_router'}
        dom = {'source': 'loaded_navigation_dom', 'route_requires_click': True, 'id': None, 'route': None}
        clicks = []

        async def evaluate(script, item=None):
            if script == TREE_JS:
                return {'menus': [menu, directory, {**dom, 'path': ['Folder']},
                                  *([{**dom, 'path': ['Report']}] if clicks else [])]}
            self.assertEqual(script, OPEN_JS)
            self.assertIsNone(item['id'])
            self.assertEqual(item['is_directory'], item['path'] == ['Folder'])
            return {'opened': True, 'native_selector': item['path'][0]}

        def locator(selector):
            async def click(*, timeout):
                clicks.append(selector)
            return SimpleNamespace(click=click)

        page = SimpleNamespace(evaluate=evaluate, locator=locator)
        province = SimpleNamespace(origin=ORIGIN, policy=SimpleNamespace(request_timeout_seconds=0.1))
        nav = HeilongjiangNavigation(page, province, SimpleNamespace())
        plan = {'path': menu['path'], 'menu_sha256': sha256(menu['id'].encode()).hexdigest(), 'disclosure': False}
        with patch.object(nav, '_check', new_callable=AsyncMock):
            await nav._open_menu(plan, *(await nav._menu(plan)))
        self.assertEqual(clicks, ['Folder', 'Report'])
        plan['menu_sha256'] = '0' * 64
        self.assertIsNone(await nav._menu(plan))

    async def test_partial_portal_reloads_under_entry_gate_before_clicking_leaf(self):
        nav, req, frame, events = self._portal_fixture(load_leaf=True)
        with patch.object(nav, '_check', new_callable=AsyncMock):
            self.assertIs(await nav.ensure_frame(req), frame)
            self.assertIs(await nav.ensure_frame(req), frame)
        self.assertEqual(events, ['entry', 'reentry-intent', 'reload', 'leaf', 'click'])

    async def test_missing_portal_leaf_does_not_trigger_second_reload_in_same_worker(self):
        nav, req, _, events = self._portal_fixture(load_leaf=False)
        with patch.object(nav, '_check', new_callable=AsyncMock):
            for dataset in ('HL900', 'HL901'):
                req['_heilongjiang_navigation']['dataset'] = dataset
                with self.assertRaisesRegex(Fault, 'heilongjiang_menu_open_failed'):
                    await nav.ensure_frame(req)
        self.assertEqual(events, ['entry', 'reentry-intent', 'reload'])

    async def test_selected_report_waits_for_late_query_button(self):
        nav, req, frame, _ = self._portal_fixture(load_leaf=True)
        nav.timeout = 0.75
        frame.evaluate.side_effect = [False, True]
        with patch.object(nav, '_check', new_callable=AsyncMock):
            self.assertIs(await nav.ensure_frame(req), frame)
        binding = {**req['_heilongjiang_navigation']['binding'], 'queryAudit': False, 'diagnose': False}
        self.assertEqual([call.args for call in frame.evaluate.await_args_list],
                         [(REPORT_READY_JS, binding)] * 2)

    async def test_portal_content_timeout_reports_actual_readiness_gate_without_another_click(self):
        nav, request, frame, events = self._portal_fixture(load_leaf=True)
        nav.timeout = 0.05

        async def evaluate(script, args):
            if script == REPORT_SELECTION_DIAGNOSTIC_JS:
                return {'loading_mask_visible': False}
            self.assertEqual(script, REPORT_READY_JS)
            return 'query_button_missing' if args['diagnose'] else False

        frame.evaluate.side_effect = evaluate
        with patch.object(nav, '_check', new_callable=AsyncMock):
            with self.assertRaisesRegex(Fault, 'heilongjiang_report_content_not_ready') as caught:
                await nav.ensure_frame(request)
        self.assertTrue(caught.exception.unsent)
        self.assertEqual(caught.exception.detail['pinned_preparation'], {
            'report_frame_unique': True, 'loading_mask_visible': False,
            'report_routes_inflight': False, 'report_readiness': 'query_button_missing',
        })
        self.assertEqual(events, ['entry', 'reentry-intent', 'reload', 'leaf', 'click'])

    async def test_returning_to_a_retained_iframe_replaces_its_option_epoch(self):
        nav, request, frame, _ = self._portal_fixture(load_leaf=True)
        prepare = [{'script': 'heilongjiang_bind_query',
                    'args': {'dateOptionListPath': '/fixture/list', 'prepareOptionValue': 'fixture choice'}}]
        request['prepare'] = prepare
        with patch.object(nav, '_check', new_callable=AsyncMock):
            self.assertIs(await nav.ensure_frame(request), frame)
            first = request['prepare'][0]['args']['datedOptionEpoch']
            self.assertIs(await nav.ensure_frame(request), frame)
            self.assertEqual(request['prepare'][0]['args']['datedOptionEpoch'], first)
            # Re-open an inactive tab whose old iframe is still mounted.
            with patch.object(nav, '_selected', new_callable=AsyncMock, side_effect=[False, False, True]):
                self.assertIs(await nav.ensure_frame(request), frame)
            self.assertNotEqual(request['prepare'][0]['args']['datedOptionEpoch'], first)
        self.assertNotIn('datedOptionEpoch', prepare[0]['args'])

    def _portal_fixture(self, *, load_leaf):
        report = '/fixture/#/report'
        permission = {'id': 'fixture-report', 'path': ['Folder', 'Report'], 'source': 'loaded_component_or_router'}
        leaf = {'id': None, 'route': None, 'path': ['Report'], 'source': 'loaded_navigation_dom'}
        events = []
        loaded = selected = False
        stage = None

        @asynccontextmanager
        async def navigation(value, request):
            nonlocal stage
            stage = value
            events.append(stage)
            try:
                yield
            finally:
                stage = None

        def record(event, *, reason):
            self.assertEqual((stage, event, reason), ('entry', 'heilongjiang_portal_reentry', 'portal_menu_not_ready'))
            events.append('reentry-intent')

        async def reload(*, wait_until, timeout):
            nonlocal loaded
            self.assertEqual((stage, wait_until), ('entry', 'domcontentloaded'))
            events.append('reload')
            loaded = load_leaf

        async def evaluate(script, arg=None):
            if script == TREE_JS:
                return {'menus': [permission, *([leaf] if loaded else [])]}
            if script == ACTIVE_JS:
                return selected
            if script == OPEN_JS:
                if stage != 'leaf':
                    self.assertTrue(arg['route_requires_click'])
                if loaded and arg['path'] == leaf['path']:
                    return {'opened': True, 'native_selector': '#test-leaf'}
                return {'opened': False, 'matches': 0}

        def locator(selector):
            async def click(*, timeout):
                nonlocal selected
                self.assertEqual((stage, selector), ('leaf', '#test-leaf'))
                events.append('click')
                selected = True
            return SimpleNamespace(click=click)

        iframe = SimpleNamespace(is_visible=AsyncMock(return_value=True), get_attribute=AsyncMock(return_value=None))
        frame = SimpleNamespace(url=ORIGIN + report, is_detached=lambda: False,
                                frame_element=AsyncMock(return_value=iframe), evaluate=AsyncMock(return_value=True))
        page = SimpleNamespace(url=ORIGIN + PORTAL, evaluate=evaluate, reload=reload, locator=locator,
                               frames=[frame], main_frame=object(), is_closed=lambda: False)
        province = SimpleNamespace(origin=ORIGIN, policy=SimpleNamespace(request_timeout_seconds=0.05))
        nav = HeilongjiangNavigation(page, province, SimpleNamespace(navigation=navigation, record=record, inflight=0))
        plan = {'dataset': 'HL900', 'path': permission['path'], 'entry': PORTAL, 'disclosure': False, 'binding': {'queryText': 'Query'},
                'menu_sha256': sha256(permission['id'].encode()).hexdigest()}
        return nav, {'frame': report, '_heilongjiang_navigation': plan}, frame, events

    @unittest.skipUnless(shutil.which('node'), 'node unavailable')
    def test_query_script_executes_against_synthetic_controls(self):
        result = subprocess.run(['node', '--test', str(Path(__file__).with_suffix('.mjs'))],
                                env={**os.environ, 'PMOS_REPORT_READY_JS': REPORT_READY_JS, 'PMOS_ACTIVE_JS': ACTIVE_JS,
                                     'PMOS_REPORT_SELECTION_DIAGNOSTIC_JS': REPORT_SELECTION_DIAGNOSTIC_JS},
                                capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    async def test_channel_date_diagnostic_records_two_booleans_for_only_its_attempt(self):
        nav, request, frame, _ = self._portal_fixture_for_channel_diagnostic()
        args = await nav._channel_diagnostic_args(frame, request, 'HL022')
        audit = args['channelDateDiagnostic']
        name, read = nav.page.expose_binding.await_args.args
        self.assertEqual(name, audit['binding'])
        context = {'page': nav.page, 'frame': frame}
        read({**context, 'frame': object()}, audit['token'], False, True)
        read(context, 'wrong-token', False, True)
        read(context, audit['token'], 'fixture-not-a-boolean', True)
        nav.gate.attempt += 1
        read(context, audit['token'], False, True)
        nav.gate.record.assert_not_called()
        args = await nav._channel_diagnostic_args(frame, request, 'HL030')
        nav.page.expose_binding.assert_awaited_once()
        new_token = args['channelDateDiagnostic']['token']
        read(context, new_token, True, False)
        read(context, new_token, False, True)
        nav.gate.record.assert_called_once_with('heilongjiang_channel_date_diagnostic', dataset='HL030',
                                                date_matched_before=True, list_sent_after_date_commit=False)

    @staticmethod
    def _portal_fixture_for_channel_diagnostic():
        route = '/fixture/#/report'
        page = SimpleNamespace(expose_binding=AsyncMock())
        frame = SimpleNamespace(url=ORIGIN + route)
        gate = SimpleNamespace(attempt=1, record=Mock())
        province = SimpleNamespace(origin=ORIGIN, policy=SimpleNamespace(request_timeout_seconds=180))
        return HeilongjiangNavigation(page, province, gate), {'frame': route}, frame, gate
