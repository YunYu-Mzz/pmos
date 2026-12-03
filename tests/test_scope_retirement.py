"""Offline retirement of duplicate datasets from an approved handoff."""
import json
import os
import unittest
from argparse import Namespace
from unittest.mock import patch

from pmos import cli
from pmos.engine import Engine
from pmos.ledger import Ledger
from pmos.province import Province
from pmos.queue_compat import QueueContext, import_shadow
from pmos.state import LAST_PAGE_CURSOR, StateStore

from helpers import FakeTransport, TempDir, dataset, make_province


class ScopeRetirement(unittest.TestCase):
    def setUp(self):
        self.tmp = TempDir()
        self.addCleanup(self.tmp.cleanup)
        self.data = self.tmp.path / "data"
        patcher = patch.dict(os.environ, {"PMOS_DATA": str(self.data)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.province = make_province(self.tmp.path, [
            dataset("alias"), dataset("duplicate"), dataset("other"), dataset("new"),
        ])
        self.instance = self.province.instance()
        self.instance.mkdir(parents=True)
        self.ledger = Ledger(self.instance / "ledger.sqlite3")
        with patch("pmos.queue_compat.PROVINCES", {"testland", "liaoning", "anhui", "shanxi"}):
            import_shadow(self.ledger, [], QueueContext("testland", "acct"),
                          source_id="queue", snapshot_sha256="a" * 64)
        self.ledger.grant_handoff({
            "version": 1, "province": "testland", "account_alias": "acct",
            "legacy_owner": {"stopped_evidence": "fixture"},
            "snapshots": [{"source_id": "queue", "snapshot_sha256": "a" * 64}],
            "scope": ["alias", "duplicate", "other"], "request_budget": 100,
            "code_sha": "c", "approval": "fixture", "session": {}, "seeding": "spec_periods",
        })
        for name in ("alias", "duplicate", "other"):
            self.ledger.seed(name, ["2026-11-20"])
        self.ledger.seed("duplicate", ["2026-11-19"])
        self.ledger.settle_task("duplicate", "2026-11-19", "saved", sha256="saved-sha")
        self.ledger.seed("duplicate", ["2026-11-18"])
        self.ledger.settle_task("duplicate", "2026-11-18", "empty")
        self.ledger.seed("duplicate", ["2026-11-17"])
        self.ledger.settle_task("duplicate", "2026-11-17", "failed", reason="fixture-failure")

    def tearDown(self):
        self.ledger.close()

    def test_retirement_is_transactional_and_filters_collection(self):
        result = self.ledger.retire_scope([
            {"dataset": "duplicate", "alias_of": "alias", "reason": "same_request_as_alias"}
        ], "用户同意移出重复指标")
        self.assertEqual(result["skipped"], 1)
        handoff = self.ledger.handoff()
        self.assertEqual(handoff["scope"], ["alias", "other"])
        self.assertEqual(handoff["seeded"], ["alias", "other"])
        self.assertEqual(handoff["retired"], [{"dataset": "duplicate", "alias_of": "alias"}])
        rows = {row["period"]: (row["status"], row["reason"])
                for row in self.ledger.db.execute(
                    "SELECT period,status,reason FROM tasks WHERE dataset='duplicate'")}
        self.assertEqual(rows["2026-11-20"], ("skipped", "retired_scope:alias"))
        self.assertEqual(rows["2026-11-19"], ("saved", None))
        self.assertEqual(rows["2026-11-18"], ("empty", None))
        self.assertEqual(rows["2026-11-17"], ("failed", "fixture-failure"))
        self.assertEqual(self.ledger.seed("duplicate", ["2026-11-16"]), 0)
        self.assertIsNone(self.ledger.task("duplicate", "2026-11-16"))

        engine = Engine(self.province, FakeTransport(), instance=self.instance, account_alias="acct")
        try:
            self.assertEqual([spec.id for spec in engine.collection_specs()], ["alias", "other"])
            engine.state.write("priority_datasets", [{"dataset": "duplicate", "items": None},
                                                       {"dataset": "other", "items": None}])
            self.assertEqual([spec.id for spec in engine._prioritized(engine.collection_specs())], ["other", "alias"])
        finally:
            engine.ledger.close()

        self.ledger.extend_scope(["alias", "other", "new"], ["alias", "other", "new"], "继续新增")
        self.assertEqual(self.ledger.handoff()["scope"], ["alias", "other", "new"])
        with self.assertRaisesRegex(ValueError, "scope_dataset_retired"):
            self.ledger.extend_scope(["alias", "duplicate", "other", "new"],
                                     ["alias", "other", "new"], "恢复重复项")

    def test_rejections_leave_rows_untouched(self):
        before = [tuple(row) for row in self.ledger.db.execute("SELECT * FROM retired_scope")]
        with self.assertRaisesRegex(ValueError, "scope_retirement_unsettled_attempt"):
            attempt = self.ledger.begin("collect", "duplicate", "2026-11-21")
            self.ledger.retire_scope([
                {"dataset": "duplicate", "alias_of": "alias", "reason": "same_request_as_alias"}
            ], "同意")
        self.ledger.db.execute("UPDATE attempts SET outcome='not_sent',finished_at=started_at WHERE id=?", (attempt,))
        self.assertEqual([tuple(row) for row in self.ledger.db.execute("SELECT * FROM retired_scope")], before)

        for plan, error in (
            ([{"dataset": "missing", "alias_of": "alias", "reason": "x"}], "outside_effective_scope"),
            ([{"dataset": "duplicate", "alias_of": "missing", "reason": "x"}], "alias_outside_effective_scope"),
            ([{"dataset": "duplicate", "alias_of": "alias", "reason": "x"},
              {"dataset": "alias", "alias_of": "duplicate", "reason": "x"}], "scope_alias_retired_together"),
            ([{"dataset": "duplicate", "alias_of": "alias", "reason": "x"},
              {"dataset": "duplicate", "alias_of": "alias", "reason": "x"}], "scope_retirement_duplicate_dataset"),
        ):
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                self.ledger.retire_scope(plan, "同意")
        with self.assertRaisesRegex(ValueError, "approval_required"):
            self.ledger.retire_scope([{"dataset": "duplicate", "alias_of": "alias", "reason": "x"}], " ")
        with self.assertRaisesRegex(ValueError, "in_flight_cursor"):
            self.ledger.retire_scope([{"dataset": "duplicate", "alias_of": "alias", "reason": "x"}],
                                     "同意", in_flight=["duplicate"])
        self.assertEqual([tuple(row) for row in self.ledger.db.execute("SELECT * FROM retired_scope")], before)

    def test_prioritize_rejects_retired_dataset_without_state_write(self):
        self.ledger.retire_scope([{"dataset": "duplicate", "alias_of": "alias", "reason": "x"}], "同意")
        args = Namespace(datasets="duplicate", clear=False)
        with self.assertRaisesRegex(ValueError, "prioritize_datasets_outside_scope"):
            cli.cmd_prioritize(self.province, args)
        self.assertFalse((self.instance / "state" / "priority_datasets.json").exists())

    def test_retirement_also_respects_a_parked_page_cursor(self):
        state = StateStore(self.instance / "state")
        state.write(LAST_PAGE_CURSOR, {"dataset": "duplicate", "period": "2026-11-20", "scope": "choice", "page": 2})
        plan = [{"dataset": "duplicate", "alias_of": "alias", "reason": "same_request_as_alias"}]
        with self.assertRaisesRegex(ValueError, "scope_retirement_in_flight_cursor"):
            self.ledger.retire_scope(plan, "同意", in_flight=[])
        self.assertIn("duplicate", self.ledger.handoff()["scope"])
        self.assertEqual(self.ledger.task("duplicate", "2026-11-20", "")["status"], "pending")

    def test_status_reports_retired_count(self):
        self.ledger.retire_scope([{"dataset": "duplicate", "alias_of": "alias", "reason": "x"}], "同意")
        from pmos.reporting import ledger_snapshot, status_metrics
        self.assertEqual(ledger_snapshot(self.ledger.path)["retired"], 1)
        self.assertEqual(status_metrics(self.instance)["retired"], 1)


if __name__ == "__main__":
    unittest.main()
