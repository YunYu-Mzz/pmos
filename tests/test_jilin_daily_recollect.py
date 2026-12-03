"""Daily recollection against a synthetic ledger and service controller."""

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from pmos.production_jilin_recollect import SCHEMA
from pmos.production_jilin_review import RATE_LIMIT_REQUEST, RESUME_RATE_LIMIT_PAGE, REVIEW_RECEIPTS
from tools.jilin_daily_recollect import DailyRecollection, planned
from tools.jilin_planned_cutover import CutoverError, PAGE_VIEW_APPROVAL, collecting
from test_jilin_planned_cutover import DAY, FixtureHost, REVIEW_A, REVIEW_B, REVIEW_UNKNOWN


PERIOD_MISMATCH = "jilin_page_period_requires_review"
TARGET_UNSENT = "production_target_not_sent"


class JilinDailyRecollectionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.host = FixtureHost(Path(directory.name).resolve())
        self.addCleanup(self.host.db.close)
        self.host.new = self.host.old
        self.batch = DailyRecollection(self.host, self.host.old, self.host.old,
                                       clock=lambda: self.host.elapsed, sleep=self.host.sleep)

    def isolate(self, key, reason=PERIOD_MISMATCH, *, page=2):
        host = self.host
        attempt = host.reviewable(key, page, reason)
        host.db._write("INSERT INTO attempt_identities VALUES (?,?, '{}')", (attempt, f"{attempt:064x}"))
        return attempt

    def test_only_fresh_unsent_continuations_in_bounded_selection(self):
        host = self.host
        a = self.isolate(REVIEW_A, TARGET_UNSENT)
        b = self.isolate(REVIEW_B)
        stale = ("JL254", "2026-09-21", "")
        self.isolate(stale)
        host.attempt(stale, 2, "unknown")
        consumed = ("JL254", "2026-09-22", "")
        host.attempt(consumed, 2, "success")
        self.isolate(consumed)
        self.isolate(("JL254", "2026-09-24", ""), page=1)
        self.isolate(("JL254", "2026-09", ""))
        self.isolate(("JL254", "2026-09-25", ""), "consumed_identity_requires_review")
        held = ("JL290", "2026-09-23", "")
        self.isolate(held)
        host.states.write("dataset_holds", {held[0]: {"status": "paused"}})
        before = host.counts()
        expected = [(a, (REVIEW_A, "isolated:" + TARGET_UNSENT)), (b, (REVIEW_B, "isolated:" + PERIOD_MISMATCH))]
        self.assertEqual(planned(host, 8), expected)
        self.assertEqual(planned(host, 1), expected[:1])
        for statement in SCHEMA:
            host.db._write(statement)
        host.db._write("INSERT INTO jilin_day_recollections VALUES (?,?,?,?,?,?,'isolated',?)",
                       (b, *REVIEW_B, "{}", host.approval, host.elapsed))
        self.assertEqual(planned(host, 8), expected[:1])
        self.assertEqual(before, host.counts())

    def test_incomplete_response_requires_its_explicit_isolation_receipt(self):
        host = self.host
        attempt, entry = host.incomplete_review()
        self.assertEqual(planned(host, 8), [(attempt, (REVIEW_UNKNOWN, entry["reason"]))])
        host.db._write("DELETE FROM jilin_unknown_attempt_reviews WHERE attempt_id=?", (attempt,))
        self.assertEqual(planned(host, 8), [])

    def test_refunded_network_failure_requires_an_approved_reason_and_later_unsent_isolation(self):
        host = self.host
        prior = host.attempt(REVIEW_B, 2, "not_sent", "production_site_unavailable")
        host.db._write("INSERT INTO production_requests VALUES('fixture',1,?,?,?,0,'unavailable','POST',"
                       "'/fixture/report',NULL,'empty_response')", (prior, host.elapsed, host.elapsed))
        self.assertEqual(planned(host, 8), [])
        isolated = self.isolate(REVIEW_B)
        expected = [(isolated, (REVIEW_B, "isolated:" + PERIOD_MISMATCH))]
        self.assertEqual(planned(host, 8), expected)
        host.db._write("UPDATE production_requests SET reason='connection_closed'")
        self.assertEqual(planned(host, 8), expected)
        host.db._write("UPDATE production_requests SET http_status=200")
        self.assertEqual(planned(host, 8), [])
        host.db._write("UPDATE production_requests SET http_status=NULL,reason='ssl_protocol_error'")
        self.assertEqual(planned(host, 8), [])

    def test_only_the_exact_released_rate_limit_request_can_precede_an_isolation(self):
        host = self.host
        prior = host.attempt(REVIEW_B, 2, "failed", RATE_LIMIT_REQUEST)
        isolated = self.isolate(REVIEW_B)
        identity = f"{isolated:064x}"
        host.db._write("INSERT INTO attempt_identities VALUES (?,?, '{}')", (prior, identity))
        host.db._write("INSERT INTO production_requests VALUES('fixture',1,?,?,?,1,'stopped','POST',"
                       "'/fixture/report',200,?)", (prior, host.elapsed, host.elapsed, RATE_LIMIT_REQUEST))
        host.db._write("INSERT INTO released_attempts VALUES(?,?,?)", (prior, PAGE_VIEW_APPROVAL, host.elapsed))
        host.db._write(REVIEW_RECEIPTS)
        self.assertEqual(planned(host, 5), [])
        receipt = {"attempt": prior, "dataset": REVIEW_B[0], "period": REVIEW_B[1], "scope": "",
                   "attempt_scope": "p0002", "page": 2, "identity_key": identity, "no_original": True,
                   "decision": RESUME_RATE_LIMIT_PAGE, "reason": RATE_LIMIT_REQUEST, "verified_prefix_pages": 1,
                   "target": {"run": "fixture", "sequence": 1, "method": "POST", "path": "/fixture/report",
                              "started_at": host.elapsed, "ended_at": host.elapsed}}
        host.db._write("INSERT INTO jilin_attempt_reviews VALUES(?,?,?)", (prior, json.dumps(receipt), PAGE_VIEW_APPROVAL))
        self.assertEqual(planned(host, 5), [(isolated, (REVIEW_B, "isolated:" + PERIOD_MISMATCH))])
        wrong_receipt = {**receipt, "target": {**receipt["target"], "sequence": 2}}
        host.db._write("UPDATE jilin_attempt_reviews SET entry_json=?", (json.dumps(wrong_receipt),))
        self.assertEqual(planned(host, 5), [])
        host.db._write("UPDATE jilin_attempt_reviews SET entry_json=?", (json.dumps(receipt),))
        host.db._write("INSERT INTO production_requests VALUES('fixture',2,?,?,?,1,'stopped','POST',"
                       "'/fixture/report',200,?)", (prior, host.elapsed, host.elapsed, RATE_LIMIT_REQUEST))
        self.assertEqual(planned(host, 5), [])

    def test_batch_limit_caps_even_an_old_eight_day_invocation(self):
        selected = [self.isolate(("JL254", f"2026-08-{day:02d}", "")) for day in range(1, 8)]
        self.assertEqual([attempt for attempt, _ in planned(self.host, 8)], selected[:5])

    def test_reopened_days_share_batch_limit_and_only_approved_plans_are_selected(self):
        from unittest.mock import patch

        host = self.host
        keys = [("JL254", f"2026-07-{day:02d}", "") for day in (26, 27, 28)]
        sources = [self.isolate(key) for key in keys]
        ordinary = [self.isolate(("JL254", f"2026-08-{day:02d}", "")) for day in range(1, 8)]
        for statement in SCHEMA:
            host.db._write(statement)
        for source, key in zip(sources, keys):
            host.db._write("INSERT INTO jilin_day_recollections VALUES(?,?,?,?,?,?,'isolated',?)",
                           (source, *key, "{}", PAGE_VIEW_APPROVAL, host.elapsed))
        with patch("tools.jilin_daily_recollect.APPROVED_REOPENS", dict(zip(sources[:2], keys[:2]))):
            self.assertEqual([attempt for attempt, _ in planned(host, 8)], sources[:2] + ordinary[:3])
            self.assertEqual([attempt for attempt, _ in planned(host, 8, include_reopens=False)], ordinary[:5])
            self.assertEqual([attempt for attempt, _ in planned(host, 1)], sources[:1])
            with patch.object(self.batch, "review") as review:
                host.cursor(DAY, 2, 800)
                host.advance = lambda: host.end_period(DAY)
                self.assertTrue(self.batch.run(planned(host, 8), 10))
                self.assertEqual([call.kwargs["reopen"] for call in review.call_args_list], [True, True, False, False, False])

    def test_reopen_window_uses_beijing_time(self):
        from datetime import datetime

        from tools.jilin_daily_recollect import reopen_window_open

        self.assertFalse(reopen_window_open(datetime.fromisoformat("2026-11-27T01:14:59+00:00")))
        self.assertTrue(reopen_window_open(datetime.fromisoformat("2026-11-27T01:15:00+00:00")))
        self.assertFalse(reopen_window_open(datetime.fromisoformat("2026-11-27T01:45:00+00:00")))

    def test_active_proof_or_province_block_prevents_stopping_worker(self):
        host = self.host
        self.isolate(REVIEW_B)
        host.states.write("jilin_filter_trials", {"JL254": {"status": "pending", "period": DAY[1], "dirty": True}})
        with self.assertRaisesRegex(CutoverError, "filter_proof_in_progress"):
            self.batch.run(planned(host, 5), 10)
        host.states.remove("jilin_filter_trials")
        host.states.write("block", {"reason": "observation_business_unauthenticated"})
        with self.assertRaisesRegex(CutoverError, "province_block_present"):
            self.batch.run(planned(host, 5), 10)
        self.assertEqual(host.calls, [])

    def test_running_day_finishes_before_formal_review_and_same_release_resumes(self):
        host = self.host
        attempt = self.isolate(REVIEW_B)
        host.cursor(DAY, 2, 800)
        host.advance = lambda: host.end_period(DAY)
        before = host.counts()
        self.assertTrue(self.batch.run(planned(host, 8), 10))
        self.assertEqual(host.calls, [
            ("jilin-old", "pause"), ("jilin-old", "stop-all"), ("systemctl", "stop"),
            ("jilin-old", "review-attempt", str(attempt), "--decision", "recollect-day"),
            ("jilin-old", "resume"), ("systemctl", "reset-failed"), ("systemctl", "start"),
        ])
        self.assertEqual(host.old, host.current())
        self.assertEqual(planned(host, 8), [])
        self.assertTrue(collecting(host.state("control")))
        for key in ("attempts", "request_rows", "charged"):
            self.assertEqual(before[key], host.counts()[key])

    def test_known_evidence_refusal_resumes_original_worker_release(self):
        host = self.host
        self.isolate(REVIEW_B)
        with patch.object(self.batch, "review", side_effect=CutoverError(
                "pmos_review-attempt_failed:review_period_originals_mismatch")):
            self.assertFalse(self.batch.run(planned(host, 8), 10))
        self.assertTrue(collecting(host.state("control")))
        self.assertEqual(host.service["ActiveState"], "active")
        self.assertEqual(host.events[-1][1]["refused"][0]["period"], REVIEW_B[1])

    def test_unsettled_review_outcome_does_not_restart(self):
        host = self.host
        self.isolate(REVIEW_B)
        with patch.object(self.batch, "review", side_effect=CutoverError("pmos_review-attempt_failed")):
            with self.assertRaisesRegex(CutoverError, "pmos_review-attempt_failed"):
                self.batch.run(planned(host, 8), 10)
        self.assertTrue(host.state("control")["stop_all"])
        self.assertEqual(host.service["ActiveState"], "inactive")
