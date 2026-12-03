"""Jilin's offline production review, using synthetic requests and a private ledger."""

from contextlib import ExitStack, closing, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime, timezone
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from pmos import cli, queue_compat
from pmos.archive import Archive
from pmos.browser.observation import province_owner
from pmos.contracts import TaskIdentity, canonical
from pmos.engine import collection_page_scope, task_identity
from pmos.ledger import Ledger
from pmos.production import (CONSUMED_QUERY, JILIN_MEMBER_LIST_PATH, JILIN_MEMBER_SCOPE_MISSING,
                             JILIN_OPTIONAL_TICKET_MENU, ProductionEngine)
from pmos.production_accounting import ProductionLog, initialize_accounting
from pmos.production_handoff import SOURCE
from pmos.production_jilin_filter_coverage import RESUME_REFUNDED_PROOF, proof_retry_attempts, proof_scope
from pmos.production_jilin_filter_trial import TRIALS, _reviewed_unsent_proof_restart, _trial_id
from pmos.production_jilin_list_retry import checkpoint, open_checkpoint
from pmos.production_jilin_recollect import REOPEN, ZERO_TOTAL_FAILURE, ZERO_TOTAL_ISOLATED
from pmos.production_jilin_unknown_evidence import (FIRST_PAGE_DECISION, FIRST_PAGE_HOLD, LIST_QUERY,
                                                     LIST_TIMEOUT_DECISION, LIST_TIMEOUT_HOLD, PAGE_VIEW_APPROVAL,
                                                     PROOF_UNKNOWN_DECISION)
from pmos.production_jilin_review import (AUTH_REQUEST, DAY_RECOLLECT, DEFAULT_NOT_SENT, INCOMPLETE_ISOLATION, ISOLATE_INCOMPLETE,
                                         ISOLATE_RECOLLECTION, RECOLLECTION_ISOLATION,
                                         _resume_refunded_filter_page,
                                         PAGE_CLICK, PAGE_PERIOD_ISOLATION, PAGE_PERIOD_REASON, REVIEWABLE_REASON,
                                         RATE_LIMIT_REQUEST, RESUME_RATE_LIMIT_PAGE,
                                         RECOLLECT_AFTER_RELOGIN, RELEASE_UNSENT_MEMBER, TARGET_NOT_SENT, TICKET_FAILURE, UNKNOWN_REQUEST,
                                         UNKNOWN_REVIEW_PHASE, list_timeout_counts, list_timeout_threshold_reached)
from pmos.periods import CHINA
from pmos.province import Province, province_ids
from pmos.state import StateStore
from pmos.production_jilin_unknown_evidence import GUARD_UNKNOWN
from sampling_helpers import profile
from test_jilin_filter_coverage import fixture_artifact, fixture_choice
from test_production import ACCOUNT, CODE, set_production
from test_production_lifecycle import tree_sha
from tools.jilin_planned_cutover import reviewed_unknown
from tools.jilin_timeout_recovery import require_guard_cooldown, require_guard_login


PERIOD = "2026-01-19"
APPROVAL = "  同意复核这次合成故障。\n  "


class JilinReviewFixture(unittest.TestCase):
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
        stack.enter_context(patch.object(Province, "load", side_effect=lambda pid: load(pid, profiles)))
        stack.enter_context(patch("pmos.browser.observation._province_lock_directory", return_value=self.root / "owners"))
        stack.enter_context(patch.object(cli, "_production_page", side_effect=AssertionError("browser_attachment")))
        stack.enter_context(patch.object(Province, "browser_config", side_effect=AssertionError("browser_config_read")))
        self.instance = province.instance()
        self.database = self.instance / "ledger.sqlite3"
        self.state = StateStore(self.instance / "state")
        self.lock = self.state.root / ".worker.lock"
        self.lock.touch(mode=0o600)
        spec = self.spec = province.datasets()["fixture"]
        self.spec_path = province.directory / "datasets" / "fixture.json"
        self.scope = spec.scope_items()[0][0]
        self.attempt_scope = collection_page_scope(self.scope, 1)
        self.identity = task_identity("jilin", ACCOUNT, spec, PERIOD, self.scope, page=1)
        self.time = 1000.0

    def prepare_ledger(self, legacy=()):
        spec = self.spec
        with province_owner("jilin"), closing(Ledger(self.database, clock=lambda: self.time)) as ledger:
            initialize_accounting(ledger)
            queue_compat.import_sampling_shadow(ledger, legacy, "jilin", ACCOUNT, snapshot_sha256="a" * 64)
            ledger.grant_handoff({"version": 1, "province": "jilin", "account_alias": ACCOUNT,
                "legacy_owner": {"stopped_evidence": True}, "scope": [spec.id],
                "snapshots": [{"source_id": SOURCE, "snapshot_sha256": "a" * 64}], "request_budget": 10,
                "code_sha": CODE, "approval": APPROVAL, "session": {}, "seeding": "legacy_pending_only"})
            ledger.seed(spec.id, [PERIOD], scope=self.scope)

    def invoke(self, decision="isolated", approval=APPROVAL, fleet_check_log=None):
        out, err = io.StringIO(), io.StringIO()
        arguments = ["--fleet-check-log", str(fleet_check_log)] if fleet_check_log is not None else []
        with redirect_stdout(out), redirect_stderr(err):
            status = cli.main(["jilin", "review-attempt", str(self.attempt), "--decision", decision,
                               "--approval", approval, *arguments])
        return status, out.getvalue(), err.getvalue()

    def assert_refusal(self, reason, **arguments):
        before = tree_sha(self.instance)
        self.assertEqual(self.invoke(**arguments), (2, "", f"error: {reason}\n"))
        self.assertEqual(tree_sha(self.instance), before)


class JilinProductionReview(JilinReviewFixture):
    def setUp(self):
        super().setUp()
        self.prepare_ledger()
        spec = self.spec
        with closing(Ledger(self.database, clock=lambda: self.time)) as ledger:
            self.attempt = ledger.begin("collect", spec.id, PERIOD, self.attempt_scope, identity=self.identity)
            log = ProductionLog(ledger, "synthetic-run")
            log.attempt = self.attempt
            log.append({"event": "business_request", "sequence": 1, "method": "POST", "path": PAGE_CLICK})
            self.time += 0.2
            log.append({"event": "business_response", "sequence": 1, "outcome": "finished", "http_status": 200})
            for sequence in (2, 3):
                self.time += 1
                log.append({"event": "business_aborted", "sequence": sequence, "method": "POST",
                            "path": spec.request["path"], "reason": DEFAULT_NOT_SENT})
            self.time += 0.2
            ledger.finish(self.attempt, "failed", reason=REVIEWABLE_REASON)
        self.state.block(REVIEWABLE_REASON, category="local", dataset=spec.id, keepalive_allowed=False)

    def test_isolation_settles_period_scope_and_keeps_the_consume_record(self):
        status, out, err = self.invoke()
        self.assertEqual((status, err), (0, ""))
        self.assertIsNone(self.state.blocked())
        reviewed = json.loads(out)["reviewed"]
        self.assertEqual((reviewed["scope"], reviewed["attempt_scope"]), (self.scope, self.attempt_scope))
        self.assertEqual((reviewed["navigation_requests"], reviewed["target_not_sent"]), (1, 2))
        with closing(Ledger(self.database, read_only=True, immutable=True)) as ledger:
            item = ledger.task("fixture", PERIOD, self.scope)
            self.assertEqual((item["status"], item["reason"]), ("failed", "isolated:" + REVIEWABLE_REASON))
            self.assertIsNone(ledger.task("fixture", PERIOD, self.attempt_scope))
            self.assertTrue(ledger.consumed_identity(self.identity.key))
            self.assertEqual(ledger.last_attempt("collect")["outcome"], "failed")
            self.assertEqual(ledger.attempts_since_handoff(), 1)
        events = [json.loads(line) for line in (self.state.root / "events.jsonl").read_text().splitlines()]
        self.assertEqual([entry["approval"] for entry in events if entry["phase"] == "attempt_reviewed"], [APPROVAL])
        self.assert_refusal("matching_local_block_required")

    def test_approval_and_byte_preserving_refusal_when_identity_release_requested(self):
        self.assert_refusal("approval_required", approval=" ")
        self.assert_refusal("production_review_isolated_only", decision="not_sent")

    def test_charged_or_unknown_target_is_never_reviewed_as_the_picker_fault(self):
        for outcome, status in (("finished", 200), ("unknown", None)):
            with self.subTest(outcome=outcome), closing(Ledger(self.database)) as ledger:
                ledger.db.execute("UPDATE production_requests SET outcome=?, charged=1, http_status=?, reason=NULL"
                                  " WHERE attempt_id=? AND sequence=2", (outcome, status, self.attempt))
            self.assert_refusal("review_request_evidence_mismatch")

    def test_paged_identity_mismatch_refuses(self):
        with closing(Ledger(self.database)) as ledger:
            ledger.db.execute("UPDATE attempt_identities SET identity_key=? WHERE attempt_id=?", ("0" * 64, self.attempt))
        self.assert_refusal("quarantined_identity_mismatch")

    def test_running_worker_refuses(self):
        with self.lock.open("rb") as descriptor:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assert_refusal("production_instance_worker_owned")


class JilinTicketReview(JilinReviewFixture):
    def setUp(self):
        super().setUp()
        self.prepare_ledger()

    @property
    def log_path(self):
        return self.instance / "evidence/production_requests.jsonl"

    def incident(self, *, target=True, prior=False, target_outcome="finished", after_stop=False):
        dataset = self.spec.id
        target_path = self.spec.request["path"]

        def request(log, sequence, path, *, stage=None, outcome="finished", code="0"):
            context = {"navigation_stage": stage} if stage else {}
            self.time += 1
            log.append({"event": "business_request", "sequence": sequence, "method": "POST", "path": path, **context})
            self.time += 0.1
            if outcome == "stopped":
                log.append({"event": "observation_stopped", "reason": TICKET_FAILURE, "needs_review": False,
                            "source": "request_handler", **context})
            log.append({"event": "business_response", "sequence": sequence, "outcome": outcome,
                        "http_status": 200, "reason": TICKET_FAILURE if outcome == "stopped" else None,
                        "stage": "classify", "source": "request_handler", "business_status": code,
                        "finish_confirmed": True, "response_complete": outcome != "unknown", **context})

        with closing(Ledger(self.database, clock=lambda: self.time)) as ledger:
            if prior:
                previous = ledger.begin("collect", dataset, PERIOD, self.attempt_scope, identity=self.identity)
                old = ProductionLog(ledger, "older-run")
                old.attempt = previous
                request(old, 1, target_path, stage="leaf")
                ledger.not_sent(previous, "jilin_report_view_not_ready")
            self.attempt = ledger.begin("collect", dataset, PERIOD, self.attempt_scope, identity=self.identity)
            log = ProductionLog(ledger, "synthetic-ticket-run")
            log.attempt = self.attempt
            stage = None if target else "leaf"
            request(log, 1, PAGE_CLICK, stage=stage)
            if target and not after_stop:
                request(log, 2, target_path, outcome=target_outcome, code="200")
            request(log, 3, JILIN_OPTIONAL_TICKET_MENU, stage=stage, outcome="stopped", code="40301")
            if target and after_stop:
                request(log, 2, target_path, outcome=target_outcome, code="200")
            self.time += 0.1
            log.append({"event": "business_aborted", "sequence": 4, "method": "POST", "path": PAGE_CLICK,
                        "outcome": "not_sent", "reason": TICKET_FAILURE})
            if target:
                ledger.finish(self.attempt, "failed", http_status=200, reason=TICKET_FAILURE)
            else:
                ledger.not_sent(self.attempt, TICKET_FAILURE)
        self.holds = {dataset: ({"status": "quarantined", "reason": TICKET_FAILURE} if target else
                                {"status": "paused", "reason": "unsent:" + TICKET_FAILURE})}
        self.state.write("dataset_holds", self.holds)

    def business_facts(self):
        with closing(Ledger(self.database, read_only=True, immutable=True)) as ledger:
            return {table: [tuple(row) for row in ledger.db.execute("SELECT * FROM " + table)]
                    for table in ("attempts", "attempt_identities", "production_requests", "production_budget")}

    def assert_audit(self, decision):
        operations = [json.loads(line) for line in (self.instance / "operations.jsonl").read_text().splitlines()]
        self.assertEqual([(op["command"], op["arguments"], op["approval"]) for op in operations], [
            ("review-attempt", {"attempt": self.attempt, "decision": decision}, APPROVAL)])
        events = [json.loads(line) for line in (self.state.root / "events.jsonl").read_text().splitlines()]
        self.assertEqual([(row["decision"], row["approval"]) for row in events if row["phase"] == "attempt_reviewed"],
                         [(decision, APPROVAL)])

    def test_recollect_grants_one_release_preserves_history_and_other_state(self):
        self.incident()
        self.state.block("unrelated_block", category="local", dataset="other")
        cursor = self.state.write("page_cursor", {"dataset": "other", "period": PERIOD, "scope": "", "pages": [1]})
        before = self.business_facts()
        status, out, err = self.invoke(decision="recollect")
        self.assertEqual((status, err), (0, ""))
        result = json.loads(out)
        reviewed = result["reviewed"]
        self.assertEqual((reviewed["target_sequence"], reviewed["companion_sequence"]), (2, 3))
        self.assertEqual(result["task_status"], "pending")
        with closing(Ledger(self.database, read_only=True, immutable=True)) as ledger:
            self.assertEqual(ledger.task(self.spec.id, PERIOD, self.scope)["status"], "pending")
            self.assertFalse(ledger.consumed_identity(self.identity.key))
            self.assertEqual(ledger.db.execute("SELECT approval FROM released_attempts WHERE attempt_id=?",
                                               (self.attempt,)).fetchone()[0], APPROVAL)
        self.assertEqual(self.business_facts(), before)
        self.assertEqual(self.state.read("dataset_holds"), self.holds)
        self.assertEqual(self.state.blocked()["reason"], "unrelated_block")
        self.assertEqual(self.state.read("page_cursor"), cursor)
        self.assert_audit("recollect")
        self.assert_refusal("review_attempt_already_reviewed", decision="recollect")

    def test_isolated_settles_only_the_unsent_item_after_earlier_navigation(self):
        self.incident(target=False, prior=True)
        before = self.business_facts()
        status, out, err = self.invoke()
        self.assertEqual((status, err), (0, ""))
        self.assertTrue(json.loads(out)["reviewed"]["target_not_sent"])
        with closing(Ledger(self.database, read_only=True, immutable=True)) as ledger:
            item = ledger.task(self.spec.id, PERIOD, self.scope)
            self.assertEqual((item["status"], item["reason"], item["attempts"]),
                             ("failed", "isolated:" + TICKET_FAILURE, 1))
            self.assertIsNone(ledger.db.execute("SELECT 1 FROM released_attempts").fetchone())
        self.assertEqual(self.business_facts(), before)
        self.assertEqual(self.state.read("dataset_holds"), self.holds)
        self.assert_audit("isolated")

    def test_target_must_finish_before_companion(self):
        self.incident(after_stop=True)
        self.assert_refusal("review_request_evidence_mismatch", decision="recollect")

    def test_unknown_target_refuses(self):
        self.incident(target_outcome="unknown")
        self.assert_refusal("review_request_evidence_mismatch", decision="recollect")

    def test_incomplete_or_duplicate_log_evidence_refuses(self):
        self.incident()
        rows = [json.loads(line) for line in self.log_path.read_text().splitlines()]
        index = next(i for i, row in enumerate(rows) if row["event"] == "business_response" and row["sequence"] == 2)
        incomplete = rows.copy()
        incomplete[index] = {**rows[index], "response_complete": False}
        for evidence in (incomplete, rows + [rows[index]]):
            with self.subTest(lines=len(evidence)):
                self.log_path.write_text("".join(json.dumps(row) + "\n" for row in evidence))
                self.assert_refusal("review_request_evidence_mismatch", decision="recollect")

    def test_existing_spooled_response_refuses_even_if_database_uses_wal(self):
        self.incident()
        archive = Archive(self.instance / "quarantine", "jilin")
        archive.store(self.spec.id, PERIOD, b"{}", ".bin", scope=f"attempt_{self.attempt}", attempt_id=self.attempt)
        with closing(Ledger(self.database)) as ledger:
            ledger.seed(self.spec.id, ["2026-01-20"], scope=self.scope)
            self.assertGreater(self.database.with_name(self.database.name + "-wal").stat().st_size, 0)
            self.assert_refusal("review_attempt_has_original", decision="recollect")

    def test_orphan_original_refuses(self):
        self.incident()
        orphan = self.instance / "responses" / self.spec.id / PERIOD / "orphan.json"
        orphan.parent.mkdir(parents=True)
        orphan.write_bytes(b"{}")
        self.assert_refusal("review_attempt_has_original", decision="recollect")

    def test_prior_release_refuses(self):
        self.incident(prior=True)
        with closing(Ledger(self.database)) as ledger:
            ledger.db.execute("INSERT INTO released_attempts VALUES (?,?,?)", (self.attempt - 1, APPROVAL, self.time))
        self.assert_refusal("review_identity_already_released", decision="recollect")

    def test_running_province_owner_refuses(self):
        self.incident()
        with province_owner("jilin"):
            self.assert_refusal("province_browser_already_owned", decision="recollect")

    def test_event_failure_can_be_completed_from_durable_receipt(self):
        self.incident()
        with patch.object(StateStore, "event", side_effect=OSError("simulated event IO failure")):
            self.assertEqual(self.invoke(decision="recollect"), (2, "", "error: production_local_io_failed\n"))
        with closing(Ledger(self.database, read_only=True, immutable=True)) as ledger:
            self.assertFalse(ledger.consumed_identity(self.identity.key))
        self.assert_refusal("review_attempt_receipt_mismatch", decision="recollect", approval=APPROVAL.strip())
        status, _, err = self.invoke(decision="recollect")
        self.assertEqual((status, err), (0, ""))
        self.assert_audit("recollect")


class JilinAuthRetry(JilinReviewFixture):
    def setUp(self):
        super().setUp()
        self.time = datetime.now(CHINA).timestamp() - 2
        self.prepare_ledger()

    def incident(self, *, consumed_block=True, entry_not_sent=False, **response_fields):
        with closing(Ledger(self.database, clock=lambda: self.time)) as ledger:
            dataset = self.spec.id
            self.attempt = ledger.begin("collect", dataset, PERIOD, self.attempt_scope, identity=self.identity)
            log = ProductionLog(ledger, f"auth-fixture-{self.attempt}")
            log.attempt = self.attempt

            def append(event, **fields):
                log.append({"event": event, "at": datetime.fromtimestamp(self.time, timezone.utc).isoformat(), **fields})

            append("business_request", sequence=1,
                   method="POST",
                   path=PAGE_CLICK if entry_not_sent else self.spec.request["path"],
                   navigation_stage="leaf" if entry_not_sent else None)
            self.time += 0.1
            append("observation_stopped", reason=AUTH_REQUEST, source="request_handler", needs_review=True,
                   navigation_stage="leaf" if entry_not_sent else None)
            block = {"reason": AUTH_REQUEST, "category": "auth", "keepalive_allowed": False,
                     "at": datetime.fromtimestamp(self.time, CHINA).isoformat()}
            self.time += 0.01
            fields = {"outcome": "stopped", "http_status": 200, "business_status": "401", "stage": "classify",
                      "source": "request_handler", "headers_received": True, "finish_confirmed": True,
                      "response_complete": True, "response_ended": self.time, "reason": AUTH_REQUEST,
                      "data_shape": {"type": "null"},
                      "navigation_stage": "leaf" if entry_not_sent else None}
            append("business_response", sequence=1, **(fields | response_fields))
            if entry_not_sent:
                append("business_aborted", sequence=2, method=self.spec.request["method"],
                       path=self.spec.request["path"], outcome="not_sent", reason=DEFAULT_NOT_SENT)
                ledger.not_sent(self.attempt, AUTH_REQUEST)
            else:
                ledger.finish(self.attempt, "failed", reason=AUTH_REQUEST)
        if consumed_block:
            self.state.write("block_history_last", block)
            self.state.block(CONSUMED_QUERY, category="unknown", dataset=dataset, keepalive_allowed=False)
        else:
            self.state.write("block", block)

    def test_review_preserves_history_and_grants_one_retry_per_identity_per_day(self):
        self.incident()
        original = self.attempt
        block = self.state.blocked()
        result, output, error = self.invoke(decision=RECOLLECT_AFTER_RELOGIN)
        self.assertEqual((result, error), (0, ""))
        entry = json.loads(output)["reviewed"]
        self.assertEqual((entry["attempt"], entry["page"], entry["target"]["business_status"], entry["no_original"]),
                         (original, 1, "401", True))
        self.assertEqual(self.state.blocked(), block)
        with closing(Ledger(self.database)) as ledger:
            self.assertFalse(ledger.consumed_identity(self.identity.key))
            request = ledger.db.execute("SELECT outcome,http_status,charged FROM production_requests").fetchone()
            self.assertEqual(tuple(request), ("stopped", 200, 1))
            self.assertEqual(ledger.db.execute("SELECT approval FROM released_attempts").fetchone()[0], APPROVAL)
        self.assert_refusal("review_attempt_already_reviewed", decision=RECOLLECT_AFTER_RELOGIN)
        self.time = datetime.now(CHINA).timestamp() + 0.25
        self.incident(consumed_block=False)
        self.assert_refusal("review_auth_identity_already_retried_today", decision=RECOLLECT_AFTER_RELOGIN)
        with closing(Ledger(self.database)) as ledger:
            self.assertTrue(ledger.consumed_identity(self.identity.key))

    def test_review_refuses_wrong_or_incomplete_auth_response(self):
        self.incident(business_status="40302", response_complete=False)
        self.assert_refusal("review_request_evidence_mismatch", decision=RECOLLECT_AFTER_RELOGIN)

    def test_entry_auth_requires_a_previously_reviewed_attempt(self):
        self.incident(entry_not_sent=True)
        self.assert_refusal("review_auth_previous_attempt_required", decision=RECOLLECT_AFTER_RELOGIN)

    def test_review_refuses_if_original_exists(self):
        self.incident(consumed_block=False)
        Archive(self.instance / "responses", "jilin").store(
            self.spec.id, PERIOD, b"synthetic original", ".bin", scope=f"attempt_{self.attempt}")
        self.assert_refusal("review_attempt_has_original", decision=RECOLLECT_AFTER_RELOGIN)

    def test_review_releases_entry_auth_block_after_rate_limit_followup(self):
        self.incident()
        with closing(Ledger(self.database)) as ledger:
            old = self.attempt
            ledger.db.execute("UPDATE attempts SET reason=? WHERE id=?", (RATE_LIMIT_REQUEST, old))
            ledger.db.execute("INSERT INTO released_attempts VALUES (?,?,?)", (old, APPROVAL, self.time))
            entry = {"decision": RECOLLECT_AFTER_RELOGIN, "attempt": old,
                     "identity_key": self.identity.key}
            ledger.db.execute("CREATE TABLE jilin_attempt_reviews(attempt_id INTEGER PRIMARY KEY, entry_json TEXT NOT NULL, approval TEXT NOT NULL)")
            ledger.db.execute("INSERT INTO jilin_attempt_reviews VALUES (?,?,?)", (old, json.dumps(entry), APPROVAL))
            self.attempt = ledger.begin("collect", self.spec.id, PERIOD, self.attempt_scope, identity=self.identity)
            log = ProductionLog(ledger, f"auth-entry-fixture-{self.attempt}")
            log.attempt = self.attempt
            log.append({"event": "business_request", "sequence": 1, "method": "POST", "path": PAGE_CLICK,
                        "navigation_stage": "leaf"})
            self.time += 0.1
            log.append({"event": "observation_stopped", "sequence": 1, "reason": AUTH_REQUEST,
                        "source": "request_handler", "needs_review": True, "navigation_stage": "leaf"})
            self.time += 0.01
            log.append({"event": "business_response", "sequence": 1, "outcome": "stopped", "http_status": 200,
                        "business_status": "401", "stage": "classify", "source": "request_handler",
                        "headers_received": True, "finish_confirmed": True, "response_complete": True,
                        "response_ended": self.time, "reason": AUTH_REQUEST, "data_shape": {"type": "null"},
                        "navigation_stage": "leaf"})
            ledger.not_sent(self.attempt, AUTH_REQUEST)
        self.state.write("block", {"reason": AUTH_REQUEST, "category": "auth", "keepalive_allowed": False,
                                    "http_status": None, "at": datetime.fromtimestamp(self.time, CHINA).isoformat()})
        status, output, error = self.invoke(decision=RECOLLECT_AFTER_RELOGIN)
        self.assertEqual((status, error), (0, ""))
        entry = json.loads(output)["reviewed"]
        self.assertEqual((entry["attempt"], entry["target"]["path"], entry["target"]["business_status"]),
                         (self.attempt, PAGE_CLICK, "401"))


class JilinUnsentMemberReview(JilinReviewFixture):
    def setUp(self):
        super().setUp()
        self.spec = replace(self.spec, id="JL596", scopes=[], request={**self.spec.request, "path": JILIN_MEMBER_LIST_PATH})
        self.spec_path.unlink()
        self.spec.save(self.spec_path.with_name("JL596.json"))
        self.scope = ""
        self.attempt_scope = collection_page_scope(self.scope, 1)
        self.identity = task_identity("jilin", ACCOUNT, self.spec, PERIOD, self.scope, page=1)
        self.prepare_ledger()

    def incident(self, *, sent_target=False, complete=True, prior=False):
        dataset = self.spec.id
        with closing(Ledger(self.database, clock=lambda: self.time)) as ledger:
            if prior:
                previous = ledger.begin("collect", dataset, PERIOD, self.attempt_scope, identity=self.identity)
                previous_log = ProductionLog(ledger, "synthetic-prior-member-run")
                previous_log.attempt = previous
                previous_log.append({"event": "business_aborted", "sequence": 1, "method": "POST",
                                     "path": JILIN_MEMBER_LIST_PATH, "reason": DEFAULT_NOT_SENT, "outcome": "not_sent"})
                ledger.not_sent(previous, DEFAULT_NOT_SENT)
            self.time += 1
            self.attempt = ledger.begin("collect", dataset, PERIOD, self.attempt_scope, identity=self.identity)
            log = ProductionLog(ledger, "synthetic-member-run")
            log.attempt = self.attempt
            log.append({"event": "business_request", "sequence": 1, "method": "POST", "navigation_stage": "leaf",
                        "path": JILIN_MEMBER_LIST_PATH if sent_target else PAGE_CLICK})
            self.time += 1
            log.append({"event": "business_response", "sequence": 1, "outcome": "finished", "http_status": 200,
                        "business_status": "0", "source": "request_handler", "response_complete": complete,
                        "finish_confirmed": complete, "navigation_stage": "leaf"})
            self.time += 1
            ledger.finish(self.attempt, "failed", reason=JILIN_MEMBER_SCOPE_MISSING)
        self.state.write("dataset_holds", {dataset: {"status": "paused", "reason": "operator:" + CONSUMED_QUERY}})

    def test_review_releases_only_the_proven_unsent_identity(self):
        self.incident(prior=True)
        hold = self.state.read("dataset_holds")
        status, output, error = self.invoke(decision=RELEASE_UNSENT_MEMBER)
        self.assertEqual((status, error), (0, ""))
        receipt = json.loads(output)
        entry = receipt["reviewed"]
        self.assertEqual((entry["identity_key"], entry["page"], entry["navigation_requests"],
                          entry["target_not_sent"], entry["no_original"], receipt["task_status"]),
                         (self.identity.key, 1, 1, True, True, "pending"))
        self.assertEqual(self.state.read("dataset_holds"), hold)
        with closing(Ledger(self.database, read_only=True)) as ledger:
            self.assertFalse(ledger.consumed_identity(self.identity.key))
            self.assertEqual(ledger.last_attempt("collect")["outcome"], "failed")
            self.assertEqual(ledger.db.execute("SELECT COUNT(*) FROM production_requests").fetchone()[0], 2)
        self.assert_refusal("review_attempt_already_reviewed", decision=RELEASE_UNSENT_MEMBER)

    def test_review_refuses_a_sent_target_even_in_navigation(self):
        self.incident(sent_target=True)
        self.assert_refusal("review_request_evidence_mismatch", decision=RELEASE_UNSENT_MEMBER)

    def test_review_requires_complete_navigation(self):
        self.incident(complete=False)
        self.assert_refusal("review_request_evidence_mismatch", decision=RELEASE_UNSENT_MEMBER)

    def test_review_refuses_if_original_exists(self):
        self.incident()
        Archive(self.instance / "responses", "jilin").store(
            self.spec.id, PERIOD, b"synthetic original", ".bin", scope=f"attempt_{self.attempt}")
        self.assert_refusal("review_attempt_has_original", decision=RELEASE_UNSENT_MEMBER)


class JilinPagePeriodReview(JilinReviewFixture):
    def page_identity(self, page):
        return task_identity("jilin", ACCOUNT, self.spec, PERIOD, self.scope, page=page)

    def incident(self, *, formal_sent=False, sampled=False, reason=PAGE_PERIOD_REASON, prefix_pages=1,
                 incomplete=False, unavailable_prior=False, incomplete_http=200, zero_total=False):
        dataset = self.spec.id
        missing = prefix_pages + 1
        legacy = [queue_compat.LegacyTask(f"sample-attempt:{9 + page}", dataset, "success", "saved", True,
                                         self.page_identity(page), facts_sha256="b" * 64)
                  for page in range(1, missing)] if sampled else []
        self.prepare_ledger(legacy)
        self.saved_pages = []
        with closing(Ledger(self.database, clock=lambda: self.time)) as ledger:
            for page in range(1, missing):
                source_page = collection_page_scope(self.scope, page)
                identity = self.page_identity(page)
                raw = canonical({"status": 200, "data": {"total": missing + 1, "current": page, "size": 1,
                                                         "records": [{"value": page}]}})
                if sampled:
                    sample = Archive(self.instance / "samples", "jilin").store(
                        dataset, PERIOD, raw, ".json", scope=f"{self.scope + '.' if self.scope else ''}p{page}",
                        acquisition="sampling_handoff",
                        identity_key=identity.key, source_attempt_id=9 + page)
                    ledger.db.execute("INSERT INTO production_sample_pages VALUES(?,?,?,?)",
                                      (identity.key, sample["path"], sample["sha256"], "saved"))
                else:
                    source = ledger.begin("collect", dataset, PERIOD, source_page, identity=identity)
                    Archive(self.instance / "responses", "jilin").store(
                        dataset, PERIOD, raw, ".json", scope=f"attempt_{source}", outcome="saved")
                    ledger.finish(source, "success", http_status=200)
                original = Archive(self.instance / "original", "jilin").store(
                    dataset, PERIOD, raw, ".json", scope=source_page, page=page, records=1)
                if page == 1:
                    self.original = self.instance / "original" / original["path"]
                self.saved_pages.append({"page": page, "sha256": original["sha256"], "records": 1})
            if unavailable_prior:
                prior = ledger.begin("collect", dataset, PERIOD, collection_page_scope(self.scope, missing),
                                     identity=self.page_identity(missing))
                prior_log = ProductionLog(ledger, "synthetic-unavailable-run")
                prior_log.attempt = prior
                self.time += 1
                prior_log.append({"event": "business_request", "sequence": 10, "method": "POST",
                                  "path": self.spec.request["path"]})
                self.time += 0.1
                prior_log.append({"event": "business_response", "sequence": 10, "outcome": "unavailable",
                                  "http_status": None, "reason": unavailable_prior, "source": "request_handler",
                                  "headers_received": False, "response_complete": False,
                                  "finish_confirmed": False, "response_ended": None})
                ledger.finish(prior, "not_sent", reason="production_site_unavailable")
            self.attempt = ledger.begin("collect", dataset, PERIOD, collection_page_scope(self.scope, missing),
                                        identity=self.page_identity(missing))
            log = ProductionLog(ledger, "synthetic-period-run")
            log.attempt = self.attempt
            if zero_total:
                path = self.spec.request["path"]
                log.append({"event": "business_request", "sequence": 1, "method": "POST", "path": path})
                self.time += 0.1
                log.append({"event": "business_aborted", "sequence": 2, "method": "POST", "path": path,
                            "reason": "sampling_request_outside_scope", "outcome": "not_sent"})
                log.append({"event": "business_response", "sequence": 1, "outcome": "finished", "http_status": 200,
                            "business_status": "200", "source": "request_handler", "headers_received": True,
                            "response_complete": True, "finish_confirmed": True})
                raw = canonical({"status": 200, "data": {"total": 0, "current": missing, "size": 1,
                                                         "pages": 0, "records": []}})
                Archive(self.instance / "quarantine", "jilin").store(dataset, PERIOD, raw, ".bin",
                            scope=f"attempt_{self.attempt}", reason=ZERO_TOTAL_FAILURE)
                ledger.finish(self.attempt, "failed", http_status=200, reason=ZERO_TOTAL_FAILURE)
                ledger.seed(self.spec.id, ["2026-01-18"], scope=self.scope)
                self.state.write("dataset_holds", {dataset: {"status": "quarantined", "reason": ZERO_TOTAL_FAILURE}})
                return
            if incomplete:
                self.incomplete_wire(log, incomplete_http)
                ledger.seed(self.spec.id, ["2026-01-18"], scope=self.scope)
                self.state.write("page_cursor", {"dataset": dataset, "period": PERIOD, "scope": self.scope, "page": missing,
                                 "page_size": 1, "pages": self.saved_pages, "records": prefix_pages,
                                 "new_items": 0, "reported_total": missing + 1})
                return
            for sequence, route, stage in ((1, PAGE_CLICK, "leaf"),
                                            (2, self.spec.request["path"], None if formal_sent else "leaf")):
                self.time += 1
                log.append({"event": "business_request", "sequence": sequence, "method": "POST", "path": route,
                            "navigation_stage": stage})
                self.time += 0.1
                log.append({"event": "business_response", "sequence": sequence, "outcome": "finished", "http_status": 200,
                            "business_status": "200", "source": "request_handler", "response_complete": True,
                            "finish_confirmed": True, "navigation_stage": stage})
            log.append({"event": "business_aborted", "sequence": 3, "method": "POST", "path": self.spec.request["path"],
                        "navigation_stage": "controls", "reason": DEFAULT_NOT_SENT, "outcome": "not_sent"})
            self.time += 0.1
            ledger.not_sent(self.attempt, reason)
            ledger.seed(self.spec.id, ["2026-01-18"], scope=self.scope)
        self.state.write("dataset_holds", {dataset: {"status": "paused", "reason": "unsent:" + reason}})

    def incomplete_wire(self, log, http_status):
        def append(event, **fields):
            log.append({"event": event, "at": datetime.fromtimestamp(self.time, timezone.utc).isoformat(), **fields})

        self.time += 0.1
        append("business_request", sequence=4, method="POST", path=self.spec.request["path"])
        self.time += 45
        self.state.write("block", {"reason": UNKNOWN_REQUEST, "category": "unknown", "keepalive_allowed": False,
                                   "http_status": None, "at": datetime.fromtimestamp(self.time, CHINA).isoformat()})
        append("observation_stopped", reason=UNKNOWN_REQUEST, source="request_handler", needs_review=True)
        self.time += 0.001
        append("business_response", sequence=4, outcome="unknown", http_status=http_status, business_status=None,
               headers_received=http_status is not None, source="request_handler",
               stage="response" if http_status is None else "finish", response_complete=False,
               finish_confirmed=False, response_ended=None, reason=UNKNOWN_REQUEST, failure="deadline")
        self.time += 0.05
        log.ledger.finish(log.attempt, "unknown", reason=UNKNOWN_REQUEST)

    def task(self, period=PERIOD):
        with closing(Ledger(self.database, read_only=True, immutable=True)) as ledger:
            return dict(ledger.task(self.spec.id, period, self.scope))

    def test_isolate_then_resume_preserves_originals_and_other_period_cursor(self):
        self.incident()
        streaks = self.state.write("unsent_streaks", {self.spec.id: 4, "outside": 2})
        other = self.state.write("page_cursor", {"dataset": self.spec.id, "period": "2026-01-18", "scope": self.scope})
        archives = {name: tree_sha(self.instance / name) for name in ("original", "responses")}
        status, stdout, stderr = self.invoke()
        self.assertEqual((status, stderr), (0, ""))
        review = json.loads(stdout)["reviewed"]
        self.assertEqual((review["next_page"], review["saved_pages"], review["navigation_requests"], review["aborted_requests"]),
                         (2, self.saved_pages, 2, 1))
        self.assertEqual((self.task()["status"], self.task()["reason"]), ("failed", PAGE_PERIOD_ISOLATION))
        self.assertEqual(self.task("2026-01-18")["status"], "pending")
        self.assertEqual(self.state.read("page_cursor"), other)
        self.assertEqual(self.state.read("unsent_streaks"), streaks)
        self.assertIsNotNone(self.state.read("dataset_holds"))
        self.state.remove("dataset_holds")

        status, stdout, stderr = self.invoke(decision="resume-period")
        self.assertEqual((status, stderr), (0, ""))
        self.assertEqual(json.loads(stdout)["reviewed"]["saved_pages"], self.saved_pages)
        self.assertEqual((self.task()["status"], self.task()["reason"], self.task()["attempts"]), ("pending", None, 1))
        self.assertEqual(self.state.read("page_cursor"), other)
        self.assertEqual(self.state.read("unsent_streaks"), {"outside": 2})
        for name, archive in archives.items():
            self.assertEqual(tree_sha(self.instance / name), archive)
        with closing(Ledger(self.database, read_only=True, immutable=True)) as ledger:
            self.assertTrue(ledger.consumed_identity(self.page_identity(1).key))
            self.assertFalse(ledger.consumed_identity(self.page_identity(2).key))
            self.assertFalse(ledger.db.execute("SELECT 1 FROM released_attempts").fetchone())
        events = [json.loads(line) for line in (self.state.root / "events.jsonl").read_text().splitlines()]
        self.assertEqual([(row["phase"], row["approval"]) for row in events],
                         [("attempt_reviewed", APPROVAL), ("period_review_resumed", APPROVAL)])
        self.assert_refusal("review_attempt_already_reviewed", decision="resume-period")

    def test_release_hold_resets_only_the_released_dataset(self):
        self.incident(reason=TARGET_NOT_SENT)
        holds = self.state.read("dataset_holds")
        holds["outside"] = {"status": "paused", "reason": "unsent:" + TARGET_NOT_SENT}
        self.state.write("dataset_holds", holds)
        self.state.write("unsent_streaks", {self.spec.id: 4, "outside": 2})
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            status = cli.main(["jilin", "release-hold", self.spec.id, "--reason", "unsent:" + TARGET_NOT_SENT,
                               "--approval", APPROVAL])
        self.assertEqual((status, err.getvalue()), (0, ""))
        self.assertEqual(json.loads(out.getvalue())["released"], [self.spec.id])
        self.assertEqual(self.state.read("unsent_streaks"), {"outside": 2})
        self.assertEqual(self.state.read("dataset_holds"), {"outside": holds["outside"]})

    def test_sampled_prefix_and_matching_cursor_can_be_isolated(self):
        self.incident(sampled=True)
        self.state.write("page_cursor", {"dataset": self.spec.id, "period": PERIOD, "scope": self.scope,
                                        "page": 2, "pages": self.saved_pages})
        status, stdout, stderr = self.invoke()
        self.assertEqual((status, stderr), (0, ""))
        self.assertEqual(json.loads(stdout)["reviewed"]["saved_pages"], self.saved_pages)
        self.assertIsNone(self.state.read("page_cursor"))

    def test_target_not_sent_isolates_one_period_and_keeps_attempt_reason(self):
        self.incident(reason=TARGET_NOT_SENT)
        original = tree_sha(self.instance / "original")
        status, stdout, stderr = self.invoke()
        self.assertEqual((status, stderr), (0, ""))
        review = json.loads(stdout)["reviewed"]
        self.assertEqual((review["attempt_reason"], review["reason"], review["saved_pages"]),
                         (TARGET_NOT_SENT, "isolated:" + TARGET_NOT_SENT, self.saved_pages))
        self.assertEqual((self.task()["status"], self.task()["reason"]), ("failed", review["reason"]))
        self.assertEqual(self.task("2026-01-18")["status"], "pending")
        self.assertEqual(tree_sha(self.instance / "original"), original)
        self.assertEqual(self.invoke(decision="resume-period")[0], 0)
        self.assertEqual(self.task()["status"], "pending")

    def test_target_not_sent_requires_matching_hold(self):
        self.incident(reason=TARGET_NOT_SENT)
        self.state.write("dataset_holds", {self.spec.id: {"status": "paused", "reason": "unsent:" + PAGE_PERIOD_REASON}})
        self.assert_refusal("review_period_hold_mismatch")

    def test_target_not_sent_first_page_refuses(self):
        self.prepare_ledger()
        with closing(Ledger(self.database, clock=lambda: self.time)) as ledger:
            self.attempt = ledger.begin("collect", self.spec.id, PERIOD, self.attempt_scope, identity=self.identity)
            ledger.not_sent(self.attempt, TARGET_NOT_SENT)
        self.state.write("dataset_holds", {self.spec.id: {"status": "paused", "reason": "unsent:" + TARGET_NOT_SENT}})
        self.assert_refusal("review_period_attempt_not_eligible")

    def test_formal_send_evidence_refuses_isolation(self):
        self.incident(formal_sent=True, reason=TARGET_NOT_SENT)
        self.assert_refusal("review_request_evidence_mismatch")

    def test_bad_hash_refuses_isolation(self):
        self.incident()
        self.original.write_bytes(self.original.read_bytes().replace(b'"value":1', b'"value":2'))
        self.assert_refusal("jilin_retained_original_hash_mismatch")

    def test_later_attempt_of_same_page_refuses(self):
        self.incident()
        with closing(Ledger(self.database)) as ledger:
            newer = ledger.begin("collect", self.spec.id, PERIOD, collection_page_scope(self.scope, 2),
                                 identity=self.page_identity(2))
            ledger.not_sent(newer, PAGE_PERIOD_REASON)
        self.assert_refusal("review_period_attempt_not_latest")

    def test_open_attempt_refuses(self):
        self.incident()
        with closing(Ledger(self.database)) as ledger:
            ledger.begin("collect", self.spec.id, PERIOD, collection_page_scope(self.scope, 2), identity=self.page_identity(2))
        self.assert_refusal("production_unsettled_requires_review")

    def test_resume_requires_isolated_task(self):
        self.incident()
        self.assert_refusal("review_period_task_status_mismatch", decision="resume-period")

    def day_incident(self, *, matcher=True, scoped=False, formal_sent=False, **options):
        if not scoped:
            self.spec.scopes = []
            self.scope = ""
        if matcher:
            self.spec.request["match_request_body"] = {"date": "{date}"}
        self.spec.save(self.spec_path)
        self.incident(formal_sent=formal_sent, **options)
        if formal_sent:
            # A settled task alone must never stand in for proof that the target did not send.
            with closing(Ledger(self.database)) as ledger:
                ledger.settle_task(self.spec.id, PERIOD, "failed", scope=self.scope, reason=PAGE_PERIOD_ISOLATION)
        else:
            self.assertEqual(self.invoke()[0], 0)

    def test_zero_total_requires_untampered_prefix_and_a_closed_day_for_recollection(self):
        self.spec.scopes = []
        self.scope = ""
        self.spec.request["match_request_body"] = {"date": "{date}"}
        self.spec.source["decoder_contract"] = {"shape": "mybatis_page", "kind": "json", "success_statuses": [200]}
        self.spec.save(self.spec_path)
        self.incident(zero_total=True)
        first_page = self.original.read_bytes()
        self.original.write_bytes(first_page.replace(b'"value":1', b'"value":2'))
        self.assert_refusal("jilin_retained_original_hash_mismatch", decision=ISOLATE_INCOMPLETE)
        self.original.write_bytes(first_page)
        status, output, error = self.invoke(decision=ISOLATE_INCOMPLETE)
        self.assertEqual((status, error), (0, ""))
        receipt = json.loads(output)["reviewed"]
        self.assertEqual(receipt["saved_pages"], [{**self.saved_pages[0], "identity_key": self.page_identity(1).key}])
        self.assertEqual(receipt["reason"], ZERO_TOTAL_ISOLATED)
        with patch("pmos.production_jilin_review.today", return_value=datetime.fromisoformat(PERIOD).date()):
            self.assert_refusal("review_zero_total_isolation_or_closed_day_required", decision=DAY_RECOLLECT)
        self.assert_day_authorization()

    def assert_day_authorization(self):
        # A stale cursor for another date must survive this one-day review.
        cursor = self.state.write("page_cursor", {"dataset": self.spec.id, "period": "2026-01-18", "scope": self.scope})
        archives = {name: tree_sha(self.instance / name) for name in ("original", "responses", "samples")}
        tables = ("attempts", "attempt_identities", "released_attempts", "legacy_records", "production_requests",
                  "production_budget", "jilin_attempt_reviews")

        def history(ledger):
            return {name: [tuple(row) for row in ledger.db.execute("SELECT * FROM " + name)] for name in tables}

        with closing(Ledger(self.database, read_only=True, immutable=True)) as ledger:
            before = history(ledger)
        status, stdout, stderr = self.invoke(decision=DAY_RECOLLECT)
        self.assertEqual((status, stderr), (0, ""))
        result = json.loads(stdout)
        entry = result["reviewed"]
        self.assertEqual((result["task_status"], entry["decision"], entry["attempt"], entry["period"], entry["scope"]),
                         ("pending", DAY_RECOLLECT, self.attempt, PERIOD, self.scope))
        self.assertEqual(entry["saved_pages"], [
            {**record, "identity_key": self.page_identity(record["page"]).key} for record in self.saved_pages])
        self.assertRegex(entry["request_fingerprint"], r"^[a-f0-9]{64}$")
        self.assertEqual(entry["next_page"], len(self.saved_pages) + 1)
        self.assertEqual((self.task()["status"], self.task()["reason"]), ("pending", "jilin_day_recollect"))
        with closing(Ledger(self.database, read_only=True, immutable=True)) as ledger:
            self.assertEqual(history(ledger), before)
            receipt = ledger.db.execute("SELECT entry_json,approval FROM jilin_day_recollections WHERE source_attempt_id=?",
                                        (self.attempt,)).fetchone()
            self.assertEqual((json.loads(receipt["entry_json"]), receipt["approval"]), (entry, APPROVAL))
        for name, archive in archives.items():
            self.assertEqual(tree_sha(self.instance / name), archive)
        self.assertEqual(self.state.read("page_cursor"), cursor)
        self.assertEqual(self.task("2026-01-18")["status"], "pending")
        operations = [json.loads(line) for line in (self.instance / "operations.jsonl").read_text().splitlines()]
        self.assertEqual([(op["command"], op["arguments"], op["approval"]) for op in operations[-1:]],
                         [("review-attempt", {"attempt": self.attempt, "decision": DAY_RECOLLECT}, APPROVAL)])
        events = [json.loads(line) for line in (self.state.root / "events.jsonl").read_text().splitlines()]
        self.assertEqual(events[-1], {"phase": "period_recollect_authorized", "approval": APPROVAL, **entry})
        self.assert_refusal("review_attempt_already_reviewed", decision=DAY_RECOLLECT)

    def test_recollect_day_authorizes_five_formal_pages_without_releasing_old_attempts(self):
        self.day_incident(reason=TARGET_NOT_SENT, prefix_pages=5)
        self.assert_day_authorization()

    def test_recollect_day_accepts_refunded_empty_response_as_unsent_prior(self):
        self.day_incident(unavailable_prior="empty_response")
        self.assert_day_authorization()

    def test_recollect_day_accepts_a_refunded_closed_connection_as_unsent_prior(self):
        self.day_incident(unavailable_prior="connection_closed")
        self.assert_day_authorization()

    def test_recollect_day_authorizes_a_sampled_prefix(self):
        self.day_incident(sampled=True)
        self.assert_day_authorization()

    def test_recollect_day_rejects_duplicate_formal_response_manifest_scope(self):
        self.day_incident(prefix_pages=5)
        manifest = self.instance / "responses" / "manifest.jsonl"
        duplicate = manifest.read_bytes().splitlines(keepends=True)[0]
        with manifest.open("ab") as stream:
            stream.write(duplicate)
        self.assert_refusal("jilin_retained_manifest_entry_not_unique", decision=DAY_RECOLLECT)

    def test_recollect_day_requires_a_period_matcher_and_no_matching_cursor(self):
        self.day_incident(matcher=False)
        self.assert_refusal("review_period_recollect_matcher_required", decision=DAY_RECOLLECT)
        self.spec.request["match_request_body"] = {"date": "{date}"}
        self.spec.save(self.spec_path)
        self.state.write("page_cursor", {"dataset": self.spec.id, "period": PERIOD, "scope": self.scope})
        self.assert_refusal("review_period_recollect_cursor_active", decision=DAY_RECOLLECT)

    def test_recollect_day_does_not_open_another_report_option(self):
        self.day_incident(scoped=True)
        self.assert_refusal("review_period_recollect_day_not_supported", decision=DAY_RECOLLECT)

    def test_recollect_day_requires_failed_isolation_and_a_proven_unsent_continuation(self):
        self.day_incident(formal_sent=True)
        self.assert_refusal("review_request_evidence_mismatch", decision=DAY_RECOLLECT)
        with closing(Ledger(self.database)) as ledger:
            ledger.db.execute("UPDATE tasks SET status='pending',reason=NULL WHERE dataset=? AND period=?",
                              (self.spec.id, PERIOD))
        self.assert_refusal("review_period_task_status_mismatch", decision=DAY_RECOLLECT)

    def test_recollect_day_rechecks_the_saved_hashes(self):
        self.day_incident()
        self.original.write_bytes(self.original.read_bytes().replace(b'"value":1', b'"value":2'))
        self.assert_refusal("jilin_retained_original_hash_mismatch", decision=DAY_RECOLLECT)

    def test_recollect_day_recovers_event_after_committed_receipt(self):
        self.day_incident()
        with patch.object(StateStore, "event", side_effect=OSError("simulated event IO failure")):
            self.assertEqual(self.invoke(decision=DAY_RECOLLECT), (2, "", "error: production_local_io_failed\n"))
        self.assertEqual(self.task()["status"], "pending")
        operations = (self.instance / "operations.jsonl").read_bytes()
        self.assert_refusal("review_attempt_receipt_mismatch", decision=DAY_RECOLLECT, approval=APPROVAL.strip())
        status, stdout, stderr = self.invoke(decision=DAY_RECOLLECT)
        self.assertEqual((status, stderr), (0, ""))
        self.assertEqual(json.loads(stdout)["task_status"], "pending")
        self.assertEqual((self.instance / "operations.jsonl").read_bytes(), operations)
        self.assert_refusal("review_attempt_already_reviewed", decision=DAY_RECOLLECT)

    def prepare_incomplete(self, *, matcher=True, prefix_pages=3, http_status=200):
        self.spec.scopes = []
        self.scope = ""
        if matcher:
            self.spec.request["match_request_body"] = {"date": "{date}"}
        self.spec.save(self.spec_path)
        self.incident(incomplete=True, prefix_pages=prefix_pages, incomplete_http=http_status)

    def prepare_guard_failure(self, *, status=200, stage="finish", recent=(), later=None):
        self.spec.request["path"] = LIST_QUERY

        def guard_wire(log, http_status):
            def append(event, **fields):
                log.append({"event": event, "at": datetime.fromtimestamp(self.time, timezone.utc).isoformat(), **fields})

            self.time += 0.1
            append("business_request", sequence=4, method="POST", path=LIST_QUERY)
            self.time += 45
            self.state.write("block", {"reason": GUARD_UNKNOWN, "category": "unknown", "keepalive_allowed": False,
                                       "http_status": None, "at": datetime.fromtimestamp(self.time, CHINA).isoformat()})
            append("observation_stopped", reason=GUARD_UNKNOWN, source="page_guard", needs_review=True)
            append("jilin_browser_guard_failure", guard_phase="response", cdp_method="Fetch.continueRequest",
                   resource_type="XHR", error_type="Error", recent_events=list(recent))
            self.time += 5
            if later:
                append("jilin_browser_guard_lifecycle", kind=later)
            self.time += 15
            append("business_response", sequence=4, outcome="unknown", http_status=http_status,
                   headers_received=http_status is not None, source="page_guard", stage=stage,
                   response_complete=False, finish_confirmed=stage == "body", failure="deadline",
                   response_ended=self.time - 1 if stage == "body" else None, reason=GUARD_UNKNOWN)
            self.time += 0.05
            log.ledger.finish(log.attempt, "unknown", reason=GUARD_UNKNOWN)

        with patch.object(self, "incomplete_wire", side_effect=guard_wire):
            self.prepare_incomplete(http_status=status)

    def check_guard_failure_isolated(self, decision, stage):
        self.prepare_guard_failure(stage=stage)
        history, block = self.offline_history(), self.state.blocked()
        status, stdout, stderr = self.invoke(decision=decision, approval=PAGE_VIEW_APPROVAL)
        self.assertEqual((status, stderr), (0, ""))
        entry = json.loads(stdout)["reviewed"]
        self.assertEqual(entry["block_reason"], GUARD_UNKNOWN)
        self.assertEqual(entry["timeout_counts"], {"guard_last_hour": 1, "last_hour": 1, "today": 1,
                                                   "failed_today": 0, "rescued_today": 0})
        self.assertEqual([page["page"] for page in entry["saved_pages"]], [1, 2, 3])
        self.assertEqual((self.task()["status"], self.task()["reason"]), ("failed", INCOMPLETE_ISOLATION))
        self.assertIsNone(self.state.read("page_cursor"))
        self.assertEqual(self.state.blocked(), block)
        self.assertEqual(self.offline_history(), history)
        with closing(sqlite3.connect(self.database)) as db:
            self.assertEqual(reviewed_unknown(db, self.attempt)[1:4],
                             (True, (entry["incomplete_target"]["run"], 4, self.attempt), entry))

    def test_review_list_timeout_isolates_guard_finish_deadline_without_dispatch(self):
        self.check_guard_failure_isolated(LIST_TIMEOUT_DECISION, "finish")

    def test_isolate_incomplete_day_accepts_guard_body_deadline(self):
        self.check_guard_failure_isolated(ISOLATE_INCOMPLETE, "body")

    def prepare_interrupted_retry(self, *, delay=5, code="net::ERR_ABORTED", internal_error=True):
        self.spec.request["path"] = LIST_QUERY

        def interrupted_wire(log, _http_status):
            def append(event, **fields):
                log.append({"event": event, "at": datetime.fromtimestamp(self.time, timezone.utc).isoformat(), **fields})

            append("business_request", sequence=4, method="POST", path=LIST_QUERY)
            self.time += 60
            append("business_response", sequence=4, outcome="unknown", http_status=None, reason=UNKNOWN_REQUEST,
                   source="request_handler", stage="response", headers_received=False, finish_confirmed=False,
                   response_complete=False, failure="failed", browser_terminated_before_headers=True,
                   retry_reason="page_timeout_aborted", net_error_code=code)
            checkpoint(log.ledger, log.attempt, log.run, 4, "failed")
            log.ledger.finish(log.attempt, "unknown", reason=UNKNOWN_REQUEST)
            self.time += delay
            moment = datetime.fromtimestamp(self.time, CHINA).isoformat()
            append("observation_stopped", reason=UNKNOWN_REQUEST, source="request_handler", needs_review=True)
            self.state.write("block", {"reason": UNKNOWN_REQUEST, "category": "unknown", "keepalive_allowed": False,
                                       "http_status": None, "at": moment})
            if internal_error:
                self.state.event("block_ignored", reason="internal_error", active=UNKNOWN_REQUEST, at=moment)

        with patch.object(self, "incomplete_wire", side_effect=interrupted_wire):
            self.prepare_incomplete(http_status=None)
        identity = (self.attempt, self.spec.id, PERIOD, "p0004")
        for module in ("pmos.production_jilin_review", "pmos.production_jilin_unknown_evidence"):
            stopper = patch(f"{module}.INTERRUPTED_LIST_RETRY", identity)
            stopper.start()
            self.addCleanup(stopper.stop)

    def check_interrupted_retry_isolated(self, decision):
        self.prepare_interrupted_retry()
        history, block = self.offline_history(), self.state.blocked()
        status, stdout, stderr = self.invoke(decision=decision, approval=PAGE_VIEW_APPROVAL)
        self.assertEqual((status, stderr), (0, ""))
        entry = json.loads(stdout)["reviewed"]
        self.assertEqual(entry["decision"], ISOLATE_INCOMPLETE)
        self.assertEqual([page["page"] for page in entry["saved_pages"]], [1, 2, 3])
        self.assertEqual(entry["timeout_counts"], {"last_hour": 1, "today": 1, "failed_today": 1, "rescued_today": 0})
        self.assertEqual(entry["incomplete_target"]["net_error_code"], "net::ERR_ABORTED")
        self.assertEqual(self.state.blocked(), block)
        self.assertIsNone(self.state.read("page_cursor"))
        self.assertEqual(self.offline_history(), history)
        with closing(Ledger(self.database, read_only=True)) as ledger:
            self.assertFalse(open_checkpoint(ledger.db))
        with closing(sqlite3.connect(self.database)) as db:
            self.assertEqual(reviewed_unknown(db, self.attempt)[1:4],
                             (True, (entry["incomplete_target"]["run"], 4, self.attempt), entry))

    def test_review_list_timeout_isolates_the_interrupted_retry(self):
        self.check_interrupted_retry_isolated(LIST_TIMEOUT_DECISION)

    def test_isolate_incomplete_day_also_accepts_the_interrupted_retry(self):
        self.check_interrupted_retry_isolated(ISOLATE_INCOMPLETE)

    def test_interrupted_retry_refuses_unrelated_failure_and_approval(self):
        self.prepare_interrupted_retry(code="net::ERR_EMPTY_RESPONSE")
        self.assert_refusal("review_interrupted_list_retry_not_eligible", decision=ISOLATE_INCOMPLETE)
        self.assert_refusal("review_request_evidence_mismatch", decision=ISOLATE_INCOMPLETE, approval=PAGE_VIEW_APPROVAL)

    def test_interrupted_retry_refuses_late_stop(self):
        self.prepare_interrupted_retry(delay=11)
        self.assert_refusal("review_request_evidence_mismatch", decision=ISOLATE_INCOMPLETE, approval=PAGE_VIEW_APPROVAL)

    def test_interrupted_retry_refuses_missing_internal_error(self):
        self.prepare_interrupted_retry(internal_error=False)
        self.assert_refusal("review_request_evidence_mismatch", decision=ISOLATE_INCOMPLETE, approval=PAGE_VIEW_APPROVAL)

    def test_interrupted_retry_refuses_pending_requests(self):
        self.prepare_interrupted_retry()
        with closing(Ledger(self.database)) as ledger:
            ledger.db.execute("INSERT INTO production_requests VALUES('pending-fixture',1,NULL,?,NULL,1,'pending','POST',?,NULL,NULL)",
                              (self.time, LIST_QUERY))
        self.assert_refusal("production_unsettled_requires_review", decision=ISOLATE_INCOMPLETE, approval=PAGE_VIEW_APPROVAL)

    def test_interrupted_retry_refuses_a_new_original(self):
        self.prepare_interrupted_retry()
        directory = self.instance / "responses" / self.spec.id / PERIOD / f"attempt_{self.attempt}"
        directory.mkdir()
        (directory / "fixture.json").write_text("{}")
        self.assert_refusal("review_attempt_has_original", decision=ISOLATE_INCOMPLETE, approval=PAGE_VIEW_APPROVAL)

    def test_interrupted_retry_refuses_new_attempt_or_linked_retry(self):
        self.prepare_interrupted_retry()
        with closing(Ledger(self.database)) as ledger:
            ledger.db.execute("UPDATE jilin_in_place_list_retries SET retry_attempt=? WHERE original_attempt=?",
                              (self.attempt - 1, self.attempt))
        self.assert_refusal("review_interrupted_list_retry_not_eligible", decision=ISOLATE_INCOMPLETE, approval=PAGE_VIEW_APPROVAL)
        with closing(Ledger(self.database)) as ledger:
            ledger.db.execute("UPDATE jilin_in_place_list_retries SET retry_attempt=NULL WHERE original_attempt=?",
                              (self.attempt,))
            next_attempt = ledger.begin("collect", self.spec.id, PERIOD, "p0005")
            ledger.finish(next_attempt, "not_sent")
        self.assert_refusal("review_incomplete_attempt_not_eligible", decision=ISOLATE_INCOMPLETE, approval=PAGE_VIEW_APPROVAL)

    def test_guard_refuses_frame_detachment(self):
        self.prepare_guard_failure(recent=({"event": "framedetached", "age_ms": 1},))
        self.assert_refusal("review_request_evidence_mismatch", decision=ISOLATE_INCOMPLETE, approval=PAGE_VIEW_APPROVAL)

    def test_guard_refuses_crash_after_continue_failure(self):
        self.prepare_guard_failure(later="crash")
        self.assert_refusal("review_request_evidence_mismatch", decision=LIST_TIMEOUT_DECISION, approval=PAGE_VIEW_APPROVAL)

    def test_guard_refuses_deadline_before_headers(self):
        self.prepare_guard_failure(status=None, stage="response")
        self.assert_refusal("review_request_evidence_mismatch", decision=ISOLATE_INCOMPLETE, approval=PAGE_VIEW_APPROVAL)

    def test_guard_refuses_pending_requests_or_an_original(self):
        self.prepare_guard_failure()
        with closing(Ledger(self.database, clock=lambda: self.time)) as ledger:
            ledger.db.execute("INSERT INTO production_requests VALUES('pending-fixture',1,NULL,?,NULL,1,'pending','POST',?,NULL,NULL)",
                              (self.time, LIST_QUERY))
        self.assert_refusal("production_unsettled_requires_review", decision=ISOLATE_INCOMPLETE, approval=PAGE_VIEW_APPROVAL)
        with closing(Ledger(self.database)) as ledger:
            ledger.db.execute("DELETE FROM production_requests WHERE run='pending-fixture'")
        directory = self.instance / "responses" / self.spec.id / PERIOD / f"attempt_{self.attempt}"
        directory.mkdir()
        (directory / "fixture.json").write_text("{}")
        self.assert_refusal("review_attempt_has_original", decision=ISOLATE_INCOMPLETE, approval=PAGE_VIEW_APPROVAL)

    def test_guard_login_must_have_succeeded_after_the_precise_ack(self):
        entry = {"at": "2026-11-28T20:00:00+08:00"}
        at = "2026-11-28T20:00:10+08:00"
        self.state.event("block_acknowledged", at=at, reason=GUARD_UNKNOWN, approval=PAGE_VIEW_APPROVAL)
        log = self.root / "login.log"
        now = datetime.fromisoformat("2026-11-28T20:00:30+08:00").timestamp()
        for start, outcome, expected in (("20:00:09", "logged_in", "review_guard_timeout_login_not_fresh"),
                                         ("20:00:11", "logged_out", "review_timeout_cooldown_not_logged_in"),
                                         ("20:00:11", "logged_in", None)):
            with self.subTest(start=start, outcome=outcome):
                log.write_text(f"[设备：原绑定] 2026-11-28T{start}+08:00 jilin check_only: started\n"
                               f"[设备：原绑定] 2026-11-28T20:00:20+08:00 jilin check_only: {outcome}\n")
                if expected:
                    with self.assertRaisesRegex((RuntimeError, ValueError), expected):
                        require_guard_login(self.state, entry, PAGE_VIEW_APPROVAL, log, now=now)
                else:
                    self.assertEqual(require_guard_login(self.state, entry, PAGE_VIEW_APPROVAL, log, now=now)["status"], "logged_in")

    def test_guard_cooldown_keeps_the_daily_brake_and_requires_no_new_requests(self):
        self.prepare_guard_failure()
        ended = self.time
        daily = {"tier": "daily", "settled_at": ended, "ready_at": ended + 7200, "day_limit": 12}
        entry = {"incomplete_target": {"ended_at": ended}, "timeout_counts": {"last_hour": 3, "today": 8},
                 "guard_timeout_cooldown": daily}
        with closing(Ledger(self.database, clock=lambda: self.time)) as ledger:
            self.assertFalse(require_guard_cooldown(ledger.db, entry, now=ended + 7199))
            self.assertTrue(require_guard_cooldown(ledger.db, entry, now=ended + 7200))
            with self.assertRaisesRegex(RuntimeError, "review_timeout_cooldown_hard_limit"):
                require_guard_cooldown(ledger.db, {**entry, "timeout_counts": {"last_hour": 1, "today": 12, "day_limit": 12},
                    "guard_timeout_cooldown": {**daily, "tier": "hard_limit", "ready_at": None}}, now=ended + 7200)
            ledger.db.execute("INSERT INTO production_requests VALUES('later-fixture',1,NULL,?,?,1,'finished','POST',?,200,NULL)",
                              (ended + 1, ended + 2, LIST_QUERY))
            with self.assertRaisesRegex(ValueError, "review_timeout_cooldown_requests_present"):
                require_guard_cooldown(ledger.db, entry, now=ended + 7200)

    def test_guard_refuses_second_timeout_in_one_hour(self):
        self.prepare_guard_failure()
        with closing(Ledger(self.database, clock=lambda: self.time)) as ledger:
            prior = self.attempt - 1
            ledger.db.execute("UPDATE attempts SET outcome='unknown',http_status=NULL,reason=? WHERE id=?",
                              (GUARD_UNKNOWN, prior))
            ledger.db.execute("INSERT INTO production_requests VALUES('earlier',1,?,?,?,1,'unknown','POST',?,200,?)",
                              (prior, self.time - 90, self.time - 85, LIST_QUERY, GUARD_UNKNOWN))
        evidence = self.instance / "evidence/production_requests.jsonl"
        lines = evidence.read_bytes().splitlines(keepends=True)
        response = json.loads(lines[-1])
        evidence.write_bytes(canonical({**response, "run": "earlier", "sequence": 1, "official_attempt_id": prior})
                             + b"\n" + b"".join(lines))
        self.assert_refusal("review_guard_timeout_repeated", decision=LIST_TIMEOUT_DECISION, approval=PAGE_VIEW_APPROVAL)

    def test_explicitly_approved_third_guard_timeout_is_narrowly_reviewable(self):
        self.prepare_guard_failure()
        counts = {"guard_last_hour": 2, "last_hour": 2, "today": 2,
                  "failed_today": 0, "rescued_today": 0}
        with patch("pmos.production_jilin_review.EXPLICIT_GUARD_TIMEOUT_REVIEW",
                   (self.attempt, self.spec.id, PERIOD, "p0004")), \
             patch("pmos.production_jilin_review.list_timeout_counts", return_value=counts):
            status, stdout, stderr = self.invoke(decision=LIST_TIMEOUT_DECISION, approval=PAGE_VIEW_APPROVAL)
        self.assertEqual((status, stderr), (0, ""))
        entry = json.loads(stdout)["reviewed"]
        self.assertEqual(entry["timeout_counts"]["guard_last_hour"], 2)
        self.assertTrue(entry["explicit_guard_timeout_review"])

    def offline_history(self):
        with closing(Ledger(self.database, read_only=True, immutable=True)) as ledger:
            return {name: [tuple(row) for row in ledger.db.execute("SELECT * FROM " + name)] for name in (
                "attempts", "attempt_identities", "released_attempts", "legacy_records", "production_requests", "production_budget")}

    def test_review_rate_limited_page_requires_cooldown_and_keeps_the_verified_cursor(self):
        province_path = self.spec_path.parent.parent / "province.json"
        policy = json.loads(province_path.read_text())
        policy["policy"]["response_interval_seconds"] = 1
        province_path.write_bytes(canonical(policy))

        def rate_limit_wire(log, http_status):
            def append(event, **fields):
                log.append({"event": event, "at": datetime.fromtimestamp(self.time, timezone.utc).isoformat(), **fields})

            self.time += 0.1
            append("business_request", sequence=4, method="POST", path=self.spec.request["path"])
            self.time += 0.2
            self.state.write("block", {"reason": RATE_LIMIT_REQUEST, "category": "rate_limit", "keepalive_allowed": False,
                                       "at": datetime.fromtimestamp(self.time, CHINA).isoformat()})
            append("observation_stopped", reason=RATE_LIMIT_REQUEST, source="request_handler", needs_review=True)
            self.time += 0.001
            append("business_response", sequence=4, outcome="stopped", http_status=http_status, business_status="5030",
                   headers_received=True, source="request_handler", stage="classify", response_complete=True,
                   finish_confirmed=True, response_ended=self.time, reason=RATE_LIMIT_REQUEST, data_shape={"type": "null"})
            self.time += 0.05
            log.ledger.finish(log.attempt, "failed", reason=RATE_LIMIT_REQUEST)

        with patch.object(self, "incomplete_wire", side_effect=rate_limit_wire):
            self.prepare_incomplete()
        block = self.state.blocked()
        cursor = self.state.read("page_cursor")
        history = self.offline_history()
        with patch("pmos.production_jilin_review.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime.fromtimestamp(self.time, CHINA)
            self.assert_refusal("review_rate_limit_cooldown_active", decision=RESUME_RATE_LIMIT_PAGE,
                                approval=PAGE_VIEW_APPROVAL)
            clock.now.return_value = datetime.fromtimestamp(self.time + 1860, CHINA)
            status, stdout, stderr = self.invoke(decision=RESUME_RATE_LIMIT_PAGE, approval=PAGE_VIEW_APPROVAL)
        self.assertEqual((status, stderr), (0, ""))
        receipt = json.loads(stdout)["reviewed"]
        self.assertEqual((receipt["page"], receipt["verified_prefix_pages"], receipt["target"]["business_status"]), (4, 3, "5030"))
        self.assertEqual(self.state.blocked(), block)
        self.assertEqual(self.state.read("page_cursor"), cursor)
        updated = self.offline_history()
        released, = updated.pop("released_attempts")
        self.assertEqual(released[:2], (self.attempt, PAGE_VIEW_APPROVAL))
        self.assertEqual(updated, {key: value for key, value in history.items() if key != "released_attempts"})
        predecessor = self.attempt
        with closing(Ledger(self.database)) as ledger:
            self.attempt = ledger.begin("collect", self.spec.id, PERIOD, "p0004", identity=self.page_identity(4))
            ledger.not_sent(self.attempt, PAGE_PERIOD_REASON)
            ledger.settle_task(self.spec.id, PERIOD, "failed", reason=PAGE_PERIOD_ISOLATION)
        self.state.remove("page_cursor")
        self.state.remove("block")
        with closing(Ledger(self.database)) as ledger, ledger.db:
            payload, = ledger.db.execute("SELECT entry_json FROM jilin_attempt_reviews WHERE attempt_id=?", (predecessor,)).fetchone()
            altered = {**json.loads(payload), "verified_prefix_pages": 2}
            ledger.db.execute("UPDATE jilin_attempt_reviews SET entry_json=? WHERE attempt_id=?", (json.dumps(altered), predecessor))
        self.assert_refusal("review_period_prior_send_unproven", decision=DAY_RECOLLECT, approval=PAGE_VIEW_APPROVAL)
        with closing(Ledger(self.database)) as ledger, ledger.db:
            ledger.db.execute("UPDATE jilin_attempt_reviews SET entry_json=? WHERE attempt_id=?", (payload, predecessor))
        status, stdout, stderr = self.invoke(decision=DAY_RECOLLECT, approval=PAGE_VIEW_APPROVAL)
        self.assertEqual((status, stderr), (0, ""))
        self.assertEqual(json.loads(stdout)["reviewed"]["reviewed_rate_limit_predecessor"], predecessor)

    def hold_timeout(self):
        block = self.state.blocked()
        self.state.write("dataset_holds", {self.spec.id: {"status": "paused", "period": PERIOD,
            "reason": LIST_TIMEOUT_HOLD, "attempt_id": self.attempt, "block": block,
            "at": block["at"], "approval": PAGE_VIEW_APPROVAL}})
        return block

    def test_automatic_list_timeout_reopens_continuation_without_altering_wire_history(self):
        self.spec.request["path"] = LIST_QUERY
        self.prepare_incomplete()
        block = self.hold_timeout()
        history = self.offline_history()
        status, stdout, stderr = self.invoke(decision=LIST_TIMEOUT_DECISION, approval=PAGE_VIEW_APPROVAL)
        self.assertEqual((status, stderr), (0, ""))
        reviewed = json.loads(stdout)["reviewed"]
        self.assertEqual((reviewed["next_page"], reviewed["timeout_counts"], reviewed["no_original"]),
                         (4, {"last_hour": 1, "today": 1, "failed_today": 0, "rescued_today": 0}, True))
        self.assertEqual((self.task()["status"], self.task()["reason"]), ("pending", "jilin_day_recollect"))
        self.assertEqual(self.state.blocked(), block)
        self.assertIsNone(self.state.read("page_cursor"))
        self.assertEqual(self.offline_history(), history)

    def set_wire_failure(self, failure):
        path = self.instance / "evidence/production_requests.jsonl"
        evidence = [json.loads(line) for line in path.read_bytes().splitlines()]
        evidence[-1]["failure"] = failure
        path.write_bytes(b"".join(canonical(item) + b"\n" for item in evidence))

    def test_automatic_list_timeout_accepts_transport_failure_before_headers(self):
        self.spec.request["path"] = LIST_QUERY
        self.prepare_incomplete(http_status=None)
        self.set_wire_failure("failed")
        block = self.hold_timeout()
        history = self.offline_history()
        status, stdout, stderr = self.invoke(decision=LIST_TIMEOUT_DECISION, approval=PAGE_VIEW_APPROVAL)
        self.assertEqual((status, stderr), (0, ""))
        reviewed = json.loads(stdout)["reviewed"]
        self.assertEqual(reviewed["timeout_counts"], {"last_hour": 1, "today": 1, "failed_today": 1, "rescued_today": 0})
        self.assertEqual(reviewed["next_page"], 4)
        self.assertEqual(self.state.blocked(), block)
        self.assertEqual(self.offline_history(), history)

    def test_automatic_list_timeout_refuses_transport_failure_after_headers(self):
        self.spec.request["path"] = LIST_QUERY
        self.prepare_incomplete(http_status=200)
        self.set_wire_failure("failed")
        self.hold_timeout()
        self.assert_refusal("review_request_evidence_mismatch", decision=LIST_TIMEOUT_DECISION, approval=PAGE_VIEW_APPROVAL)

    def test_automatic_list_timeout_refuses_cancelled_before_headers(self):
        self.spec.request["path"] = LIST_QUERY
        self.prepare_incomplete(http_status=None)
        self.set_wire_failure("cancelled")
        self.hold_timeout()
        self.assert_refusal("review_request_evidence_mismatch", decision=LIST_TIMEOUT_DECISION, approval=PAGE_VIEW_APPROVAL)

    def prepare_recollection_timeout(self, failure="failed", http_status=None):
        self.spec.request["path"] = LIST_QUERY
        self.day_incident(prefix_pages=5)
        source = self.attempt
        self.assert_day_authorization()
        with closing(Ledger(self.database, clock=lambda: self.time)) as ledger:
            first = ledger.begin("collect", self.spec.id, PERIOD, "p0001", identity=self.page_identity(1), day_recollect=source)
            log = ProductionLog(ledger, "synthetic-recollection-first-page")
            log.attempt = first
            log.append({"event": "business_request", "sequence": 1, "method": "POST", "path": LIST_QUERY})
            log.append({"event": "business_response", "sequence": 1, "outcome": "finished", "http_status": 200})
            ledger.finish(first, "success", http_status=200)
            first_digest = self.saved_pages[0]["sha256"]
            with ledger.db:
                ledger.db.execute("UPDATE jilin_day_recollection_attempts SET received_sha256=?,records=1,reported_total=7,"
                                  "comparison='same' WHERE attempt_id=?", (first_digest, first))
            self.attempt = ledger.begin("collect", self.spec.id, PERIOD, "p0002", identity=self.page_identity(2), day_recollect=source)
            log = ProductionLog(ledger, "synthetic-recollection-timeout")
            log.attempt = self.attempt
            self.incomplete_wire(log, http_status)
        self.set_wire_failure(failure)
        self.state.write("page_cursor", {"dataset": self.spec.id, "period": PERIOD, "scope": "", "page": 2,
                                         "page_size": 1, "pages": self.saved_pages[:1], "records": 1,
                                         "reported_total": 7, "new_items": 0, "jilin_day_recollect": source})
        self.hold_timeout()
        return source

    def test_automatic_list_timeout_resumes_existing_plan_once_without_changing_history(self):
        from pmos import production_jilin_recollect as recollections
        from tools.jilin_planned_cutover import reviewed_unknown

        source = self.prepare_recollection_timeout()
        cursor = self.state.read("page_cursor")
        history = self.offline_history()
        with closing(Ledger(self.database, read_only=True)) as ledger:
            original_plan = dict(recollections.plan_for(ledger, self.spec.id, PERIOD, ""))
            original_failed = dict(recollections.page_attempt(ledger, source, 2, raw=True))
        status, output, error = self.invoke(decision=LIST_TIMEOUT_DECISION, approval=PAGE_VIEW_APPROVAL)
        self.assertEqual((status, error), (0, ""))
        entry = json.loads(output)["reviewed"]
        self.assertEqual((entry["decision"], entry["recollection_source_attempt_id"], entry["next_page"],
                          entry["verified_prefix_pages"], entry["previous_sha256"]),
                         ("resume-recollection-list-page", source, 2, 1, self.saved_pages[1]["sha256"]))
        self.assertEqual(self.offline_history(), history)
        self.assertEqual(self.state.read("page_cursor"), cursor)
        with closing(Ledger(self.database)) as ledger:
            self.assertEqual(dict(recollections.plan_for(ledger, self.spec.id, PERIOD, "")), original_plan)
            self.assertEqual(dict(recollections.page_attempt(ledger, source, 2, raw=True)), original_failed)
            ledger.db.row_factory = None
            self.assertEqual(reviewed_unknown(ledger.db, self.attempt)[3], entry)
            ledger.db.row_factory = sqlite3.Row
            self.assertIsNone(recollections.page_attempt(ledger, source, 2))
            retry = ledger.begin("collect", self.spec.id, PERIOD, "p0002", identity=self.page_identity(2), day_recollect=source)
            self.assertEqual(recollections.page_attempt(ledger, source, 2)["attempt_id"], retry)
            log = ProductionLog(ledger, "synthetic-recollection-retry")
            log.attempt = retry
            self.incomplete_wire(log, None)
            self.attempt = retry
        self.hold_timeout()
        self.assert_refusal("jilin_day_recollect_evidence_mismatch", decision=LIST_TIMEOUT_DECISION,
                            approval=PAGE_VIEW_APPROVAL)

    def test_recollection_timeout_rejects_changed_cursor_and_accepts_deadline(self):
        self.prepare_recollection_timeout()
        cursor = self.state.read("page_cursor")
        self.state.write("page_cursor", {**cursor, "records": 9})
        self.assert_refusal("review_recollection_timeout_mismatch", decision=LIST_TIMEOUT_DECISION,
                            approval=PAGE_VIEW_APPROVAL)
        self.set_wire_failure("deadline")
        self.state.write("page_cursor", cursor)
        status, _, error = self.invoke(decision=LIST_TIMEOUT_DECISION, approval=PAGE_VIEW_APPROVAL)
        self.assertEqual((status, error), (0, ""))

    def test_recollection_timeout_rejects_headers_received(self):
        self.prepare_recollection_timeout(failure="deadline", http_status=200)
        self.assert_refusal("review_recollection_timeout_mismatch", decision=LIST_TIMEOUT_DECISION,
                            approval=PAGE_VIEW_APPROVAL)

    def prepare_recollection_protection(self, reason, http=200):
        self.spec.request["path"] = LIST_QUERY
        self.day_incident(prefix_pages=3)
        source = self.attempt
        self.assert_day_authorization()
        self.state.remove("page_cursor")
        with closing(Ledger(self.database, clock=lambda: self.time)) as ledger:
            self.attempt = ledger.begin("collect", self.spec.id, PERIOD, "p0001", identity=self.page_identity(1),
                                        day_recollect=source)
            log = ProductionLog(ledger, "synthetic-recollection-protection")
            log.attempt = self.attempt

            def append(event, **fields):
                log.append({"event": event, "at": datetime.fromtimestamp(self.time, timezone.utc).isoformat(), **fields})

            if reason == PAGE_PERIOD_REASON:
                append("business_aborted", sequence=1, method="POST", path=LIST_QUERY, outcome="not_sent", reason=reason)
                ledger.not_sent(self.attempt, reason)
                self.state.write("block", {"reason": reason, "category": "local", "keepalive_allowed": False,
                                           "at": datetime.fromtimestamp(self.time, CHINA).isoformat()})
            else:
                append("business_request", sequence=1, method="POST", path=LIST_QUERY)
                self.time += 0.1
                append("observation_stopped", reason=reason, source="request_handler", needs_review=True)
                self.state.write("block", {"reason": reason, "category": "auth" if reason == AUTH_REQUEST else "rate_limit",
                                           "keepalive_allowed": False, "at": datetime.fromtimestamp(self.time, CHINA).isoformat()})
                self.time += 0.01
                append("business_response", sequence=1, outcome="stopped", http_status=http,
                       business_status="401" if reason == AUTH_REQUEST else "5030", stage="classify",
                       source="request_handler", headers_received=True, finish_confirmed=True, response_complete=True,
                       response_ended=self.time, reason=reason, data_shape={"type": "null"},
                       **({"rate_limit_trigger": "retry_later"} if reason == RATE_LIMIT_REQUEST else {}))
                ledger.finish(self.attempt, "failed", reason=reason)
        return source

    def assert_recollection_isolated(self, source):
        history, block = self.offline_history(), self.state.blocked()
        archives = {name: tree_sha(self.instance / name) for name in ("original", "responses", "quarantine")}
        query = "SELECT entry_json,approval,status,finished_at FROM jilin_day_recollections WHERE source_attempt_id=?"
        with closing(Ledger(self.database, read_only=True)) as ledger:
            original = tuple(ledger.db.execute(query, (source,)).fetchone())
            pages = [tuple(row) for row in ledger.db.execute("SELECT * FROM jilin_day_recollection_attempts")]
        status, output, error = self.invoke(decision=ISOLATE_RECOLLECTION, approval=PAGE_VIEW_APPROVAL)
        self.assertEqual((status, error), (0, ""))
        entry = json.loads(output)["reviewed"]
        self.assertEqual((entry["recollection_source_attempt_id"], entry["block_reason"]), (source, block["reason"]))
        self.assertEqual(self.state.blocked(), block)
        self.assertIsNone(self.state.read("page_cursor"))
        self.assertEqual(self.offline_history(), history)
        self.assertEqual({name: tree_sha(self.instance / name) for name in archives}, archives)
        self.assertEqual((self.task()["status"], self.task()["reason"]), ("failed", RECOLLECTION_ISOLATION))
        with closing(Ledger(self.database, read_only=True)) as ledger:
            updated = tuple(ledger.db.execute(query, (source,)).fetchone())
            self.assertEqual(updated[:3], (*original[:2], "isolated"))
            self.assertIsNotNone(updated[3])
            self.assertEqual([tuple(row) for row in ledger.db.execute("SELECT * FROM jilin_day_recollection_attempts")], pages)
        replay_status, replay_output, replay_error = self.invoke(decision=ISOLATE_RECOLLECTION, approval=PAGE_VIEW_APPROVAL)
        self.assertEqual((replay_status, json.loads(replay_output), replay_error), (0, json.loads(output), ""))
        return entry

    def test_isolate_recollection_after_401_preserves_originals_and_charge(self):
        source = self.prepare_recollection_protection(AUTH_REQUEST)
        entry = self.assert_recollection_isolated(source)
        self.assertEqual((entry["target"]["business_status"], entry["target"]["charged"]), ("401", 1))

    def assert_reopened(self, source, terminal, compared, *, continue_round=True):
        from pmos import production_jilin_recollect as recollections

        history = self.offline_history()
        archives = {name: tree_sha(self.instance / name) for name in ("original", "responses", "quarantine")}
        with closing(Ledger(self.database, read_only=True)) as ledger:
            original = ledger.db.execute("SELECT entry_json,approval FROM jilin_day_recollections WHERE source_attempt_id=?",
                                         (source,)).fetchone()
            reservations = [tuple(row) for row in ledger.db.execute("SELECT * FROM jilin_day_recollection_attempts")]
        self.attempt = source
        status, output, error = self.invoke(decision=REOPEN, approval=PAGE_VIEW_APPROVAL)
        self.assertEqual((status, error), (0, ""))
        entry = json.loads(output)["reviewed"]
        self.assertEqual((entry["isolated_attempt"], entry["next_page"], entry["previous_comparisons"]), (terminal, 1, compared))
        self.assertEqual(self.offline_history(), history)
        self.assertEqual({name: tree_sha(self.instance / name) for name in archives}, archives)
        with closing(Ledger(self.database)) as ledger:
            plan = recollections.plan_for(ledger, self.spec.id, PERIOD, "")
            self.assertEqual((plan["entry_json"], plan["approval"]), tuple(original))
            self.assertEqual([tuple(row) for row in ledger.db.execute("SELECT * FROM jilin_day_recollection_attempts")], reservations)
            self.assertEqual(recollections._compared(ledger, source), [])
            self.assertIsNone(recollections.page_attempt(ledger, source, 1))
            self.assertIsNone(recollections._reviewed_retry(ledger, plan, 2, "p0002"))
            with self.assertRaisesRegex(ValueError, recollections.REFUSED):
                ledger.begin("collect", self.spec.id, PERIOD, "p0002", identity=self.page_identity(2), day_recollect=source)
            if not continue_round:
                return entry
            new = ledger.begin("collect", self.spec.id, PERIOD, "p0001", identity=self.page_identity(1), day_recollect=source)
            self.assertEqual(recollections.page_attempt(ledger, source, 1)["previous_sha256"], self.saved_pages[0]["sha256"])
            ledger.finish(new, "success", http_status=200)
            ledger._write("UPDATE jilin_day_recollection_attempts SET received_sha256=previous_sha256,records=1,"
                          "reported_total=7,comparison='same' WHERE attempt_id=?", (new,))
            second = ledger.begin("collect", self.spec.id, PERIOD, "p0002", identity=self.page_identity(2), day_recollect=source)
            self.assertEqual(recollections.page_attempt(ledger, source, 2)["previous_sha256"], self.saved_pages[1]["sha256"])
            ledger.not_sent(second, PAGE_PERIOD_REASON)
        self.assert_refusal("review_recollection_reopen_mismatch", decision=REOPEN, approval=PAGE_VIEW_APPROVAL)

    def test_reopen_authorized_401_from_page_one_and_refuse_live_cursor(self):
        source = self.prepare_recollection_protection(AUTH_REQUEST)
        terminal = self.attempt
        self.assert_recollection_isolated(source)
        self.attempt = source
        self.state.remove("dataset_holds")
        self.assert_refusal("review_recollection_reopen_mismatch", decision=REOPEN, approval=PAGE_VIEW_APPROVAL)
        self.state.remove("block")
        self.state.write("page_cursor", {"page": 1})
        self.assert_refusal("review_recollection_reopen_mismatch", decision=REOPEN, approval=PAGE_VIEW_APPROVAL)
        self.state.remove("page_cursor")
        self.assert_reopened(source, terminal, 0)

    def test_reopen_refuses_new_unrelated_attempt_on_the_same_day(self):
        source = self.prepare_recollection_protection(AUTH_REQUEST)
        self.assert_recollection_isolated(source)
        self.state.remove("block")
        self.state.remove("dataset_holds")
        with closing(Ledger(self.database, clock=lambda: self.time)) as ledger:
            other = ledger.begin("collect", self.spec.id, PERIOD, "p0005", identity=self.page_identity(5))
            ledger.not_sent(other, PAGE_PERIOD_REASON)
        self.attempt = source
        self.assert_refusal("review_recollection_reopen_mismatch", decision=REOPEN, approval=PAGE_VIEW_APPROVAL)

    def test_reopen_after_reviewed_timeout_and_unsent_retry(self):
        from pmos import production_jilin_recollect as recollections

        source = self.prepare_recollection_timeout()
        self.assertEqual(self.invoke(decision=LIST_TIMEOUT_DECISION, approval=PAGE_VIEW_APPROVAL)[0], 0)
        self.state.remove("block")
        self.state.remove("dataset_holds")
        self.state.remove("page_cursor")
        with closing(Ledger(self.database, clock=lambda: self.time)) as ledger:
            terminal = ledger.begin("collect", self.spec.id, PERIOD, "p0002", identity=self.page_identity(2), day_recollect=source)
            ledger.not_sent(terminal, PAGE_PERIOD_REASON)
            with ledger.db:
                ledger.db.execute("BEGIN IMMEDIATE")
                self.assertTrue(recollections.isolate(ledger, source, self.page_identity(2), PERIOD, "", terminal))
                ledger.settle_task(self.spec.id, PERIOD, "failed", reason=PAGE_PERIOD_ISOLATION)
        self.state.event("item_isolated", dataset=self.spec.id, period=PERIOD, scope="", attempt=terminal,
                         reason=PAGE_PERIOD_ISOLATION, category="local", next_page=2, pages_saved=1, records_saved=1,
                         recollection_source_attempt_id=source, at=datetime.fromtimestamp(self.time, CHINA).isoformat())
        self.assert_reopened(source, terminal, 1)

    def test_second_reopen_preserves_legacy_receipt_and_compares_new_tail(self):
        from pmos import production_jilin_recollect as recollections
        from pmos.engine import Result, store_collection_result
        from pmos.validate import Response

        self.spec.request["path"] = LIST_QUERY
        self.day_incident(prefix_pages=1)
        source = self.attempt
        self.assert_day_authorization()
        self.state.remove("page_cursor")
        with closing(Ledger(self.database, clock=lambda: self.time)) as ledger:
            first_terminal = ledger.begin("collect", self.spec.id, PERIOD, "p0001", identity=self.page_identity(1), day_recollect=source)
            log = ProductionLog(ledger, "synthetic-first-isolation")
            log.attempt = first_terminal
            self.incomplete_wire(log, None)
        self.attempt = first_terminal
        self.set_wire_failure("failed")
        self.assert_recollection_isolated(source)
        self.state.remove("block")
        self.state.remove("dataset_holds")

        old_schema = "CREATE TABLE IF NOT EXISTS jilin_day_recollection_reopens(source_attempt_id INTEGER PRIMARY KEY, " \
                     "isolated_attempt_id INTEGER NOT NULL, entry_json TEXT NOT NULL, approval TEXT NOT NULL)"
        with patch("pmos.production_jilin_reopen.REOPEN_SCHEMA", old_schema):
            self.assert_reopened(source, first_terminal, 0, continue_round=False)
        with closing(Ledger(self.database, clock=lambda: self.time)) as ledger:
            first_receipt = tuple(recollections.latest_reopen(ledger, source))
            first_digest = self.saved_pages[0]["sha256"]
            for page in (1, 2):
                self.time += 1
                slot = collection_page_scope("", page)
                attempt = ledger.begin("collect", self.spec.id, PERIOD, slot, identity=self.page_identity(page), day_recollect=source)
                log = ProductionLog(ledger, f"synthetic-new-round-{page}")
                log.attempt = attempt
                log.append({"event": "business_request", "sequence": 1, "method": "POST", "path": LIST_QUERY})
                log.append({"event": "business_response", "sequence": 1, "outcome": "finished", "http_status": 200})
                ledger.finish(attempt, "success", http_status=200)
                digest, verdict = first_digest, "same"
                if page == 2:
                    raw = canonical({"status": 200, "data": {"current": 2, "size": 1, "total": 3, "records": [{"value": 2}]}})
                    saved = store_collection_result(Archive(self.instance / "original", "jilin"), self.spec, PERIOD, "", {},
                                                    Result(None, Response(200, "application/json", raw)), page=2, count=1,
                                                    recollection_source_attempt_id=source, recollection_attempt_id=attempt,
                                                    comparison="new", previous_sha256=None)
                    Archive(self.instance / "responses", "jilin").store(self.spec.id, PERIOD, raw, ".json",
                                                                         scope=f"attempt_{attempt}", outcome="saved")
                    digest, verdict = saved["sha256"], "new"
                ledger._write("UPDATE jilin_day_recollection_attempts SET received_sha256=?,records=1,reported_total=3,"
                              "comparison=? WHERE attempt_id=?", (digest, verdict, attempt))
            terminal = ledger.begin("collect", self.spec.id, PERIOD, "p0003", identity=self.page_identity(3), day_recollect=source)
            ledger.not_sent(terminal, PAGE_PERIOD_REASON)
            with ledger.db:
                ledger.db.execute("BEGIN IMMEDIATE")
                self.assertTrue(recollections.isolate(ledger, source, self.page_identity(3), PERIOD, "", terminal))
                ledger.settle_task(self.spec.id, PERIOD, "failed", reason=PAGE_PERIOD_ISOLATION)
        self.state.event("item_isolated", dataset=self.spec.id, period=PERIOD, scope="", attempt=terminal,
                         reason=PAGE_PERIOD_ISOLATION, category="local", next_page=3, pages_saved=2, records_saved=2,
                         recollection_source_attempt_id=source, at=datetime.fromtimestamp(self.time, CHINA).isoformat())
        newer = self.assert_reopened(source, terminal, 2, continue_round=False)
        self.assertEqual(newer["previous_isolated_attempt"], first_terminal)
        self.assertEqual(newer["retained_tail"], [{"page": 2, "sha256": saved["sha256"], "records": 1,
                                                   "identity_key": self.page_identity(2).key}])
        with closing(Ledger(self.database)) as ledger:
            receipts = ledger.db.execute("SELECT * FROM jilin_day_recollection_reopens ORDER BY isolated_attempt_id").fetchall()
            self.assertEqual((len(receipts), tuple(receipts[0])), (2, first_receipt))
            first = ledger.begin("collect", self.spec.id, PERIOD, "p0001", identity=self.page_identity(1), day_recollect=source)
            ledger.finish(first, "success", http_status=200)
            ledger._write("UPDATE jilin_day_recollection_attempts SET received_sha256=previous_sha256,records=1,"
                          "reported_total=3,comparison='same' WHERE attempt_id=?", (first,))
            second = ledger.begin("collect", self.spec.id, PERIOD, "p0002", identity=self.page_identity(2), day_recollect=source)
            self.assertEqual(recollections.page_attempt(ledger, source, 2)["attempt_id"], second)
            self.assertEqual(recollections.page_attempt(ledger, source, 2)["previous_sha256"], saved["sha256"])

    def test_isolate_recollection_after_unsent_refusal(self):
        source = self.prepare_recollection_protection(PAGE_PERIOD_REASON)
        self.assertTrue(self.assert_recollection_isolated(source)["target_not_sent"])

    def test_isolate_recollection_after_failed_or_deadline_preserves_comparisons(self):
        from tools.jilin_planned_cutover import reviewed_unknown

        source = self.prepare_recollection_timeout(failure="failed")
        entry = self.assert_recollection_isolated(source)
        self.assertEqual(entry["verified_prefix_pages"], 1)
        with closing(Ledger(self.database, read_only=True)) as ledger:
            ledger.db.row_factory = None
            self.assertEqual(reviewed_unknown(ledger.db, self.attempt)[3], entry)

    def test_isolate_recollection_after_header_deadline(self):
        source = self.prepare_recollection_timeout(failure="deadline", http_status=200)
        self.assert_recollection_isolated(source)

    def test_recollection_isolation_refuses_rate_limit(self):
        self.prepare_recollection_protection(RATE_LIMIT_REQUEST)
        self.assert_refusal("review_recollection_isolation_mismatch", decision=ISOLATE_RECOLLECTION, approval=PAGE_VIEW_APPROVAL)

    def test_reviewed_5030_recollection_isolated_after_cooldown_and_login(self):
        source = self.prepare_recollection_protection(RATE_LIMIT_REQUEST)
        arguments = {"decision": ISOLATE_RECOLLECTION, "approval": PAGE_VIEW_APPROVAL}
        fleet_log = self.root / "fleet-check.log"
        approved_tuple = (self.attempt, self.spec.id, PERIOD, 1, source)
        with patch("pmos.production_jilin_review.REVIEWED_RECOLLECTION_5030", approved_tuple), \
                patch("pmos.production_jilin_review.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime.fromtimestamp(self.time + 30, CHINA)
            self.assert_refusal("review_rate_limit_cooldown_active", **arguments)
            checked = datetime.fromtimestamp(self.time + 1900, CHINA)
            clock.now.return_value = checked
            self.assert_refusal("review_timeout_cooldown_not_logged_in", **arguments)
            fleet_log.write_text(f"[设备：原绑定] {checked.isoformat()} jilin check_only: started\n"
                                 f"[设备：原绑定] {checked.isoformat()} jilin check_only: logged_in\n")
            history = self.offline_history()
            status, output, error = self.invoke(**arguments, fleet_check_log=fleet_log)
            self.assertEqual((status, error), (0, ""))
            entry = json.loads(output)["reviewed"]
            self.assertEqual(entry["target"]["business_status"], "5030")
            self.assertEqual(entry["fleet"]["status"], "logged_in")
            self.assertEqual(self.task()["reason"], RECOLLECTION_ISOLATION)
            self.assertEqual(self.offline_history(), history)
            self.assertEqual(self.state.blocked()["reason"], RATE_LIMIT_REQUEST)

    def test_recollection_isolation_refuses_http_412_even_with_auth_reason(self):
        self.prepare_recollection_protection(AUTH_REQUEST, http=412)
        self.assert_refusal("review_request_evidence_mismatch", decision=ISOLATE_RECOLLECTION, approval=PAGE_VIEW_APPROVAL)

    def test_recollection_isolation_refuses_pending_request(self):
        self.prepare_recollection_protection(AUTH_REQUEST)
        with closing(Ledger(self.database)) as ledger, ledger.db:
            ledger.db.execute("UPDATE production_requests SET outcome='pending' WHERE attempt_id=?", (self.attempt,))
        self.assert_refusal("production_unsettled_requires_review", decision=ISOLATE_RECOLLECTION, approval=PAGE_VIEW_APPROVAL)

    def test_recollection_isolation_refuses_new_original(self):
        self.prepare_recollection_protection(AUTH_REQUEST)
        Archive(self.instance / "responses", "jilin").store(self.spec.id, PERIOD, b"{}", ".json", scope=f"attempt_{self.attempt}")
        self.assert_refusal("review_attempt_has_original", decision=ISOLATE_RECOLLECTION, approval=PAGE_VIEW_APPROVAL)

    def test_list_timeout_history_counts_only_pre_header_failures_and_deadlines(self):
        self.time = 8 * 3600
        self.spec.request["path"] = LIST_QUERY
        self.prepare_incomplete(http_status=None)
        self.set_wire_failure("failed")
        with closing(Ledger(self.database, clock=lambda: self.time)) as ledger:
            target = ledger.db.execute("SELECT run,sequence,ended_at FROM production_requests WHERE attempt_id=?",
                                       (self.attempt,)).fetchone()
            for sequence, age, http, failure in ((1, 4000, None, "failed"), (2, 4200, None, "failed"),
                                                  (3, 4400, None, "failed"), (4, 100, None, "failed"),
                                                  (5, 200, 200, "deadline"), (6, 300, 200, "failed"),
                                                  (7, 400, None, "cancelled")):
                self.time = target["ended_at"] - age
                old = ledger.begin("collect", self.spec.id, "2026-01-18", "p0001")
                log = ProductionLog(ledger, "synthetic-timeout-history")
                log.attempt = old
                log.append({"event": "business_request", "sequence": sequence, "method": "POST", "path": LIST_QUERY})
                self.time += 0.1
                log.append({"event": "business_response", "sequence": sequence, "outcome": "unknown", "http_status": http,
                            "reason": UNKNOWN_REQUEST, "source": "request_handler", "failure": failure,
                            "response_complete": False, "finish_confirmed": False, "headers_received": http is not None,
                            "stage": "response" if http is None else "finish"})
                ledger.finish(old, "unknown", reason=UNKNOWN_REQUEST)
            self.assertEqual(list_timeout_counts(ledger, self.instance, target),
                             {"last_hour": 3, "today": 6, "failed_today": 5, "rescued_today": 0})

    def test_automatic_list_timeout_accepts_first_page_with_headers_only(self):
        self.spec.request["path"] = LIST_QUERY
        self.prepare_incomplete(prefix_pages=0)
        self.state.remove("page_cursor")
        self.hold_timeout()
        status, stdout, stderr = self.invoke(decision=LIST_TIMEOUT_DECISION, approval=PAGE_VIEW_APPROVAL)
        self.assertEqual((status, stderr), (0, ""))
        reviewed = json.loads(stdout)["reviewed"]
        self.assertEqual((reviewed["next_page"], reviewed["saved_pages"], reviewed["incomplete_target"]["http_status"]),
                         (1, [], 200))
        self.assertEqual(self.task()["reason"], "jilin_day_recollect")

    def test_automatic_list_timeout_threshold_preserves_block_and_cursor(self):
        self.spec.request["path"] = LIST_QUERY
        self.prepare_incomplete()
        block = self.hold_timeout()
        cursor = self.state.read("page_cursor")
        for counts in ({"last_hour": 3, "today": 3}, {"last_hour": 1, "today": 8}):
            with patch("pmos.production_jilin_review.list_timeout_counts", return_value=counts):
                self.assert_refusal("review_list_timeout_threshold", decision=LIST_TIMEOUT_DECISION, approval=PAGE_VIEW_APPROVAL)
            self.assertEqual(self.state.blocked(), block)
            self.assertEqual(self.state.read("page_cursor"), cursor)
            self.assertIsNone(self.task()["reason"])
        self.assertFalse(list_timeout_threshold_reached({"last_hour": 2, "today": 7, "failed_today": 7}))

    def test_automatic_list_timeout_restarts_filter_proof_under_a_fresh_bounded_identity(self):
        self.spec.request["path"] = LIST_QUERY
        self.prepare_incomplete(prefix_pages=0)
        self.state.remove("page_cursor")
        self.hold_timeout()
        proof_id = _trial_id(self.spec, PERIOD)
        identity = TaskIdentity("jilin", ACCOUNT, self.spec.id, {"kind": "day", "label": PERIOD},
                                {"_page_size": 1, "_jilin_filter_proof": proof_id}, 1)
        scope = collection_page_scope(proof_scope(proof_id, {}), 1)
        with closing(Ledger(self.database)) as ledger, ledger.db:
            ledger.db.execute("UPDATE attempts SET scope=? WHERE id=?", (scope, self.attempt))
            ledger.db.execute("UPDATE attempt_identities SET identity_key=?,identity_json=? WHERE attempt_id=?",
                              (identity.key, canonical(identity.document()).decode(), self.attempt))
        self.state.write(TRIALS, {self.spec.id: {"status": "review", "reason": UNKNOWN_REQUEST, "period": PERIOD,
            "approval": PAGE_VIEW_APPROVAL, "max_queries": 10, "proof_id": proof_id, "native": None, "queries": {},
            "dirty": False}})
        history = self.offline_history()
        status, stdout, stderr = self.invoke(decision=LIST_TIMEOUT_DECISION, approval=PAGE_VIEW_APPROVAL)
        self.assertEqual((status, stderr), (0, ""))
        result = json.loads(stdout)
        receipt, plan = result["reviewed"], self.state.read(TRIALS)[self.spec.id]
        self.assertEqual((receipt["decision"], receipt["verified_prefix_pages"], plan["max_queries"],
                          plan["restarted_unknown"], result["proof_status"]), (PROOF_UNKNOWN_DECISION, 0, 10, self.attempt, "pending"))
        self.assertEqual(plan["proof_id"], _trial_id(self.spec, PERIOD, restarted_unknown=self.attempt))
        self.assertNotEqual(plan["proof_id"], proof_id)
        self.assertEqual(self.offline_history(), history)
        self.assertIsNone(self.task()["reason"])

    def proof_incident(self, reason):
        self.spec.scopes = []
        self.scope = ""
        self.spec.request["path"] = LIST_QUERY
        self.spec.source["decoder_contract"]["success_statuses"] = [200]
        self.spec.save(self.spec_path)
        self.prepare_ledger()
        proof_id = _trial_id(self.spec, PERIOD)
        dimensions = {"_jilin_filter_proof": proof_id, "_page_size": 1}
        period = {"kind": "day", "label": PERIOD}
        directory = self.state.root / "jilin_filter_coverage"
        directory.mkdir()
        _, option = fixture_choice(self.spec.id, 1)
        native = fixture_artifact(directory, {
            "dataset": self.spec.id, "period": PERIOD, "complete": True, "control_count": 1,
            "controls": [{"position": 1, "kind": "element", "pagination": False, "modelBound": True}],
            "opened": [{"position": 1, "options": [option]}],
        })
        payload = {"status": 200, "data": {"total": 2, "current": 1, "size": 1, "records": [{"value": 1}]}}
        digest = fixture_artifact(directory, payload)
        with closing(Ledger(self.database, clock=lambda: self.time)) as ledger:
            prefix = ledger.begin("collect", self.spec.id, PERIOD, collection_page_scope(proof_scope(proof_id, {}), 1),
                                  identity=TaskIdentity("jilin", ACCOUNT, self.spec.id, period, dimensions, 1))
            Archive(self.instance / "responses", "jilin").store(self.spec.id, PERIOD, json.dumps(payload).encode(),
                                                                 ".json", scope=f"attempt_{prefix}", outcome="saved")
            ledger.finish(prefix, "success", http_status=200)
            ledger._write("INSERT INTO production_requests VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                          ("proof-prefix", 1, prefix, self.time, self.time, 1, "finished", "POST", LIST_QUERY, 200, None))
            scope = collection_page_scope(proof_scope(proof_id, {}), 2)
            self.attempt = ledger.begin("collect", self.spec.id, PERIOD, scope,
                                        identity=TaskIdentity("jilin", ACCOUNT, self.spec.id, period, dimensions, 2))
            log = ProductionLog(ledger, "proof-failure")
            log.attempt = self.attempt
            if reason == UNKNOWN_REQUEST:
                self.incomplete_wire(log, 200)
                self.hold_timeout()
            else:
                log.append({"event": "business_request", "sequence": 1, "method": "POST", "path": LIST_QUERY})
                self.time += 0.1
                if reason == ZERO_TOTAL_FAILURE:
                    raw = canonical({"status": 200, "data": {"total": 0, "current": 2, "size": 1,
                                                              "pages": 0, "records": []}})
                    Archive(self.instance / "quarantine", "jilin").store(self.spec.id, PERIOD, raw, ".bin",
                        scope=f"attempt_{self.attempt}", reason=reason)
                    log.append({"event": "business_response", "sequence": 1, "outcome": "finished", "http_status": 200,
                                "business_status": "200", "source": "request_handler", "headers_received": True,
                                "response_complete": True, "finish_confirmed": True})
                    ledger.finish(self.attempt, "failed", http_status=200, reason=reason)
                else:
                    log.append({"event": "business_response", "sequence": 1, "outcome": "unavailable",
                                "http_status": None, "reason": "empty_response", "source": "request_handler",
                                "headers_received": False, "response_complete": False, "finish_confirmed": False,
                                "response_ended": None})
                    ledger.not_sent(self.attempt, reason)
        pages = [{"dataset": self.spec.id, "period": PERIOD, "scope": "", "page": 1, "http_status": 200,
                  "attempt": prefix, "sha256": digest}]
        self.state.write(TRIALS, {self.spec.id: {"status": "review", "reason": reason, "period": PERIOD,
            "approval": PAGE_VIEW_APPROVAL, "max_queries": 10, "proof_id": proof_id, "native": native,
            "queries": {"": {"pages": pages, "total": 2, "expected": 2}}, "dirty": False}})
        (self.state.root / ".jilin_filter_trials.lock").touch()
        return proof_id, scope, pages

    def test_automatic_timeout_preserves_proof_prefix_and_authorizes_only_the_new_page_identity(self):
        proof_id, scope, pages = self.proof_incident(UNKNOWN_REQUEST)
        history = self.offline_history()
        status, stdout, stderr = self.invoke(decision=LIST_TIMEOUT_DECISION, approval=PAGE_VIEW_APPROVAL)
        self.assertEqual((status, stderr), (0, ""))
        entry = json.loads(stdout)["reviewed"]
        self.assertEqual((entry["resume_page"], entry["next_page"], entry["proof_id"], entry["max_queries"]),
                         (True, 2, proof_id, 10))
        self.assertEqual(self.state.read(TRIALS)[self.spec.id]["queries"][""]["pages"], pages)
        self.assertEqual(self.offline_history(), history)
        with closing(Ledger(self.database, read_only=True)) as ledger:
            engine = ProductionEngine(Province.load("jilin"), ACCOUNT, None)
            self.addCleanup(engine.ledger.close)
            dimensions = {"_jilin_filter_proof": proof_id, "_page_size": 1, "_jilin_filter_retry_after": self.attempt}
            identity = TaskIdentity("jilin", ACCOUNT, self.spec.id, {"kind": "day", "label": PERIOD}, dimensions, 2)
            self.assertTrue(ledger.consumed(self.spec.id, PERIOD, scope))
            self.assertTrue(engine._reviewed_scope_retry("collect", self.spec.id, PERIOD, scope, identity))
            self.assertFalse(engine._reviewed_scope_retry("sample", self.spec.id, PERIOD, scope, identity))

    def test_refunded_empty_response_rejects_changed_prefix_then_keeps_verified_page(self):
        proof_id, scope, pages = self.proof_incident("production_site_unavailable")
        original = self.state.root / "jilin_filter_coverage" / "originals" / pages[0]["sha256"]
        raw = original.read_bytes()
        original.write_bytes(b"{}")
        with patch("pmos.production_jilin_filter_coverage.PAGED_OPTION_DATASETS", {self.spec.id}):
            self.assert_refusal("jilin_filter_coverage_original_sha_mismatch", decision=RESUME_REFUNDED_PROOF,
                                approval=PAGE_VIEW_APPROVAL)
            original.write_bytes(raw)
            status, stdout, stderr = self.invoke(decision=RESUME_REFUNDED_PROOF, approval=PAGE_VIEW_APPROVAL)
        self.assertEqual((status, stderr), (0, ""))
        entry = json.loads(stdout)["reviewed"]
        self.assertEqual((entry["next_page"], entry["verified_prefix_pages"], entry["target"]["charged"]), (2, 1, 0))
        with closing(Ledger(self.database, read_only=True)) as ledger:
            self.assertEqual(proof_retry_attempts(ledger, self.spec.id, PERIOD, scope, proof_id), (self.attempt,))

    def test_reviewed_cold_pager_refusal_allows_only_the_exact_unsent_proof_restart(self):
        proof_id, scope, pages = self.proof_incident("production_site_unavailable")
        with patch("pmos.production_jilin_filter_coverage.PAGED_OPTION_DATASETS", {self.spec.id}):
            status, _, stderr = self.invoke(decision=RESUME_REFUNDED_PROOF, approval=PAGE_VIEW_APPROVAL)
        self.assertEqual((status, stderr), (0, ""))
        with closing(Ledger(self.database, clock=lambda: self.time)) as ledger:
            identity = TaskIdentity("jilin", ACCOUNT, self.spec.id, {"kind": "day", "label": PERIOD}, {
                "_jilin_filter_proof": proof_id, "_page_size": 1, "_jilin_filter_retry_after": self.attempt,
            }, 2)
            attempt = ledger.begin("collect", self.spec.id, PERIOD, scope, identity=identity)
            log = ProductionLog(ledger, "cold-pager")
            log.attempt = attempt
            log.append({"event": "business_aborted", "sequence": 1, "method": "POST", "path": LIST_QUERY,
                        "outcome": "not_sent", "reason": DEFAULT_NOT_SENT})
            log.append({"event": PAGE_PERIOD_REASON, "dataset": self.spec.id, "page_number": 2,
                        "observed_period": PERIOD, "wanted_period": PERIOD,
                        "refusal_reason": "jilin_native_page_target_unavailable"})
            ledger.not_sent(attempt, PAGE_PERIOD_REASON)
            log.attempt = self.attempt
            log.append({"event": PAGE_PERIOD_REASON, "dataset": "JL254", "page_number": 90,
                        "observed_period": PERIOD, "wanted_period": PERIOD,
                        "refusal_reason": "jilin_native_pager_state_changed"})
        previous = {**self.state.read(TRIALS)[self.spec.id], "status": "review", "reason": PAGE_PERIOD_REASON}
        with closing(Ledger(self.database, read_only=True)) as ledger, patch(
                "pmos.production_jilin_filter_trial.PAGED_OPTION_DATASETS", {self.spec.id}):
            with self.assertRaisesRegex(ValueError, "jilin_filter_trial_unsent_restart_unverified"):
                _reviewed_unsent_proof_restart(ledger, self.spec, previous, PERIOD, 10, ACCOUNT, self.attempt)
            receipt = _reviewed_unsent_proof_restart(ledger, self.spec, previous, PERIOD, 10, ACCOUNT, attempt)
        self.assertEqual((receipt["attempt"], receipt["refund_attempt"], receipt["verified_prefix_pages"]),
                         (attempt, self.attempt, len(pages)))
        self.assertNotEqual(_trial_id(self.spec, PERIOD, restarted_unsent=attempt), proof_id)

    def test_zero_total_retries_only_the_anomalous_page_without_releasing_original_attempt(self):
        proof_id, scope, pages = self.proof_incident(ZERO_TOTAL_FAILURE)
        archive = tree_sha(self.instance / "quarantine")
        history = self.offline_history()
        with patch("pmos.production_jilin_filter_coverage.PAGED_OPTION_DATASETS", {self.spec.id}):
            result = _resume_refunded_filter_page(self.database, self.instance, Province.load("jilin"), self.state,
                                                  self.attempt, PAGE_VIEW_APPROVAL, lambda: None, zero_total=True)
        entry = result["reviewed"]
        self.assertEqual((entry["next_page"], entry["no_original"], entry["target"]["total"], entry["target"]["charged"]),
                         (2, False, 0, 1))
        self.assertEqual(self.offline_history(), history)
        self.assertEqual(tree_sha(self.instance / "quarantine"), archive)
        self.assertEqual(self.state.read(TRIALS)[self.spec.id]["queries"][""]["pages"], pages)
        with closing(Ledger(self.database, read_only=True)) as ledger:
            self.assertEqual(proof_retry_attempts(ledger, self.spec.id, PERIOD, scope, proof_id), (self.attempt,))

    def test_reviewed_first_page_requeues_once_without_removing_unknown_or_charge(self):
        self.spec.request["path"] = LIST_QUERY
        self.prepare_incomplete(prefix_pages=0, http_status=None)
        block = self.state.blocked()
        self.state.event("blocked", at=block["at"], reason=UNKNOWN_REQUEST)
        self.state.remove("page_cursor")
        self.state.remove("block")
        self.state.write("dataset_holds", {self.spec.id: {"status": "paused", "period": PERIOD,
            "reason": FIRST_PAGE_HOLD, "attempt_id": self.attempt, "block": block,
            "at": block["at"], "approval": PAGE_VIEW_APPROVAL}})
        self.state.event("block_cleared", at=block["at"], reason=UNKNOWN_REQUEST)
        self.state.event("block_acknowledged", at=block["at"], reason=UNKNOWN_REQUEST, approval=PAGE_VIEW_APPROVAL)
        unexpected = self.instance / "original" / self.spec.id / PERIOD / "p0002"
        unexpected.mkdir(parents=True)
        (unexpected / "response.json").write_bytes(b"{}")
        self.assert_refusal("review_attempt_has_original", decision=FIRST_PAGE_DECISION, approval=PAGE_VIEW_APPROVAL)
        (unexpected / "response.json").unlink()
        unexpected.rmdir()
        history = self.offline_history()
        status, stdout, stderr = self.invoke(decision=FIRST_PAGE_DECISION, approval=PAGE_VIEW_APPROVAL)
        self.assertEqual((status, stderr), (0, ""))
        entry = json.loads(stdout)["reviewed"]
        self.assertEqual((entry["next_page"], entry["saved_pages"], entry["incomplete_target"]["charged"]), (1, [], 1))
        self.assertEqual((self.task()["status"], self.task()["reason"]), ("pending", "jilin_day_recollect"))
        self.assertEqual(self.offline_history(), history)
        self.assert_refusal("review_first_page_task_mismatch", decision=FIRST_PAGE_DECISION, approval=PAGE_VIEW_APPROVAL)

    def test_incomplete_day_isolates_exact_cursor_preserving_charge_and_evidence(self):
        self.prepare_incomplete()
        block = (self.state.root / "block.json").read_bytes()
        cursor = (self.state.root / "page_cursor.json").read_bytes()
        archives = {name: tree_sha(self.instance / name) for name in ("original", "responses", "quarantine", "samples", "evidence")}
        history = self.offline_history()
        status, stdout, stderr = self.invoke(decision=ISOLATE_INCOMPLETE)
        self.assertEqual((status, stderr), (0, ""))
        entry = json.loads(stdout)["reviewed"]
        self.assertEqual((entry["attempt"], entry["next_page"], entry["reported_total"], entry["reason"], entry["no_original"]),
                         (self.attempt, 4, 5, INCOMPLETE_ISOLATION, True))
        self.assertEqual((entry["block_sha256"], entry["cursor_sha256"]),
                         (hashlib.sha256(block).hexdigest(), hashlib.sha256(cursor).hexdigest()))
        target = entry["incomplete_target"]
        self.assertEqual(tuple(target[key] for key in ("outcome", "charged", "http_status", "response_complete", "finish_confirmed",
                                                      "sequence", "identity_key")),
                         ("unknown", 1, 200, False, False, 4, self.page_identity(4).key))
        self.assertEqual(entry["saved_pages"], [{**item, "identity_key": self.page_identity(item["page"]).key}
                                               for item in self.saved_pages])
        self.assertEqual((self.task()["status"], self.task()["reason"]), ("failed", INCOMPLETE_ISOLATION))
        self.assertEqual(self.task("2026-01-18")["status"], "pending")
        self.assertIsNone(self.state.read("page_cursor"))
        self.assertEqual((self.state.root / "block.json").read_bytes(), block)
        self.assertEqual(self.offline_history(), history)
        self.assertEqual({name: tree_sha(self.instance / name) for name in archives}, archives)
        with closing(Ledger(self.database, read_only=True, immutable=True)) as ledger:
            receipt = ledger.db.execute("SELECT * FROM jilin_unknown_attempt_reviews").fetchone()
            self.assertEqual((receipt["attempt_id"], receipt["run"], receipt["sequence"], receipt["approval"],
                              json.loads(receipt["entry_json"])), (self.attempt, target["run"], 4, APPROVAL, entry))
        events = [json.loads(line) for line in (self.state.root / "events.jsonl").read_text().splitlines()]
        self.assertEqual(events[-1], {"phase": UNKNOWN_REVIEW_PHASE, "approval": APPROVAL, **entry})
        self.assert_refusal("review_attempt_already_reviewed", decision=ISOLATE_INCOMPLETE)

    def test_incomplete_day_does_not_discard_response_or_unmatched_cursor(self):
        self.prepare_incomplete()
        cursor = self.state.read("page_cursor")
        self.state.write("page_cursor", {**cursor, "records": 500})
        self.assert_refusal("review_incomplete_cursor_mismatch", decision=ISOLATE_INCOMPLETE)
        self.state.write("page_cursor", cursor)
        path = self.instance / "responses" / self.spec.id / PERIOD / f"attempt_{self.attempt}"
        path.mkdir()
        (path / "partial.json").write_bytes(b"synthetic data")
        self.assert_refusal("review_attempt_has_original", decision=ISOLATE_INCOMPLETE)

    def test_incomplete_day_before_headers_requires_matching_deadline_evidence(self):
        self.prepare_incomplete(http_status=None)
        path = self.instance / "evidence/production_requests.jsonl"
        evidence = path.read_bytes()
        for conflict in ({"headers_received": True}, {"stage": "finish"}, {"finish_confirmed": True},
                         {"response_ended": 1}, {"failure": "network"}, {"http_status": 200}):
            with self.subTest(conflict=conflict):
                events = [json.loads(line) for line in evidence.splitlines()]
                events[-1].update(conflict)
                path.write_text("".join(json.dumps(item) + "\n" for item in events), encoding="utf-8")
                self.assert_refusal("review_request_evidence_mismatch", decision=ISOLATE_INCOMPLETE)
        path.write_bytes(evidence)
        history = self.offline_history()
        status, stdout, stderr = self.invoke(decision=ISOLATE_INCOMPLETE)
        self.assertEqual((status, stderr), (0, ""))
        entry = json.loads(stdout)["reviewed"]
        target = entry["incomplete_target"]
        self.assertEqual(tuple(target[key] for key in ("http_status", "stage", "headers_received", "finish_confirmed",
                                                      "response_complete", "outcome", "charged")),
                         (None, "response", False, False, False, "unknown", 1))
        self.assertEqual((self.task()["status"], self.task()["reason"]), ("failed", INCOMPLETE_ISOLATION))
        self.assertIsNone(self.state.read("page_cursor"))
        self.assertEqual(self.offline_history(), history)

    def test_incomplete_day_rejects_success_body_and_wrong_live_block(self):
        self.prepare_incomplete()
        block = self.state.blocked()
        self.state.write("block", {**block, "category": "auth"})
        self.assert_refusal("review_incomplete_block_mismatch", decision=ISOLATE_INCOMPLETE)
        self.state.write("block", block)
        path = self.instance / "evidence/production_requests.jsonl"
        events = [json.loads(line) for line in path.read_text().splitlines()]
        events[-1]["response_complete"] = True
        path.write_text("".join(json.dumps(item) + "\n" for item in events), encoding="utf-8")
        self.assert_refusal("review_request_evidence_mismatch", decision=ISOLATE_INCOMPLETE)

    def test_incomplete_day_refuses_second_unknown_on_the_same_incident_day(self):
        self.prepare_incomplete()
        with closing(Ledger(self.database, clock=lambda: self.time)) as ledger:
            ledger.db.execute("UPDATE attempts SET outcome='unknown',http_status=NULL,reason=? WHERE id=?",
                              (UNKNOWN_REQUEST, self.attempt - 1))
        self.assert_refusal("review_incomplete_same_day_repeated", decision=ISOLATE_INCOMPLETE)

    def test_incomplete_day_fails_if_another_request_is_still_open(self):
        self.prepare_incomplete()
        with closing(Ledger(self.database, clock=lambda: self.time)) as ledger:
            ledger.db.execute("INSERT INTO production_requests VALUES('another-run',1,NULL,?,NULL,1, 'pending', "
                              "'POST','/fixture',NULL,NULL)", (self.time,))
        self.assert_refusal("production_unsettled_requires_review", decision=ISOLATE_INCOMPLETE)
