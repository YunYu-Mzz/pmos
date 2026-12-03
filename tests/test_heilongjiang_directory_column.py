"""Validate Heilongjiang's shared directory registrations with synthetic columns."""
from dataclasses import replace
import json
from pathlib import Path
from types import SimpleNamespace
import unittest

from pmos.contracts import ParsedArtifact, canonical
from pmos.faults import Fault
from pmos.production_ownership import navigation_spec, sha, validate_pins
from pmos.province import Province
from pmos.province_registry import registration


class HeilongjiangDirectoryColumnTests(unittest.TestCase):
    def test_three_menu_depths_and_both_configuration_endpoints_bind(self):
        province = Province.load('heilongjiang')
        registration_entry = registration(province.id)
        specs = province.datasets()
        rules = validate_pins(registration_entry, specs)
        for name, depth, configuration in (
            ('HL080', 3, 'getByConditionByPublishType'),
            ('HL153', 4, 'getByConditionByPublishType'),
            ('HL256', 5, 'getByConditionByPublishType'),
            ('HL284', 4, 'getByCondition'),
        ):
            if name not in specs:
                continue  # The shared test runner also supports exports without this province.
            with self.subTest(dataset=name):
                spec, rule = specs[name], rules[name]
                self.assertEqual(len(spec.source['menu_path']), depth)
                self.assertEqual(rule.configuration_path.rsplit('/', 1)[-1], configuration)
                self.assertEqual((rule.configuration_column.array_path, rule.configuration_column.field), ('data', 'guid'))
                adjusted = navigation_spec(registration_entry, spec, rule)
                [binder] = [step for step in adjusted.request['prepare']
                            if 'directoryOwnership' in step.get('args', {})]
                self.assertEqual(binder['args']['directoryOwnership']['targetPath'], spec.request['path'])

    def test_directory_requires_one_configuration_match_and_all_rows_in_column(self):
        province = Province.load('heilongjiang')
        specs = province.datasets()
        if 'HL284' not in specs:
            self.skipTest('requires Heilongjiang specs')
        fixture_path = Path(__file__).resolve().parents[1] / 'provinces/heilongjiang/offline-replay/directory_column.json'
        fixture = json.loads(fixture_path.read_text())
        pin = sha(canonical(fixture['column']))
        rule = replace(validate_pins(registration(province.id), specs)['HL284'], response_sha256=pin)
        self.assertEqual(rule.configuration_column.match_index(fixture['configuration'], pin), 1)
        self.assertIsNone(rule.configuration_column.match_index(fixture['duplicate_configuration'], pin))
        saved = SimpleNamespace(result='saved')
        local = fixture['rows']
        parsed = ParsedArtifact(local, False, {})
        rule.check_response(canonical({'data': {'list': local}}), parsed, saved)
        with self.assertRaises(Fault) as rejected:
            rule.check_response(canonical({'data': {'list': fixture['mixed_rows']}}), parsed, saved)
        self.assertEqual(rejected.exception.detail['ownership_reason'], 'response_column_mismatch')
