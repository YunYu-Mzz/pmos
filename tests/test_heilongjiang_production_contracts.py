"""Exercise enabled contracts through the production decoder with synthetic data."""

from calendar import monthrange
from datetime import date, timedelta
from pathlib import Path
import unittest

from pmos.browser.heilongjiang_navigation import navigation_plan
from pmos.faults import Fault
from pmos.paging import apply, first_page
from pmos.production import _decode
from pmos.sampling_decoders import decoder_contract, load_decoder
from pmos.spec import load_all
from test_heilongjiang_disclosure import directory, payload


DATASETS = Path(__file__).resolve().parents[1] / 'provinces/heilongjiang/datasets'


def synthetic_raw(spec, period, page, scope=None):
    contract = decoder_contract(spec, period, page, scope=scope)
    profile = contract['profile']
    if profile == 'directory':
        fields = contract['field_sets']
        rows = [dict.fromkeys(fields[0], 'fixture')] if fields else None
        return directory(rows, int(rows is not None), page=page,
                         size=spec.request['pagination'].get('page_size', 20)), not fields
    if profile == 'flat':
        fields = contract['field_sets']
        if not fields:
            return payload([]), True
        row = dict.fromkeys(fields[0], '0')
        if contract.get('month_echo'):
            row.update(DYEAR=period[:4], DMONTH=period[5:])
            if contract.get('calendar_day_fields'):
                last_day = monthrange(int(period[:4]), int(period[5:]))[1]
                for day in range(last_day + 1, 32):
                    row.pop(f'D{day:02d}', None)
        return payload([row]), False
    if profile == 'monthly':
        day_count = 30 if spec.id == 'HL065' else monthrange(int(period[:4]), int(period[5:]))[1]
        row = {f'D{n:02}': '0' for n in range(1, day_count + 1)}
        row.update(PLANTNAME='fixture', GENERATORNAME='fixture', DYEAR=period[:4], DMONTH=period[5:], CAPACITY='1')
        if spec.id == 'HL066':
            row.update(NUM='0', AVERAGE='0.0')
        return payload([row]), False
    detail = contract['reviewed_profile']
    if profile == 'hourly':
        fields = detail['menus'][spec.id]['dom_fields']
        next_day = date.fromisoformat(period) + timedelta(days=1)
        clocks = [f'{period}_{hour:02d}:00:00' for hour in range(1, 24)] + [f'{next_day}_00:00:00']
        return payload([{**dict.fromkeys(fields, '0'), 'DATA_TIME': clock} for clock in clocks]), False
    binding = detail['profiles'][detail['menus'][spec.id]]
    if profile == 'small_tables':
        values = {'text': 'fixture', 'numeric_text': '-1.25', 'local_minute': f'{period}_14:00',
                  'compact_date': period.replace('-', ''), 'offset_timestamp': f'{period}T14:00:00.500+08:00'}
        row = {key: values[kind] for key, kind in binding['source_fields'].items()}
        if binding.get('choice_field'):
            row[binding['choice_field']] = scope['name']
        if 'JHWGSJ' in row:
            row['JHWGSJ'] = f'{period}_15:00'
        return payload([row]), False
    if profile == 'large_tables':
        return payload([{**dict.fromkeys(binding['dom_source_fields'], '0'), 'ID': '1'}]), False
    if profile == 'quarter_hour':
        prefix = binding['field_prefix']
        value = '0' if binding['source_value_kind'] == 'numeric_string' else 0
        return payload([{f'{prefix}{t // 60:02d}{t % 60:02d}': value for t in range(15, 1441, 15)}]), False
    if profile == 'positional_curves':
        return payload([{f'h{n:02d}': 0 for n in range(1, 97)}]), False
    raise AssertionError(f'unsupported synthetic fixture profile {profile}')


class HeilongjiangProductionContractTests(unittest.TestCase):
    def test_reviewed_directory_continuations_accept_only_exact_middle_and_tail_pages(self):
        specs = load_all(DATASETS)
        decoder = load_decoder('heilongjiang')
        period = '2032-10-20'
        for name in ('HL080', 'HL088', 'HL102', 'HL181', 'HL216', 'HL223', 'HL224', 'HL238', 'HL240'):
            spec = specs[name]
            fields = decoder_contract(spec, period, 2, scope={})['field_sets']
            group = fields[0]
            middle = [dict.fromkeys(group, 'fixture') for _ in range(20)]
            tail = [dict.fromkeys(group, 'fixture') for _ in range(2)]
            for page, rows in ((2, middle), (3, tail)):
                with self.subTest(dataset=name, page=page):
                    decoded = _decode(decoder, spec, period, page, directory(rows, 42, page=page, size=20), scope={})
                    self.assertEqual(decoded.rows, rows)
                    self.assertEqual(decoded.pagination['expected_pages'], 3)
                    self.assertEqual(decoded.pagination['last'], page == 3)
            for page, raw, fault in (
                (2, directory(middle, 42, page=2, size=20, nextPage=3), 'page_two_placeholders_changed'),
                (3, directory(tail[:1], 42, page=3, size=20), 'page_count_changed'),
                (3, directory(tail, 42, page=2, size=20), 'page_binding_changed'),
                (4, directory(tail, 42, page=4, size=20), 'later_page_placeholder_unreviewed'),
            ):
                with self.subTest(dataset=name, fault=fault), self.assertRaisesRegex(Fault, fault):
                    _decode(decoder, spec, period, page, raw, scope={})

    def test_hl080_reads_reviewed_optional_field_shapes_without_learning_a_new_shape(self):
        spec = load_all(DATASETS)['HL080']
        decoder = load_decoder('heilongjiang')
        period = '2032-10-20'
        fields = decoder_contract(spec, period, 2, scope={})['field_sets']
        variants = [dict.fromkeys(group, 'fixture') for group in fields if 'fyear' in group]
        self.assertEqual(len(variants), 3)
        rows = variants * 6 + variants[:2]
        result = _decode(decoder, spec, period, 2, directory(rows, 63, page=2, size=20), scope={})
        self.assertEqual(result.rows, rows)
        with self.assertRaisesRegex(Fault, 'record_fields_changed'):
            changed = [dict(rows[0], unreviewed_fixture_field='fixture'), *rows[1:]]
            _decode(decoder, spec, period, 2, directory(changed, 63, page=2, size=20), scope={})

    def test_hl102_page_three_accepts_the_reviewed_optional_group_only(self):
        spec = load_all(DATASETS)['HL102']
        decoder = load_decoder('heilongjiang')
        period = '2032-10-20'
        optional = {'detailComponent', 'editComponent', 'isLatestTop'}
        groups = decoder_contract(spec, period, 3, scope={})['field_sets']
        rich, = [set(group) for group in groups if 'author' not in group and optional <= set(group)]
        core = dict.fromkeys(rich - optional, 'fixture')
        rows = [dict.fromkeys(rich, 'fixture') for _ in range(17)] + [core.copy() for _ in range(3)]
        result = _decode(decoder, spec, period, 3, directory(rows, 176, page=3, size=20), scope={})
        self.assertEqual(result.rows, rows)
        self.assertEqual(result.pagination['expected_pages'], 9)
        mixed = [*rows[:-1], dict(core, detailComponent='fixture')]
        with self.assertRaisesRegex(Fault, 'liaoning_record_fields_changed'):
            _decode(decoder, spec, period, 3, directory(mixed, 176, page=3, size=20), scope={})

    def test_snapshot_directories_render_the_native_first_and_next_page_arguments(self):
        specs = [spec for spec in load_all(DATASETS).values() if spec.status == 'enabled'
                 and spec.period['kind'] == 'snapshot' and 'pagination' in spec.request]
        self.assertTrue({'HL073', 'HL079', 'HL080', 'HL236', 'HL282', 'HL284', 'HL289'}
                        <= {spec.id for spec in specs})
        for spec in specs:
            pagination = spec.request['pagination']
            plan = navigation_plan(spec)
            evidence = spec.source['binding_evidence']
            with self.subTest(dataset=spec.id):
                self.assertTrue(plan['paginated'])
                self.assertIn(pagination['page_size'], evidence['pager_choices'])
                native_fields = plan['binding']['wirePageFields']
                if native_fields is None:
                    self.assertEqual(evidence['query_fields'], {
                        'publicKey': 'string', 'authKey.sm4': 'string', 'authKey.sm2': 'string',
                    })
                else:
                    self.assertEqual(native_fields, ['pageInfo.pageNum', 'pageInfo.pageSize'])
                    self.assertTrue(all(evidence['query_fields'][field] == 'number' for field in native_fields))
                for page in (first_page(pagination), first_page(pagination) + 1):
                    request = apply(spec.build('2026-11-24', spec.scope_values('')), pagination, page)
                    self.assertEqual(request['args'], [None, page, pagination['page_size']])
                    self.assertEqual(request['prepare'][0]['args'], plan['binding'])
                    self.assertEqual(request['prepare'][0]['args']['preparePageSize'], request['args'][2])

    def test_enabled_specs_decode_with_production_bindings(self):
        specs = load_all(DATASETS)
        module = load_decoder('heilongjiang')
        enabled = [spec for spec in specs.values() if spec.status == 'enabled']
        self.assertTrue(enabled)
        for spec in enabled:
            kind = spec.period['kind']
            self.assertIn(kind, ('day', 'month', 'snapshot'))
            period = '2032-10' if kind == 'month' else '2032-10-20'
            page = first_page(spec.request['pagination']) if 'pagination' in spec.request else None
            with self.subTest(dataset=spec.id, period=period):
                scopes = [scope for _, scope in spec.scope_items()]
                if spec.keep_unscoped_legacy:
                    scopes = [{}, {key: 'synthetic option' for key in scopes[0]}]
                for scope in scopes:
                    raw, empty = synthetic_raw(spec, period, page, scope)
                    parsed = _decode(module, spec, period, page, raw, scope=scope)
                    self.assertIs(parsed.empty, empty)
                    if empty and spec.source['decoder_contract']['profile'] == 'flat':
                        with self.assertRaisesRegex(Fault, 'nonempty_schema_not_yet_observed'):
                            _decode(module, spec, period, page, payload([{'fixture': 'nonempty'}]), scope=scope)

    def test_monthly_tables_reject_nonmatching_year_or_month(self):
        module = load_decoder('heilongjiang')
        specs = load_all(DATASETS)
        for dataset in ('HL017', 'HL018'):
            spec = specs[dataset]
            raw, _ = synthetic_raw(spec, '2032-10', None)
            for period in ('2031-10', '2032-08'):
                with self.subTest(dataset=dataset, requested=period):
                    with self.assertRaisesRegex(Fault, 'heilongjiang_flat_month_changed'):
                        _decode(module, spec, period, None, raw, scope=spec.scope_values(''))

    def test_reviewed_directories_allow_both_author_fields_to_be_absent(self):
        module = load_decoder('heilongjiang')
        specs = load_all(DATASETS)
        period = '2032-10-20'
        for dataset in ('HL244', 'HL249', 'HL256'):
            with self.subTest(dataset=dataset):
                spec = specs[dataset]
                size = spec.request['pagination']['page_size']
                raw, _ = synthetic_raw(spec, period, 1, {})
                row = _decode(module, spec, period, 1, raw, scope={}).rows[0]
                del row['author']
                with self.assertRaisesRegex(Fault, 'liaoning_record_fields_changed'):
                    _decode(module, spec, period, 1, directory([row], 1, size=size), scope={})
                del row['authorChineseName']
                self.assertEqual(_decode(module, spec, period, 1, directory([row], 1, size=size), scope={}).rows, [row])
                del row['title']
                with self.assertRaisesRegex(Fault, 'liaoning_record_fields_changed'):
                    _decode(module, spec, period, 1, directory([row], 1, size=size), scope={})

    def test_monthly_tables_require_all_reviewed_days_within_the_month(self):
        module = load_decoder('heilongjiang')
        specs = load_all(DATASETS)
        for dataset, period, last_day in (('HL017', '2032-06', 30), ('HL018', '2031-02', 28),
                                          ('HL018', '2032-02', 29), ('HL018', '2032-08', 30)):
            with self.subTest(dataset=dataset, requested=period):
                spec = specs[dataset]
                day_fields = {f'D{day:02d}': '0' for day in range(1, last_day + 1)}
                row = dict(day_fields, CAPACITY='10', PLANTNAME='fixture', GENERATORNAME='fixture',
                           DYEAR=period[:4], DMONTH=period[5:])
                if dataset == 'HL018':
                    row.update(NUM='1', AVERAGE='0.0')
                scope = spec.scope_values('')
                self.assertEqual(_decode(module, spec, period, None, payload([row]), scope=scope).rows, [row])
                with self.assertRaisesRegex(Fault, 'liaoning_record_fields_changed'):
                    _decode(module, spec, period, None, payload([{**row, f'D{last_day + 1:02d}': '0'}]), scope=scope)
                del row[f'D{last_day:02d}']
                with self.assertRaisesRegex(Fault, 'liaoning_record_fields_changed'):
                    _decode(module, spec, period, None, payload([row]), scope=scope)
