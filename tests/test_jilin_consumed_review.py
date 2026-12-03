"""Review consumed Jilin sampling pages through the offline production CLI."""

from contextlib import ExitStack, closing, redirect_stderr, redirect_stdout
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from pmos import cli, queue_compat
from pmos.archive import Archive
from pmos.browser.observation import province_owner
from pmos.contracts import canonical
from pmos.engine import collection_page_scope, task_identity
from pmos.ledger import Ledger
from pmos.production_accounting import ProductionLog, initialize_accounting
from pmos.production_handoff import SOURCE
from pmos.production_jilin_consumed import IDENTITY
from pmos.province import Province, province_ids
from pmos.state import StateStore
from sampling_helpers import profile
from test_production import ACCOUNT, CODE, set_production
from test_production_lifecycle import tree_sha


FAILED_PERIOD = "2026-01-19"
UNKNOWN_PERIOD = "2026-01-20"
COMPLETE_PERIOD = "2026-01-21"
FORMAL_PERIOD = "2026-01-22"
SNAPSHOT = "a" * 64
APPROVAL = "  同意复核这次合成故障。\n  "


class JilinConsumedReview(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(TemporaryDirectory())).resolve()
        province, _ = profile(self.root, scoped=True)
        set_production(province)
        profiles = self.root / "provinces"
        load = Province.load
        stack.enter_context(patch.dict(os.environ, PMOS_DATA=str(self.root / "instances")))
        stack.enter_context(patch.object(cli, "PROVINCES", profiles))
        stack.enter_context(patch.object(cli, "province_ids", return_value=province_ids(profiles)))
        stack.enter_context(patch.object(cli, "_adapting_code_revision", return_value=(CODE, "fixture")))
        stack.enter_context(patch.object(Province, "load", side_effect=lambda pid: load(pid, profiles)))
        stack.enter_context(patch("pmos.browser.observation._province_lock_directory", return_value=self.root / "owners"))
        stack.enter_context(patch.object(cli, "_production_page", side_effect=AssertionError("browser_attachment")))
        stack.enter_context(patch.object(Province, "browser_config", side_effect=AssertionError("browser_config_read")))
        self.instance = province.instance()
        self.database = self.instance / "ledger.sqlite3"
        self.state = StateStore(self.instance / "state")
        self.lock = self.state.root / ".worker.lock"
        self.lock.touch(mode=0o600)
        self.spec = province.datasets()["fixture"]
        self.dataset = self.spec.id
        self.scope = self.spec.scope_items()[0][0]
        legacy = [self.sample(1, FAILED_PERIOD, 1, "saved"), self.sample(2, FAILED_PERIOD, 2, "failed"),
                  self.sample(3, UNKNOWN_PERIOD, 1, "unknown"), self.sample(4, COMPLETE_PERIOD, 1, "saved"),
                  self.sample(5, COMPLETE_PERIOD, 2, "saved")]
        with province_owner("jilin"), closing(Ledger(self.database)) as ledger:
            initialize_accounting(ledger)
            queue_compat.import_sampling_shadow(ledger, legacy, "jilin", ACCOUNT, snapshot_sha256=SNAPSHOT)
            ledger.grant_handoff({"version": 1, "province": "jilin", "account_alias": ACCOUNT,
                "legacy_owner": {"stopped_evidence": True}, "scope": [self.dataset],
                "snapshots": [{"source_id": SOURCE, "snapshot_sha256": SNAPSHOT}], "request_budget": 10,
                "code_sha": CODE, "approval": APPROVAL, "session": {}, "seeding": "legacy_pending_only"})
            ledger.seed(self.dataset, [FAILED_PERIOD, UNKNOWN_PERIOD, COMPLETE_PERIOD], scope=self.scope)
            archive = Archive(self.instance / "samples", "jilin")
            for period, page, attempt in ((FAILED_PERIOD, 1, 1), (COMPLETE_PERIOD, 1, 4), (COMPLETE_PERIOD, 2, 5)):
                raw = canonical({"status": 0, "data": {"current": page, "size": 1, "total": 2,
                                                        "records": [{"value": page}]}})
                identity = self.identity(period, page)
                record = archive.store(self.dataset, period, raw, ".json", scope=f"{self.scope}.p{page}",
                                       acquisition="sampling_handoff", identity_key=identity.key,
                                       source_attempt_id=attempt)
                ledger._write("INSERT INTO production_sample_pages VALUES(?,?,?,?)",
                              (identity.key, record["path"], record["sha256"], "saved"))
        self.state.write("page_cursor", {"dataset": self.dataset, "period": FAILED_PERIOD, "scope": self.scope,
                                         "page": 2, "page_size": 1, "records": 1, "reported_total": 2})
        self.state.block(IDENTITY, category="unknown", dataset=self.dataset, keepalive_allowed=False)

    def identity(self, period, page):
        return task_identity("jilin", ACCOUNT, self.spec, period, self.scope, page=page)

    def sample(self, attempt, period, page, status):
        ref = f"sample-attempt:{attempt}"
        return queue_compat.LegacyTask(ref, self.dataset, status, status, True, self.identity(period, page),
                                       facts_sha256=hashlib.sha256(ref.encode()).hexdigest())

    def invoke(self, *arguments):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            status = cli.main(["jilin", "review-consumed", *arguments])
        return status, out.getvalue(), err.getvalue()

    def preview(self):
        before = tree_sha(self.instance)
        status, text, error = self.invoke("--dry-run")
        self.assertEqual((status, error), (0, ""))
        self.assertEqual(tree_sha(self.instance), before)
        return json.loads(text)

    def assert_refusal(self, reason, *arguments):
        before = tree_sha(self.instance)
        self.assertEqual(self.invoke(*arguments), (2, "", f"error: {reason}\n"))
        self.assertEqual(tree_sha(self.instance), before)

    def test_dry_run_keeps_files_and_exposes_exact_pages(self):
        preview = self.preview()
        self.assertTrue(preview["can_clear_block"])
        self.assertEqual(preview["pending_scanned"], 3)
        failed, unknown, complete = preview["tasks"]
        self.assertEqual((failed["action"], unknown["action"], complete["action"]), ("isolate", "isolate", "assemble"))
        self.assertEqual([(match["page"], match["action"]) for match in failed["matches"]], [(1, "retained"), (2, "isolate")])
        self.assertEqual(unknown["matches"][0]["sampling"], [{"ref": "sample-attempt:3", "status": "unknown"}])
        self.assertEqual((complete["pages"], complete["records"]), (2, 2))

    def test_approval_settles_periods_and_preserves_attempts(self):
        self.assert_refusal("approval_required")
        status, text, error = self.invoke("--approval", APPROVAL)
        self.assertEqual((status, error), (0, ""))
        result = json.loads(text)
        self.assertEqual(result["block_cleared"], IDENTITY)
        self.assertIsNone(self.state.blocked())
        self.assertIsNone(self.state.read("page_cursor"))
        with closing(Ledger(self.database, read_only=True, immutable=True)) as ledger:
            for period, page in ((FAILED_PERIOD, 2), (UNKNOWN_PERIOD, 1)):
                item = ledger.task(self.dataset, period, self.scope)
                self.assertEqual((item["status"], item["reason"]), ("failed", "isolated:" + IDENTITY))
                self.assertTrue(ledger.consumed_identity(self.identity(period, page).key))
                self.assertIsNone(ledger.task(self.dataset, period, collection_page_scope(self.scope, page)))
            saved = ledger.task(self.dataset, COMPLETE_PERIOD, self.scope)
            self.assertEqual((saved["status"], saved["reason"]), ("saved", "pages=2,records=2"))
            self.assertEqual(ledger.db.execute("SELECT COUNT(*) FROM attempts").fetchone()[0], 0)
            self.assertEqual(ledger.db.execute("SELECT COUNT(*) FROM production_requests").fetchone()[0], 0)
            self.assertEqual(ledger.db.execute("SELECT approval FROM production_consumed_reviews").fetchone()[0], APPROVAL)
        events = [json.loads(line) for line in (self.state.root / "events.jsonl").read_text().splitlines()]
        self.assertEqual([event["approval"] for event in events if event["phase"] == "production_consumed_reviewed"], [APPROVAL])

    def test_unrelated_block_and_wrong_page_cursor_refuse_unchanged(self):
        original = self.state.blocked()
        self.state.write("block", {**original, "reason": "observation_http_429", "category": "rate_limit"})
        self.assertFalse(self.preview()["can_clear_block"])
        self.assert_refusal("production_consumed_block_not_matched", "--approval", APPROVAL)
        self.state.write("block", original)
        self.state.write("page_cursor", {**self.state.read("page_cursor"), "page": 1})
        self.assertFalse(self.preview()["can_clear_block"])
        self.assert_refusal("production_consumed_block_not_matched", "--approval", APPROVAL)

    def test_formal_unknown_needs_separate_review(self):
        with closing(Ledger(self.database)) as ledger:
            ledger.seed(self.dataset, [FORMAL_PERIOD], scope=self.scope)
            attempt = ledger.begin("collect", self.dataset, FORMAL_PERIOD, collection_page_scope(self.scope, 1),
                                   identity=self.identity(FORMAL_PERIOD, 1))
            log = ProductionLog(ledger, "synthetic-run")
            log.attempt = attempt
            log.append({"event": "business_request", "sequence": 1, "method": "POST", "path": self.spec.request["path"]})
            log.append({"event": "business_response", "sequence": 1, "outcome": "unknown"})
            ledger.finish(attempt, "unknown", reason="observation_unknown_request")
        formal = self.preview()["tasks"][-1]
        self.assertEqual(formal["action"], "review")
        self.assertEqual(formal["matches"][0]["formal"], [{"attempt": attempt, "status": "unknown"}])
        self.assert_refusal("production_consumed_requires_separate_review", "--approval", APPROVAL)

    def test_review_refuses_running_worker(self):
        with self.lock.open("rb") as descriptor:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assert_refusal("production_instance_worker_owned", "--dry-run")
            self.assert_refusal("production_instance_worker_owned", "--approval", APPROVAL)
