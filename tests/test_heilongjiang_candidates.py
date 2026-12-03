"""Synthetic candidate shapes, plus the public inventory/spec boundary."""

import json
from pathlib import Path
import unittest

from pmos.adapters.heilongjiang import decode_candidate
from pmos.faults import Fault
from pmos.spec import load_all
from test_heilongjiang_disclosure import FIELDS, directory, payload, row


class HeilongjiangCandidateTests(unittest.TestCase):
    def test_flat_preserves_distinct_values_and_duplicate_rows(self):
        records = [row('fixture', 0), row('fixture', -2), row('fixture', None), row('fixture', 0)]
        valid = decode_candidate(payload(records), 'HL900', {'profile': 'flat', 'field_sets': FIELDS}, http_status=200)
        self.assertEqual(valid.rows, records)
        self.assertIs(type(valid.rows[0]['fixture_value']), int)
        self.assertIsNone(valid.rows[2]['fixture_value'])

    def test_flat_requires_reviewed_nonempty_fields_and_real_success_envelope(self):
        contract = {'profile': 'flat', 'field_sets': []}
        self.assertTrue(decode_candidate(payload([]), 'HL900', contract, http_status=200).empty)
        for raw, profile, error in (
            (payload([row('fixture', 0)]), contract, 'nonempty_schema_not_yet_observed'),
            (payload([{'fixture_name': 'fixture'}]), {'profile': 'flat', 'field_sets': FIELDS}, 'record_fields_changed'),
            (payload(None, status=40302), contract, 'permission_denied'),
            (payload(None), contract, 'flat_list_required'),
        ):
            with self.subTest(error=error), self.assertRaisesRegex(Fault, error):
                decode_candidate(raw, 'HL900', profile, http_status=200)

        with self.assertRaisesRegex(Fault, 'nonempty_schema_not_yet_observed') as raised:
            decode_candidate(payload([row('fixture', 0)]), 'HL900', contract, http_status=200)
        self.assertEqual(raised.exception.category, 'site_data')

    def test_reviewed_quarantine_shapes_preserve_strings_and_reject_shape_changes(self):
        specs = load_all(Path(__file__).resolve().parents[1] / 'provinces' / 'heilongjiang' / 'datasets')
        fixtures = {
            'HL012': dict(dataTiem='fixture', runCapacity='0', runUnitCount='1', firstPower='-1',
                          firstPrice='1.00', secondPower='0', secondPrice=''),
            'HL013': dict(dataTiem='fixture', runCapacity='0', runUnitCount='1', firstCapacity='-1',
                          firstPrice='1.00', secondCapacity='0', secondPrice='', thirdCapacity='0', thirdPrice='0'),
            'HL016': dict(caption='fixture', intervention_type='fixture kind', intervention_reason='',
                          start_time='2000-01-01 00:00:00', end_time='2000-01-01 00:01:00'),
        }
        for alias, record in fixtures.items():
            contract = specs[alias].source['decoder_contract']
            field = next(iter(record))
            with self.subTest(alias=alias):
                self.assertTrue(decode_candidate(payload([]), alias, contract, http_status=200).empty)
                rows = [record, record]
                self.assertEqual(decode_candidate(payload(rows), alias, contract, http_status=200).rows, rows)
                for changed in (0, None):
                    with self.assertRaisesRegex(Fault, 'heilongjiang_flat_string_field_changed'):
                        decode_candidate(payload([{**record, field: changed}]), alias, contract, http_status=200)
                with self.assertRaisesRegex(Fault, 'record_fields_changed'):
                    incomplete = {key: value for key, value in record.items() if key != field}
                    decode_candidate(payload([incomplete]), alias, contract, http_status=200)

    def test_pagination_does_not_trust_the_success_envelope_for_page_identity(self):
        first, second = row('fixture-a', 0), row('fixture-b', -1)
        raw = directory([first, second], 3, size=2)
        contract = {'profile': 'directory', 'field_sets': FIELDS}
        parsed = decode_candidate(raw, 'HL900', contract, http_status=200, page=1, page_size=2)
        self.assertEqual(parsed.rows, [first, second])
        self.assertEqual(parsed.pagination['expected_pages'], 2)
        with self.assertRaisesRegex(Fault, 'page_binding_changed'):
            decode_candidate(raw, 'HL900', contract, http_status=200, page=2, page_size=2)

    def test_reviewed_member_counters_do_not_truncate_a_multi_page_listing(self):
        raw = directory([row('fixture-a', 0), row('fixture-b', -1)], 3, size=2, reported_pages=3,
                        isFirstPage=True, isLastPage=True, navigatepageNums=[1],
                        navigateFirstPage=1, navigateLastPage=1)
        contract = {'profile': 'directory', 'field_sets': FIELDS, 'reviewed_pagehelper_variant': True}
        parsed = decode_candidate(raw, 'HL900', contract, http_status=200, page=1, page_size=2)
        self.assertEqual(parsed.pagination['expected_pages'], 2)
        self.assertFalse(parsed.pagination['last'])
        self.assertTrue(parsed.pagination['reported_pages_repeats_total'])
        with self.assertRaisesRegex(Fault, 'page_total_conflict'):
            decode_candidate(raw, 'HL900', {**contract, 'reviewed_pagehelper_variant': False},
                             http_status=200, page=1, page_size=2)

    def test_pagehelper_empty_array_needs_an_explicit_zero_total(self):
        contract = {'profile': 'directory', 'field_sets': [], 'reviewed_pagehelper_variant': True}
        raw = directory([], 0, size=2, navigatepageNums=[])
        self.assertTrue(decode_candidate(raw, 'HL900', contract, http_status=200, page=1, page_size=2).empty)
        with self.assertRaisesRegex(Fault, 'navigation_shape_changed'):
            decode_candidate(directory([], 1, size=2, navigatepageNums=[]), 'HL900', contract,
                             http_status=200, page=1, page_size=2)

    def test_specs_stay_within_the_reviewed_collection_scope(self):
        province = Path(__file__).resolve().parents[1] / 'provinces' / 'heilongjiang'
        inventory = json.loads((province / 'inventory.json').read_bytes())
        eligible = {row['id']: row for row in inventory['entries']
                    if row['current_site_coverage'] in {'bound_nonempty', 'bound_empty_at_query'}}
        specs = load_all(province / 'datasets')
        mode = json.loads((province / 'province.json').read_bytes())['release']['mode']
        option_contracts = json.loads((province / 'small_table_option_contracts.json').read_bytes())
        self.assertTrue(specs and specs.keys() <= eligible.keys())
        for alias, spec in specs.items():
            if mode == 'production' and spec.status == 'enabled':
                self.assertTrue(any(row.get('event') == 'enabled' and row.get('force_reason')
                                    for row in spec.history), alias)
            else:
                self.assertEqual(spec.status, 'candidate', alias)
            if spec.scopes:
                self.assertEqual(mode, 'production', alias)
                self.assertEqual(spec.status, 'enabled', alias)
                self.assertIn(alias, option_contracts)
                self.assertTrue(spec.keep_unscoped_legacy, alias)
                self.assertEqual(spec.scope_values(''), {})
                self.assertEqual(set(spec.scoped_request), {'prepare', 'match_request_body'})
                wire = option_contracts[alias]['wire_field']
                self.assertTrue(all(set(scope) == {wire} for scope in spec.scopes), alias)
            self.assertTrue(spec.request['existing_frame_only'], alias)
            if 'binding' in eligible[alias]:
                self.assertEqual(spec.request['prepare'][0]['script'], 'heilongjiang_bind_query', alias)
                self.assertEqual(spec.request['path'], eligible[alias]['binding']['path'], alias)
                self.assertEqual(spec.name, eligible[alias]['title'], alias)
                self.assertIsNone(spec.documents, alias)
                self.assertNotIn('/pmos-unbound-heilongjiang', spec.request['frame'], alias)
            else:
                self.assertTrue(spec.request['prepare'][0]['args']['pending'], alias)
            self.assertEqual(spec.source['parser'], 'pmos.adapters.heilongjiang.decode_candidate', alias)
