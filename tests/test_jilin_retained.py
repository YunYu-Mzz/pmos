"""Synthetic production handoff originals, with no browser or network."""
from contextlib import closing
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from pmos import production_jilin_retained as retained, production_recheck as rechecks, queue_compat
from pmos.adapters import jilin
from pmos.archive import Archive
from pmos.contracts import canonical
from pmos.engine import collection_page_scope, task_identity
from pmos.ledger import Ledger
from pmos.production_accounting import initialize_accounting
from pmos.production_handoff import SOURCE
from sampling_helpers import profile

PERIOD, ACCOUNT, SNAPSHOT = "2026-01-19", "fixture-account", "a" * 64


class RetainedTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        province, _ = profile(self.root, scoped=True)
        self.spec = province.datasets()["fixture"]
        self.spec.source["decoder_contract"].update(response_period_fields=["date"], response_period_format="iso_day")
        self.spec.request["match_request_body"] = {"date": "{date}"}
        self.scope, _ = self.spec.scope_items()[0]
        self.instance = self.root / "production"
        self.ledger = self.enterContext(closing(Ledger(self.instance / "ledger.sqlite3")))
        initialize_accounting(self.ledger)
        self.ledger.db.executescript(rechecks.SCHEMA)

    def identity(self, page):
        return task_identity("jilin", ACCOUNT, self.spec, PERIOD, self.scope, page=page)

    def raw(self, page, total, date=PERIOD):
        return canonical({"status": 200, "data": {"records": [{"date": date, "value": page}] if total else [],
                                                  "current": page, "size": 1, "total": total}})

    def handoff(self, pages):
        archive, rows, records = Archive(self.instance / "samples", "jilin"), [], []
        for page, total, raw in pages:
            identity = self.identity(page)
            state, outcome = ("saved", "success") if total else ("empty", "empty")
            rows.append(queue_compat.LegacyTask(f"sample-attempt:{page}", self.spec.id, outcome, state,
                                                True, identity, facts_sha256="b" * 64))
            record = archive.store(self.spec.id, PERIOD, raw, ".json", scope=f"{self.scope}.p{page}",
                                   acquisition="sampling_handoff", identity_key=identity.key, source_attempt_id=page)
            self.ledger.db.execute("INSERT INTO production_sample_pages VALUES(?,?,?,?)",
                                   (identity.key, record["path"], record["sha256"], state))
            records.append(record)
        queue_compat.import_sampling_shadow(self.ledger, rows, "jilin", ACCOUNT, snapshot_sha256=SNAPSHOT)
        self.ledger.grant_handoff({"version": 1, "province": "jilin", "account_alias": ACCOUNT,
                                   "legacy_owner": {"stopped_evidence": True}, "scope": [self.spec.id],
                                   "snapshots": [{"source_id": SOURCE, "snapshot_sha256": SNAPSHOT}],
                                   "request_budget": 10, "code_sha": "fixture", "approval": "fixture",
                                   "session": {}, "seeding": "legacy_pending_only"})
        self.ledger.seed(self.spec.id, [PERIOD], scope=self.scope)
        return records

    def plan(self):
        return retained.retained_period(self.ledger, self.instance, "jilin", ACCOUNT, self.spec, PERIOD,
                                        self.scope, jilin)

    def page(self, page):
        return retained.retained_page(self.ledger, self.instance, self.identity(page), self.spec, PERIOD, jilin)

    def save(self, plan):
        with self.ledger.db:
            self.ledger.db.execute("BEGIN IMMEDIATE")
            return retained.save_retained_period(self.ledger, self.instance, "jilin", self.spec, PERIOD,
                                                 self.scope, plan)

    def test_two_page_plan_uses_both_verified_sample_bytes_and_settles_with_no_attempts(self):
        samples = self.handoff([(page, 2, self.raw(page, 2)) for page in (1, 2)])
        plan = self.plan()
        self.assertEqual(plan["records"], 2)
        self.assertFalse(any(page["result"].parsed.pagination["all_pages_verified"] for page in plan["pages"]))
        self.assertFalse((self.instance / "original").exists())
        accepted = self.save(plan)
        self.assertEqual((accepted["outcome"], accepted["records"]), ("saved", 2))
        archive = Archive(self.instance / "original", "jilin")
        originals = archive.records()
        for page, source, original in zip((1, 2), samples, originals):
            self.assertEqual(original["scope"], collection_page_scope(self.scope, page))
            self.assertEqual(original["source_attempt_id"], page)
            self.assertEqual(original["sha256"], source["sha256"])
            self.assertTrue(archive.verify(original))
        task = self.ledger.task(self.spec.id, PERIOD, self.scope)
        self.assertEqual((task["status"], task["reason"], task["artifact_sha256"]),
                         ("saved", "pages=2,records=2", samples[-1]["sha256"]))
        self.assertEqual(self.ledger.db.execute("SELECT COUNT(*) FROM attempts").fetchone()[0], 0)

    def test_sparse_page_can_be_audited_but_cannot_settle_period(self):
        self.handoff([(2, 2, self.raw(2, 2))])
        self.assertIsNone(self.page(1))
        self.assertEqual(self.page(2).parsed.pagination["page"], 2)
        self.assertIsNone(self.plan())
        self.assertEqual(self.ledger.task(self.spec.id, PERIOD, self.scope)["status"], "pending")

    def test_pages_individually_valid_but_different_totals_cannot_settle_period(self):
        self.handoff([(1, 2, self.raw(1, 2)), (2, 3, self.raw(2, 3))])
        self.assertIsNotNone(self.page(2))
        with self.assertRaisesRegex(ValueError, "production_pagination_total_inconsistent"):
            self.plan()

    def test_rejects_retained_bytes_from_wrong_period_even_when_manifest_and_hash_match(self):
        self.handoff([(1, 1, self.raw(1, 1, date="2026-01-20"))])
        with self.assertRaisesRegex(ValueError, "jilin_period_echo_mismatch"):
            self.plan()

    def test_rejects_corrupted_original_without_archiving(self):
        sample, = self.handoff([(1, 1, self.raw(1, 1))])
        path = self.instance / "samples" / sample["path"]
        path.write_bytes(path.read_bytes().replace(b"2026-01-19", b"2026-01-20"))
        self.assertNotEqual(hashlib.sha256(path.read_bytes()).hexdigest(), sample["sha256"])
        with self.assertRaisesRegex(ValueError, "jilin_retained_original_hash_mismatch"):
            self.plan()
        self.assertFalse((self.instance / "original").exists())

    def test_empty_sample_needs_formal_period_recheck_and_reuses_only_exact_attempt(self):
        raw = self.raw(1, 0)
        self.handoff([(1, 0, raw)])
        self.assertIsNone(self.plan())
        self.ledger.db.execute("UPDATE tasks SET reason=? WHERE dataset=?", (rechecks.PURPOSE, self.spec.id))
        attempt = self.ledger.begin("collect", self.spec.id, PERIOD, collection_page_scope(self.scope, 1),
                                    identity=self.identity(1), sampling_recheck=1)
        response = Archive(self.instance / "responses", "jilin")
        response.store(self.spec.id, PERIOD, raw, ".json", scope=f"attempt_{attempt}", outcome="empty")
        self.ledger.finish(attempt, "empty", http_status=200, reason=rechecks.EMPTY)
        result = self.save(self.plan())
        self.assertEqual((result["outcome"], result["records"], result["artifact_sha256"]), ("empty", 0, None))
        task = self.ledger.task(self.spec.id, PERIOD, self.scope)
        self.assertEqual((task["status"], task["reason"]), ("empty", rechecks.EMPTY))
        self.assertFalse((self.instance / "original").exists())

    def test_empty_sample_with_missing_source_is_invalid_instead_of_a_recheck_candidate(self):
        sample, = self.handoff([(1, 0, self.raw(1, 0))])
        (self.instance / "samples" / sample["path"]).unlink()
        with self.assertRaisesRegex(ValueError, "jilin_retained_original_missing_or_invalid"):
            self.plan()
