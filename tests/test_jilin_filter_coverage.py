"""Synthetic scope witnesses exercise admission without site access."""
import hashlib
import json
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from pmos import production_jilin_filter_trial as filter_trial
from pmos.browser.sampling import _matches
from pmos.contracts import TaskIdentity
from pmos.ledger import Ledger
from pmos.production_accounting import initialize_accounting
from pmos.production_jilin_filter_coverage import (
    APPROVAL, EMPTY_WITNESS_MODE, LEGACY_RECEIPT_SCHEMA, PAGED_OPTION_SCHEMA, RECEIPT_SCHEMA, RESUME_REFUNDED_PROOF,
    bind_native_option, check_coverage, coverage_receipt,
    default_filter_request, empty_view_context, ledger_query, option_id, proof_scope, replay_empty_witnesses,
    require_coverage, schedule_survey, stage_coverage, tree_from_survey,
)
from pmos.spec import scope_key
from pmos.state import StateStore


PERIOD = "2026-10-01"
NATIVE_SHA = "a" * 64
FIRST_OPTION = "option_" + "1" * 64
SECOND_OPTION = "option_" + "2" * 64
FIRST_CHILD = "option_" + "3" * 64
PATHS = [{"filter_1": FIRST_OPTION, "filter_2": FIRST_CHILD}, {"filter_1": SECOND_OPTION}]
TREE = {"selector": "filter_1", "options": [
    {"id": FIRST_OPTION, "child": {"selector": "filter_2", "options": [{"id": FIRST_CHILD, "child": None}]}},
    {"id": SECOND_OPTION, "child": None},
]}


def query(values, scope="", *, size=2):
    total = len(values)
    pages = [{"number": number, "reported_total": total, "rows": [{"value": item} for item in batch]}
             for number, batch in enumerate((values[index:index + size] for index in range(0, max(1, total), size)), 1)]
    return {"scope": scope, "period": PERIOD, "total": total, "page_size": size, "pages": pages}


def fixture_artifact(directory, value):
    payload = json.dumps(value).encode()
    digest = hashlib.sha256(payload).hexdigest()
    originals = directory / "originals"
    originals.mkdir(exist_ok=True)
    (originals / digest).write_bytes(payload)
    return digest


def fixture_choice(dataset, index):
    option = {"label": f"Choice {index}", "value": index, "disabled": False}
    return {"filter_1": option_id(dataset, 1, option)}, option


def fixture_witness(directory, spec, default=None, option_rows=(), *, schema=RECEIPT_SCHEMA, empty_tables=False,
                    verify_empty_round=False, attempt_offset=0):
    period = default["period"] if default is not None else None
    controls = [{"pagination": False, "kind": "element", "position": 1, "modelBound": True}] if option_rows else []
    choices = [fixture_choice(spec.id, index) for index in range(len(option_rows))]
    opened = [{"position": 1, "options": [option for _, option in choices]}] if choices else []
    survey = {"dataset": spec.id, "menu_path": spec.source.get("menu_path"), "complete": True, "period": period,
              "control_count": len(controls), "controls": controls, "opened": opened}
    native = fixture_artifact(directory, survey)
    tree = tree_from_survey(survey)
    options = {scope_key(view): {**rows, "scope": scope_key(view)}
               for (view, _), rows in zip(choices, option_rows, strict=True)}
    queries = {}
    for index, (scope, result) in enumerate(({"": default, **options} if default is not None else {}).items()):
        queries[scope] = [{"dataset": spec.id, "scope": scope, "period": period, "page": page["number"],
                           "http_status": 200, "attempt": attempt_offset + index * 100 + page["number"],
                           "sha256": fixture_artifact(directory, {"status": 0, "data": {"current": page["number"],
                               "size": result["page_size"], "total": page["reported_total"], "records": page["rows"]}})}
                          for page in result["pages"]]
    empty_views = {}
    if empty_tables:
        for selection, _ in choices:
            scope = scope_key(selection)
            reference, = queries[scope]
            context = empty_view_context(spec, reference, selection, (directory / "originals" / native).read_bytes())
            reference["empty_view"] = empty_views[scope] = fixture_artifact(directory, {
                **context, "table": "empty_placeholder"})
    point_values = {scope_key(selection): str(option["value"]) for selection, option in choices}
    receipt = coverage_receipt(spec, tree, native, period, default, options or {}, schema=schema, empty_views=empty_views,
                               verify_empty_round=verify_empty_round, point_values=point_values)
    return {**receipt, "witness": {"native": native, "period": period, "queries": queries}}


class FilterCoverageTests(unittest.TestCase):
    def test_closed_day_survey_replaces_only_the_exact_reservation(self):
        dataset, open_period, closed_period = "JL287", "2026-11-26", "2026-11-25"
        spec = SimpleNamespace(id=dataset, scopes=[], period={"kind": "day"},
                               request={"pagination": {"page_size": 200}})
        province = SimpleNamespace(id="jilin", instance=lambda: self.directory)
        ledger = Ledger(self.directory / "ledger.sqlite3")
        self.addCleanup(ledger.close)
        ledger.seed(dataset, [closed_period, open_period], "")
        record = Mock()
        with patch("pmos.production_handoff.validate_scope", return_value={dataset: spec}), patch(
                "pmos.production_handoff.ensure_receipt", return_value={"scope": [dataset]}), patch(
                "pmos.browser.jilin_navigation.navigation_plan", return_value={}), patch(
                "pmos.production._has_snapshot_leaf", return_value=False), patch(
                "pmos.production.annual_periods", return_value=[closed_period, open_period]), patch(
                "pmos.periods.today", return_value=date.fromisoformat(open_period)):
            schedule_survey(province, dataset, open_period, filter_trial.APPROVAL, record=record)
            with self.assertRaisesRegex(ValueError, "survey_task_already_scheduled"):
                schedule_survey(province, dataset, closed_period, filter_trial.APPROVAL, record=record)
            with self.assertRaisesRegex(ValueError, "survey_replacement_period_mismatch"):
                schedule_survey(province, dataset, closed_period, filter_trial.APPROVAL, record=record,
                                replace_period="2026-11-24")
            result = schedule_survey(province, dataset, closed_period, filter_trial.APPROVAL, record=record,
                                     replace_period=open_period)
            with self.assertRaisesRegex(ValueError, "survey_replacement_requires_closed_day"):
                schedule_survey(province, dataset, open_period, filter_trial.APPROVAL, record=record,
                                replace_period=closed_period)
        self.assertEqual(result["replaced_period"], open_period)
        self.assertEqual(result["period"], closed_period)
        self.assertEqual(StateStore(self.directory / "state").read("jilin_filter_survey_plan")["periods"],
                         {dataset: closed_period})
        self.assertEqual(record.call_count, 2)

    def test_spot_trial_replacement_replays_all_preceding_empty_queries_and_changes_period(self):
        old_period, new_period = "2026-11-24", "2026-11-20"
        spec = SimpleNamespace(id="JL284", request={"path": "/fixture/spot"}, source={}, period={"kind": "day"})
        ledger = SimpleNamespace(path=self.directory / "ledger.sqlite3")
        queries = {"" if index == 0 else str(index): {"pages": [{"attempt": index + 1}]} for index in range(25)}
        plan = {"period": old_period, "proof_id": filter_trial._trial_id(spec, old_period), "status": "review",
                "reason": filter_trial.NONEMPTY_WITNESS_REQUIRED, "approval": filter_trial.APPROVAL,
                "max_queries": 30, "native": NATIVE_SHA, "queries": queries, "dirty": True}
        review = filter_trial._reviewed_spot_empty_trial
        with patch.object(filter_trial, "archived_responses", return_value={}), patch.object(
                filter_trial, "replay_witness", side_effect=ValueError(filter_trial.NONEMPTY_WITNESS_REQUIRED)) as replay:
            replacement = review(ledger, spec, plan, new_period, 30)
            self.assertEqual(replacement["period"], old_period)
            self.assertEqual(replacement["witness"]["queries"], {key: query["pages"] for key, query in queries.items()})
            self.assertEqual(replay.call_args.args[2], replacement["witness"])
            self.assertIsNone(review(ledger, spec, plan, old_period, 30))
            self.assertIsNone(review(ledger, spec, plan, new_period, 31))
            self.assertIsNone(review(ledger, spec, {**plan, "queries": {}}, new_period, 30))
            self.assertIsNone(review(ledger, spec, {**plan, "replacement_for": replacement}, new_period, 30))
            replay.side_effect = ValueError("jilin_filter_coverage_query_original_mismatch")
            with self.assertRaisesRegex(ValueError, "query_original_mismatch"):
                review(ledger, spec, plan, new_period, 30)
            replay.side_effect = None
            self.assertIsNone(review(ledger, spec, plan, new_period, 30))

    def test_empty_round_replacement_requires_approved_period_budget_and_complete_replay(self):
        old_period, first_period, next_period = "2026-11-23", "2026-03-16", "2026-07-15"
        spec = SimpleNamespace(id="JL272", request={"path": "/fixture/spot"}, period={"kind": "day"},
                               source={"native_filter_request_binding": {"filter_1": "point"},
                                       "native_filter_default_absent": True})
        ledger = SimpleNamespace(path=self.directory / "ledger.sqlite3", db=Mock())
        queries = {"" if index == 0 else str(index): {"expected": 1, "total": 0, "pages": [{"attempt": index + 1}]}
                   for index in range(97)}
        plan = {"period": old_period, "proof_id": filter_trial._trial_id(spec, old_period), "status": "review",
                "reason": filter_trial.NONEMPTY_WITNESS_REQUIRED, "approval": filter_trial.APPROVAL,
                "max_queries": 97, "native": NATIVE_SHA, "queries": queries}
        review = filter_trial._reviewed_empty_witness_round
        with patch.object(filter_trial, "archived_responses", return_value={}), patch.object(
                filter_trial, "replay_witness", side_effect=ValueError(filter_trial.NONEMPTY_WITNESS_REQUIRED)) as replay:
            history = review(ledger, spec, plan, first_period, 97)
            self.assertEqual(set(history), {old_period})
            self.assertEqual(replay.call_args.args[2], history[old_period])
            current = {**plan, "period": first_period, "proof_id": filter_trial._trial_id(spec, first_period),
                       "empty_witness_history": history}
            self.assertEqual(set(review(ledger, spec, current, next_period, 97)), {old_period, first_period})
            self.assertIsNone(review(ledger, spec, current, old_period, 97))
            self.assertIsNone(review(ledger, spec, current, "2026-11-25", 97))
            self.assertIsNone(review(ledger, spec, current, next_period, 98))
            self.assertIsNone(review(ledger, spec, {**current, "queries": {}}, next_period, 97))
            original_period = "2026-11-24"
            original = {"attempt": 123, "period": original_period, "proof_id": filter_trial._trial_id(spec, original_period)}
            with patch("pmos.production._jilin_page_requests_unsent", return_value=True) as unsent:
                replaced = {**plan, "replacement_for": original}
                result = review(ledger, spec, replaced, first_period, 97)
                self.assertEqual(result[old_period]["replacement_for"], original)
                unsent.assert_called_once_with(ledger, 123, spec.request["path"])
                unsent.return_value = False
                self.assertIsNone(review(ledger, spec, replaced, first_period, 97))
            replay.side_effect = ValueError("jilin_filter_coverage_query_original_mismatch")
            with self.assertRaisesRegex(ValueError, "query_original_mismatch"):
                review(ledger, spec, current, next_period, 97)
        spec.id = "JL284"
        self.assertIsNone(review(ledger, spec, plan, first_period, 97))

    def test_only_unsent_weather_inventory_with_unresolved_popups_can_be_replaced(self):
        spec = SimpleNamespace(id="JL300", request={"path": "/fixture/weather"}, source={"menu_path": ["Fixture weather"]})
        ledger = SimpleNamespace(path=Path("fixture/ledger.sqlite3"))
        fields = [{"position": position, "label": label, "kind": "element", "modelBound": True,
                   "nativeValue": "", "disabled": False, "multiple": False, "pagination": False}
                  for position, label in enumerate(("省份", "城市", "区县"), 1)]
        opened = [{"position": position, "options": None} for position in range(1, 4)]
        survey = {"dataset": spec.id, "menu_path": spec.source["menu_path"], "period": PERIOD,
                  "attempt": 123, "complete": False, "control_count": 3, "controls": fields, "opened": opened}
        original = {"approval": filter_trial.APPROVAL, "inventory_only": True, "status": "review",
                    "period": PERIOD, "max_queries": 0, "queries": {}, "native": NATIVE_SHA,
                    "reason": "jilin_filter_inventory_requires_option_proof", "proof_id": "fixture-old"}
        with patch.object(filter_trial, "_trial_id", side_effect=lambda *args, member_preflight=None, **kwargs:
                          "fixture-old" if member_preflight is None else "fixture-new"), \
                patch.object(filter_trial, "_artifact", return_value=json.dumps(survey)) as artifact, \
                patch.object(filter_trial, "archived_responses", return_value={}), \
                patch.object(filter_trial, "inventory_attempt") as attempt, \
                patch("pmos.production._jilin_page_requests_unsent", return_value=True) as unsent:
            review = filter_trial._reviewed_weather_inventory
            self.assertEqual(review(ledger, spec, original, PERIOD, 123), "fixture-new")
            attempt.assert_called_once_with(ledger, spec, PERIOD, "fixture-old", 123)
            with self.assertRaisesRegex(ValueError, "weather_inventory_not_reviewable"):
                review(ledger, spec, original, PERIOD, 124)
            unsent.return_value = False
            with self.assertRaisesRegex(ValueError, "weather_inventory_not_reviewable"):
                review(ledger, spec, original, PERIOD, 123)
            unsent.return_value = True
            followup = {**original, "proof_id": "fixture-new", "replaces_member_preflight": 43712,
                        "preliminary_inventory": "b" * 64}
            artifact.return_value = json.dumps({**survey, "attempt": 51961})
            self.assertEqual(review(ledger, spec, followup, PERIOD, 51961), "fixture-new")
            with self.assertRaisesRegex(ValueError, "weather_inventory_not_reviewable"):
                review(ledger, spec, {**followup, "replaces_member_preflight": 40939}, PERIOD, 51961)
            artifact.return_value = json.dumps({**survey, "opened": [{"position": 1, "options": []}, *opened[1:]]})
            with self.assertRaisesRegex(ValueError, "weather_inventory_not_reviewable"):
                review(ledger, spec, original, PERIOD, 123)

    def test_regular_report_inventory_requires_unchanged_isolation_and_unsent_target(self):
        reason = "observation_unexpected_business_status"
        prior_period, survey_period = "2026-11-23", "2026-11-26"
        spec = SimpleNamespace(id="JL306", period={"kind": "snapshot"}, request={"path": "/fixture"}, source={})
        ledger = Mock(path=self.directory / "ledger.sqlite3")
        ledger.task.return_value = {"status": "failed", "reason": "isolated:" + reason, "artifact_sha256": None}
        attempt = {"id": 16589, "scope": "p0001", "kind": "collect", "period": prior_period,
                   "outcome": "not_sent", "reason": reason, "finished_at": 2, "http_status": None,
                   "business_status": None, "released": None, "identity_key": NATIVE_SHA}
        attempts = ledger.db.execute.return_value.fetchall
        attempts.return_value = [attempt]
        proof = {"run": "fixture", "companion_sequence": 13, "companion_response_line": 17, "target_not_sent": True}
        entry = {"attempt": 16589, "dataset": spec.id, "period": prior_period, "scope": "", "attempt_scope": "p0001",
                 "identity_key": NATIVE_SHA, "decision": "isolated", "reason": "isolated:" + reason, **proof}
        state = Mock()
        review = filter_trial._reviewed_jl306_inventory
        with patch("pmos.production_jilin_review._companion_receipt", return_value={
                "approval": filter_trial.APPROVAL, "entry_json": json.dumps(entry)}), \
                patch("pmos.production_jilin_review._require_no_original") as no_original, \
                patch("pmos.production_jilin_review._proof", return_value=proof) as replay:
            self.assertEqual(review(ledger, state, spec, survey_period, 16589),
                             filter_trial._trial_id(spec, survey_period, inventory_only=True, member_preflight=16589))
            no_original.assert_called_once_with(ledger, self.directory, state, attempt, "")
            replay.assert_called_once_with(ledger, self.directory, attempt, [], spec, "isolated")
            for rows in ([{**attempt, "outcome": "unknown"}], [attempt, {**attempt, "id": 16600}]):
                attempts.return_value = rows
                with self.assertRaisesRegex(ValueError, "regular_report_inventory_not_reviewable"):
                    review(ledger, state, spec, survey_period, 16589)
            attempts.return_value = [attempt]
            replay.return_value = {**proof, "companion_sequence": 14}
            with self.assertRaisesRegex(ValueError, "regular_report_inventory_not_reviewable"):
                review(ledger, state, spec, survey_period, 16589)

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name).resolve()
        self.spec = SimpleNamespace(id="JL001", source={"all_options_verified": False,
            "decoder_contract": {"kind": "json", "shape": "mybatis_page"}}, period={"kind": "day"},
                                    request={"path": "/fixture"}, scopes=[], periods_to_collect=lambda: [PERIOD])
        first_scope, second_scope = map(scope_key, PATHS)
        self.options = {first_scope: query([1], first_scope), second_scope: query([1, 2], second_scope)}

    def write_proof(self, proof):
        raw = json.dumps(proof).encode()
        file = self.directory / (self.spec.id + ".json")
        file.write_bytes(raw)
        self.spec.source["filter_coverage_sha256"] = hashlib.sha256(raw).hexdigest()
        return file

    def test_default_compares_the_full_union_and_the_receipt_is_bound_to_the_spec(self):
        receipt = coverage_receipt(self.spec, TREE, NATIVE_SHA, PERIOD, query([2, 1]), self.options)
        self.assertEqual(receipt["mode"], "default_union")
        self.write_proof(fixture_witness(self.directory, self.spec, query([2, 1]), [query([1]), query([1, 2])]))
        self.assertEqual(check_coverage(self.spec, self.directory), "default_union")
        self.spec.request["path"] = "/other"
        self.assertEqual(check_coverage(self.spec, self.directory), "invalid")

    def test_default_may_contain_extra_rows_but_must_cover_each_options_multiplicity(self):
        self.write_proof(fixture_witness(self.directory, self.spec, query([2, 1, 1], size=3),
                                         [query([1, 1]), query([1])]))
        self.assertEqual(check_coverage(self.spec, self.directory), "default_covers_options")
        first_scope, second_scope = map(scope_key, PATHS)
        options = {first_scope: query([1, 1], first_scope), second_scope: query([1], second_scope)}
        receipt = coverage_receipt(self.spec, TREE, NATIVE_SHA, PERIOD, query([1, 2]), options)
        self.assertEqual(receipt["mode"], "option_scopes")
        self.assertEqual((receipt["missing_from_default"], receipt["only_in_default"]), (1, 1))

    def test_legacy_receipts_keep_the_original_set_comparison(self):
        self.write_proof(fixture_witness(self.directory, self.spec, query([2, 1, 1], size=3),
                                         [query([1]), query([1, 2])], schema=LEGACY_RECEIPT_SCHEMA))
        self.assertEqual(check_coverage(self.spec, self.directory), "default_union")

    def test_all_empty_options_require_the_table_state_for_each_bound_request(self):
        self.spec.source["native_filter_request_binding"] = {"filter_1": "filter"}
        self.spec.request.update(pagination={"page": "args.1", "page_size": 2}, match_request_body={"date": PERIOD})
        self.spec.build = lambda period, selection: self.spec.request
        with self.assertRaisesRegex(ValueError, "empty_option_views_required"):
            fixture_witness(self.directory, self.spec, query([1]), [query([]), query([])])
        proof = fixture_witness(self.directory, self.spec, query([1]), [query([]), query([])], empty_tables=True)
        self.write_proof(proof)
        self.assertEqual(check_coverage(self.spec, self.directory), "default_covers_options")
        destination = self.directory / "staged"
        stage_coverage(self.directory, destination, [self.spec.id])
        self.assertEqual(check_coverage(self.spec, destination), "default_covers_options")
        first_scope, second_scope = proof["scopes"]
        refs = proof["witness"]["queries"]
        refs[first_scope][0]["empty_view"] = refs[second_scope][0]["empty_view"]
        self.write_proof(proof)
        self.assertEqual(check_coverage(self.spec, self.directory), "invalid")

    def test_scope_required_when_the_default_hides_rows_or_is_empty(self):
        receipt = coverage_receipt(self.spec, TREE, NATIVE_SHA, PERIOD, query([]), self.options)
        self.assertEqual(receipt["mode"], "option_scopes")
        self.assertEqual(receipt["missing_from_default"], 2)
        options = [query([1]), query([1, 2])]
        self.write_proof(fixture_witness(self.directory, self.spec, query([]), options))
        self.assertEqual(check_coverage(self.spec, self.directory), "invalid")
        self.spec.scopes = PATHS[:1]
        self.assertEqual(check_coverage(self.spec, self.directory), "invalid")
        self.spec.scopes = [fixture_choice(self.spec.id, index)[0] for index in range(2)]
        self.assertEqual(check_coverage(self.spec, self.directory), "invalid")
        self.spec.request.update(transport="component", call="__pmosJilinQuery",
                                 prepare=[{"script": "jilin_bind_query", "args": {"filterScope": "{scope}"}}])
        self.spec.source["native_filter_request_binding"] = {"filter_1": "synthetic"}
        self.write_proof(fixture_witness(self.directory, self.spec, query([]), options))
        self.assertEqual(check_coverage(self.spec, self.directory), "option_scopes")

    def test_incomplete_cascade_and_partial_pages_are_refused(self):
        leaf = next(iter(self.options))
        with self.assertRaisesRegex(ValueError, "scope_queries_incomplete"):
            coverage_receipt(self.spec, TREE, NATIVE_SHA, PERIOD, query([1, 2]), {leaf: self.options[leaf]})
        partial = query([1, 2, 3])
        partial["pages"].pop()
        with self.assertRaisesRegex(ValueError, "pages_incomplete"):
            coverage_receipt(self.spec, TREE, NATIVE_SHA, PERIOD, partial, self.options)
        with self.assertRaisesRegex(ValueError, "cross_page_duplicate"):
            coverage_receipt(self.spec, TREE, NATIVE_SHA, PERIOD, query([1, 2, 1]), self.options)

    def test_large_table_proof_records_only_option_cross_page_duplicates(self):
        self.spec.id = "JL254"
        default = query([1, 2, 3, 4])
        option = query([1, 2, 1])
        proof = fixture_witness(self.directory, self.spec, default, [option], schema=PAGED_OPTION_SCHEMA)
        self.write_proof(proof)
        self.assertEqual(check_coverage(self.spec, self.directory), "default_covers_options")
        self.assertEqual(proof["option_cross_page_duplicates"], {proof["scopes"][0]: 1})
        self.assertEqual((proof["option_union_rows"], proof["missing_from_default"]), (2, 0))
        for schema, rows, error in ((RECEIPT_SCHEMA, default, "cross_page_duplicate"),
                                    (PAGED_OPTION_SCHEMA, query([1, 2, 1]), "cross_page_duplicate"),
                                    (PAGED_OPTION_SCHEMA, query([1, 1, 2]), "default_distinct_total_mismatch")):
            with self.subTest(schema=schema, rows=rows), self.assertRaisesRegex(ValueError, error):
                fixture_witness(self.directory, self.spec, rows, [option], schema=schema)
        for option_rows in ([1, 2, 9], [1, 1, 2]):
            proof = fixture_witness(self.directory, self.spec, default, [query(option_rows)], schema=PAGED_OPTION_SCHEMA)
            self.assertEqual((proof["mode"], proof["missing_from_default"]), ("option_scopes", 1))

    def test_large_table_proof_checks_point_totals_against_native_values(self):
        self.spec.id = "JL254"
        self.spec.source["native_filter_request_binding"] = {"filter_1": "point"}

        def point_query(values):
            result = query(range(len(values)))
            points = iter(values)
            for page in result["pages"]:
                for row in page["rows"]:
                    row["point"] = next(points)
            return result

        default = point_query(["0", "0", "1"])
        proof = fixture_witness(self.directory, self.spec, default, [point_query(["0", "0"])], schema=PAGED_OPTION_SCHEMA)
        self.write_proof(proof)
        self.assertEqual(check_coverage(self.spec, self.directory), "default_covers_options")
        self.assertEqual(proof["option_totals_matched"], 1)
        with self.assertRaisesRegex(ValueError, "option_total_mismatch"):
            fixture_witness(self.directory, self.spec, default, [point_query(["0"])], schema=PAGED_OPTION_SCHEMA)

    def test_all_empty_matches_and_manual_flag_are_insufficient(self):
        with self.assertRaisesRegex(ValueError, "nonempty_witness_required"):
            coverage_receipt(self.spec, TREE, NATIVE_SHA, PERIOD, query([]),
                             {key: query([], key) for key in self.options})
        self.spec.source["all_options_verified"] = True
        province = SimpleNamespace(id="jilin", instance=lambda: self.directory)
        self.assertEqual(check_coverage(self.spec, self.directory), "pending")
        with self.assertRaisesRegex(ValueError, "required:JL001"):
            require_coverage(province, {self.spec.id: self.spec})

    def test_scenario_empty_evidence_requires_both_reviewed_months_and_all_options(self):
        self.spec.id = "JL304"
        self.spec.period["kind"] = "month"
        self.spec.source.update(native_filter_request_binding={"filter_1": "data.marketId"},
                                native_filter_default_blank=True)
        months = ("2026-07", "2026-10")
        rounds = {}
        for index, month in enumerate(months):
            response = {**query([]), "period": month}
            rounds[month] = fixture_witness(self.directory, self.spec, response, [response] * 27,
                                            verify_empty_round=True, attempt_offset=index * 3000)["witness"]
        receipt = replay_empty_witnesses(self.spec, self.directory, rounds)
        self.assertEqual(receipt["mode"], EMPTY_WITNESS_MODE)
        self.assertEqual(receipt["periods"], list(months))
        self.write_proof({**receipt, "witness": rounds})
        self.assertEqual(check_coverage(self.spec, self.directory), EMPTY_WITNESS_MODE)
        with self.assertRaisesRegex(ValueError, "empty_witness_periods_incomplete"):
            replay_empty_witnesses(self.spec, self.directory, {months[0]: rounds[months[0]]})
        changed = {**rounds, months[1]: {**rounds[months[1]], "queries": {}}}
        with self.assertRaisesRegex(ValueError, "empty_witness_scope_mismatch"):
            replay_empty_witnesses(self.spec, self.directory, changed)
        same_attempts = {**query([]), "period": months[1]}
        changed[months[1]] = fixture_witness(self.directory, self.spec, same_attempts, [same_attempts] * 27,
                                             verify_empty_round=True)["witness"]
        with self.assertRaisesRegex(ValueError, "empty_witness_attempt_reused"):
            replay_empty_witnesses(self.spec, self.directory, changed)
        nonempty = {**query([1]), "period": months[1]}
        changed[months[1]] = fixture_witness(self.directory, self.spec, nonempty, [nonempty] * 27)["witness"]
        with self.assertRaisesRegex(ValueError, "empty_witness_nonempty"):
            replay_empty_witnesses(self.spec, self.directory, changed)

    def test_admitted_empty_evidence_reserves_the_first_nonempty_period_once(self):
        self.spec.id = "JL304"
        self.spec.period["kind"] = "month"
        self.spec.source.update(native_filter_request_binding={"filter_1": "data.marketId"},
                                native_filter_default_blank=True, filter_coverage_sha256=NATIVE_SHA)
        state = StateStore(self.directory / "state")
        state.write("jilin_filter_admissions", {"JL304": {"mode": EMPTY_WITNESS_MODE, "sha256": NATIVE_SHA}})
        state.write(filter_trial.TRIALS, {"JL304": {"period": "2026-10", "status": "completed", "result": EMPTY_WITNESS_MODE,
                                                   "receipt_sha256": NATIVE_SHA}})
        engine = SimpleNamespace(state=state, ledger=Mock())
        engine.ledger.db.execute.return_value.fetchone.return_value = None
        filter_trial.queue_nonempty_recheck(engine, self.spec, "2026-10", 1)
        self.assertEqual(state.read(filter_trial.TRIALS)["JL304"]["status"], "completed")
        filter_trial.queue_nonempty_recheck(engine, self.spec, "2026-11", 2)
        first = state.read(filter_trial.TRIALS)["JL304"]
        self.assertEqual((first["status"], first["period"], first["max_queries"]), ("pending", "2026-11", 56))
        filter_trial.queue_nonempty_recheck(engine, self.spec, "2026-12", 3)
        self.assertEqual(state.read(filter_trial.TRIALS)["JL304"], first)

    def test_pager_only_witness_and_tamper_detection(self):
        receipt = fixture_witness(self.directory, self.spec)
        file = self.write_proof(receipt)
        self.assertEqual(check_coverage(self.spec, self.directory), "no_filters")
        file.write_bytes(file.read_bytes() + b"\n")
        self.assertEqual(check_coverage(self.spec, self.directory), "invalid")

    def test_wrong_original_or_asserted_rows_cannot_pass_admission(self):
        proof = fixture_witness(self.directory, self.spec, query([1, 2]), [query([1]), query([1, 2])])
        self.write_proof({**proof, "default_rows": 1})
        self.assertEqual(check_coverage(self.spec, self.directory), "invalid")
        self.write_proof(proof)
        digest = proof["witness"]["queries"][""][0]["sha256"]
        (self.directory / "originals" / digest).unlink()
        self.assertEqual(check_coverage(self.spec, self.directory), "invalid")

    def test_one_formal_attempt_cannot_be_counted_as_two_choices(self):
        proof = fixture_witness(self.directory, self.spec, query([1]), [query([1]), query([1])])
        queries = proof["witness"]["queries"]
        queries[proof["scopes"][0]][0]["attempt"] = queries[""][0]["attempt"]
        self.write_proof(proof)
        self.assertEqual(check_coverage(self.spec, self.directory), "invalid")

    def test_native_option_matches_exact_typed_body_and_default_excludes_the_option(self):
        picked, option = fixture_choice(self.spec.id, 1)
        survey = json.dumps({"dataset": self.spec.id, "complete": True, "control_count": 1,
            "controls": [{"pagination": False, "kind": "element", "position": 1, "modelBound": True}],
            "opened": [{"position": 1, "options": [option]}]})
        self.spec.source["native_filter_request_binding"] = {"filter_1": "filter"}
        query = {"path": "/fixture", "method": "POST", "match_request_body": {"date": PERIOD}}
        bound = bind_native_option(self.spec, picked, query, survey)
        frame = object()
        request = SimpleNamespace(url="https://example.invalid/fixture", method="POST")
        request.post_data_json = {"date": PERIOD, "filter": 1}
        self.assertTrue(_matches(request, frame, frame, bound))
        request.post_data_json["filter"] = True
        self.assertFalse(_matches(request, frame, frame, bound))
        self.assertFalse(_matches(request, frame, frame, {**query, "_jilin_filter_default_absent": ("filter",)}))
        del request.post_data_json["filter"]
        self.assertFalse(_matches(request, frame, frame, bound))
        self.assertTrue(_matches(request, frame, frame, {**query, "_jilin_filter_default_absent": ("filter",)}))

        self.spec.source["native_filter_request_binding"] = {"filter_1": "data.filter"}
        query["match_request_body"] = {"data.month": "2026-02"}
        nested_bound = bind_native_option(self.spec, picked, query, survey)
        nested_default = {**query, "_jilin_filter_default_absent": ("data.filter",)}
        request.post_data_json = {"data": {"month": "2026-02", "filter": 1}}
        self.assertTrue(_matches(request, frame, frame, nested_bound))
        self.assertFalse(_matches(request, frame, frame, nested_default))
        del request.post_data_json["data"]["filter"]
        self.assertFalse(_matches(request, frame, frame, nested_bound))
        self.assertTrue(_matches(request, frame, frame, nested_default))

    def test_proof_uses_a_distinct_attempt_and_rejects_other_scope_or_extra_wire_result(self):
        ledger = Ledger(self.directory / "ledger.sqlite3", clock=lambda: 5.0)
        self.addCleanup(ledger.close)
        initialize_accounting(ledger)
        proof_id = "b" * 64
        picked, _ = fixture_choice(self.spec.id, 1)
        scope = proof_scope(proof_id, picked) + ".p0001"
        identity = TaskIdentity("jilin", "fixture-account", self.spec.id, {"kind": "day", "label": PERIOD},
                                {**picked, "_jilin_filter_proof": proof_id, "_page_size": 2}, 1)
        attempt = ledger.begin("collect", self.spec.id, PERIOD, scope, identity=identity)
        ledger.finish(attempt, "success", http_status=200)
        wire = ("fixture-run", 1, attempt, 5.0, 5.0, 1, "finished", "POST", "/fixture", 200, None)
        ledger._write("INSERT INTO production_requests VALUES(?,?,?,?,?,?,?,?,?,?,?)", wire)
        self.assertEqual(ledger_query(ledger, self.spec, PERIOD, picked, 1, attempt, proof_id), 2)
        with self.assertRaisesRegex(ValueError, "attempt_not_verified"):
            ledger_query(ledger, self.spec, PERIOD, {}, 1, attempt, proof_id)
        ledger._write("INSERT INTO production_requests VALUES(?,?,?,?,?,?,?,?,?,?,?)", (wire[0], 2, *wire[2:]))
        with self.assertRaisesRegex(ValueError, "wire_not_verified"):
            ledger_query(ledger, self.spec, PERIOD, picked, 1, attempt, proof_id)

    def test_retried_proof_page_must_bind_to_its_formal_refund_receipt(self):
        from pmos.production_jilin_review import REVIEW_RECEIPTS

        ledger = Ledger(self.directory / "ledger.sqlite3", clock=lambda: 5.0)
        self.addCleanup(ledger.close)
        initialize_accounting(ledger)
        proof_id = "b" * 64
        scope = proof_scope(proof_id, {}) + ".p0002"
        dimensions = {"_jilin_filter_proof": proof_id, "_page_size": 2}
        period = {"kind": "day", "label": PERIOD}
        identity = TaskIdentity("jilin", "fixture-account", self.spec.id, period, dimensions, 2)
        refunded = ledger.begin("collect", self.spec.id, PERIOD, scope, identity=identity)
        ledger.not_sent(refunded, "production_site_unavailable")
        retry_identity = TaskIdentity("jilin", "fixture-account", self.spec.id, period,
                                      {**dimensions, "_jilin_filter_retry_after": refunded}, 2)
        retried = ledger.begin("collect", self.spec.id, PERIOD, scope, identity=retry_identity)
        ledger.finish(retried, "success", http_status=200)
        ledger._write("INSERT INTO production_requests VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                      ("fixture-run", 1, retried, 5.0, 5.0, 1, "finished", "POST", "/fixture", 200, None))
        with self.assertRaisesRegex(ValueError, "query_retry_receipt_mismatch"):
            ledger_query(ledger, self.spec, PERIOD, {}, 2, retried, proof_id)
        entry = {"dataset": self.spec.id, "period": PERIOD, "scope": scope, "proof_id": proof_id,
                 "decision": RESUME_REFUNDED_PROOF, "attempt": refunded, "no_original": True}
        ledger._write(REVIEW_RECEIPTS)
        ledger._write("INSERT INTO jilin_attempt_reviews VALUES(?,?,?)", (refunded, json.dumps(entry), APPROVAL))
        self.assertEqual(ledger_query(ledger, self.spec, PERIOD, {}, 2, retried, proof_id), 2)

    def test_disclosure_status_snapshot_matches_native_pagination_and_selected_state(self):
        path = "/px-settlement-infpubmeex/ipApplyDisclosureInfo/queryPage"
        spec = SimpleNamespace(id="JL225", period={"kind": "snapshot"},
                               request={"path": path, "pagination": {"page": "args.1", "page_size": 20}},
                               source={"native_filter_request_binding": {"filter_1": "data.state"},
                                       "native_filter_default_blank": True})
        option = {"label": "Synthetic status", "value": "synthetic", "disabled": False}
        selected = {"filter_1": option_id(spec.id, 1, option)}
        control = {"kind": "element", "position": 1, "label": "状态", "modelBound": True,
                   "pagination": False, "multiple": False, "nativeValue": ""}
        survey = {"dataset": spec.id, "complete": True, "control_count": 1, "controls": [control],
                  "opened": [{"position": 1, "options": [option]}]}
        query = {"path": path, "method": "POST", "args": [PERIOD, 2, 20]}
        default = default_filter_request(spec, query)
        bound = bind_native_option(spec, selected, query, json.dumps(survey))
        frame = object()
        request = SimpleNamespace(url="https://example.invalid" + path, method="POST")
        request.post_data_json = {"pageInfo": {"pageNum": 2, "pageSize": 20}, "data": {"state": ""}}
        self.assertTrue(_matches(request, frame, frame, default))
        self.assertFalse(_matches(request, frame, frame, bound))
        request.post_data_json["data"]["state"] = "synthetic"
        self.assertTrue(_matches(request, frame, frame, bound))
        request.post_data_json["pageInfo"]["pageNum"] = 1
        self.assertFalse(_matches(request, frame, frame, bound))
        control["nativeValue"] = "synthetic"
        with self.assertRaisesRegex(ValueError, "native_filter_model_not_bound"):
            tree_from_survey(survey)

    def test_member_snapshot_default_and_singleton_proof_match_the_exact_array(self):
        spec = SimpleNamespace(id="JL594", period={"kind": "snapshot"}, request={"path": "/fixture"},
                               source={"native_filter_request_binding": {"filter_1": "data.generatorType"},
                                       "native_filter_member_page_size": 500})
        option = {"label": "Synthetic power type", "value": "synthetic", "disabled": False}
        selection = {"filter_1": option_id(spec.id, 1, option)}
        field = {"kind": "element", "position": 1, "label": "电源类型", "modelBound": True,
                 "pagination": False, "multiple": True, "nativeValue": []}
        survey = json.dumps({"dataset": spec.id, "complete": True, "control_count": 1, "controls": [field],
                             "opened": [{"position": 1, "options": [option]}]})
        query = {"path": "/fixture", "method": "POST", "match_request_body": {"pageInfo.pageSize": 500}}
        default = default_filter_request(spec, query)
        selected = bind_native_option(spec, selection, query, survey)
        frame = object()
        for value, default_matches, selected_matches in (([], True, False), (["synthetic"], False, True),
                ("synthetic", False, False), (["synthetic", "extra"], False, False)):
            request = SimpleNamespace(url="https://example.invalid/fixture", method="POST",
                                      post_data_json={"data": {"generatorType": value}, "pageInfo": {"pageSize": 500}})
            with self.subTest(value=value):
                self.assertEqual(_matches(request, frame, frame, default), default_matches)
                self.assertEqual(_matches(request, frame, frame, selected), selected_matches)

        ledger = Ledger(self.directory / "ledger.sqlite3", clock=lambda: 5.0)
        self.addCleanup(ledger.close)
        initialize_accounting(ledger)
        proof_id = "b" * 64
        scope = proof_scope(proof_id, selection) + ".p0001"
        identity = TaskIdentity("jilin", "fixture-account", spec.id, {"kind": "snapshot", "label": PERIOD},
                                {**selection, "_jilin_filter_proof": proof_id, "_page_size": 500}, 1)
        attempt = ledger.begin("collect", spec.id, PERIOD, scope, identity=identity)
        ledger.finish(attempt, "success", http_status=200)
        ledger._write("INSERT INTO production_requests VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                      ("fixture-run", 1, attempt, 5.0, 5.0, 1, "finished", "POST", "/fixture", 200, None))
        self.assertEqual(ledger_query(ledger, spec, PERIOD, selection, 1, attempt, proof_id), 500)
