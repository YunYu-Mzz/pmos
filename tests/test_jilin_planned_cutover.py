"""Exercise the planned cutover with a temporary ledger and a fake service."""
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

from pmos.contracts import TaskIdentity, canonical
from pmos.ledger import Ledger
from pmos.production_accounting import initialize_accounting
from pmos.production_jilin_recollect import SCHEMA as RECOLLECTION_SCHEMA
from pmos.production_jilin_review import RATE_LIMIT_REQUEST, RECOLLECTION_ISOLATION, REVIEW_RECEIPTS
from pmos.production_jilin_unknown_evidence import (HELD_BLOCK, HELD_CURSOR, HELD_DATASET, HELD_INCOMPLETE,
                                                    HELD_PERIOD, HELD_REASON, LIST_QUERY, reviewed_page_view)
from pmos.state import StateStore, now_iso
from tools.jilin_planned_cutover import (Cutover, CutoverError, Host, PAGE_VIEW_APPROVAL, RECOLLECT_ISOLATION,
                                        RECOLLECT_REASON, REVIEWED_PAGE_VIEW, UNKNOWN_DECISION, UNKNOWN_GUARD,
                                        UNKNOWN_ISOLATION, UNKNOWN_REQUEST, active_last_page, canonical_sha256, collecting,
                                        verify_source_branch)


COMMIT = "a" * 40
DAY = ("JL245", "2026-05-28", "")
REVIEW_A = ("JL245", "2026-09-23", "")
REVIEW_B = ("JL299", "2026-10-01", "")
REVIEW_UNKNOWN = ("JL245", "2026-03-27", "")


class FixtureHost(Host):
    def __init__(self, root):
        releases, data = root / "releases", root / "data"
        super().__init__(releases, data, "fixture approval")
        self.old, self.new = releases / "jilin-old", releases / "jilin-new"
        self.old.mkdir(parents=True)
        self.new.mkdir()
        self.link.symlink_to(self.old)
        self.states = StateStore(self.instance / "state")
        self.states.set_control(collect=True, paused=False, stop_all=False)
        self.db = Ledger(self.instance / "ledger.sqlite3")
        initialize_accounting(self.db)
        self.service = {"ActiveState": "active", "SubState": "running", "MainPID": "100", "Result": "success",
                        "ExecMainStartTimestampMonotonic": "1000000"}
        self.service_release = self.old
        self.worker_status("collecting")
        self.calls, self.events, self.reviews = [], [], {}
        self.elapsed = 5.0
        self.advance = self.on_pause = self.on_stop = None
        self.pause_ack = True
        self.reset_unloaded = False
        (self.new / "sample.txt").write_text("fixture release", encoding="utf-8")
        sums = (hashlib.sha256((self.new / "sample.txt").read_bytes()).hexdigest() + "  sample.txt\n").encode()
        (self.new / "SHA256SUMS").write_bytes(sums)
        (self.new / "RELEASE.json").write_text(json.dumps({"province": "jilin", "commit": COMMIT, "file_count": 1,
                                                       "sums_sha256": hashlib.sha256(sums).hexdigest()}), encoding="utf-8")

    def emit(self, event, **fields):
        self.events.append((event, fields))

    def unit(self):
        return dict(self.service)

    def cwd(self, pid):
        assert pid == self.service["MainPID"]
        return self.service_release

    def worker_status(self, name, *, pid=100):
        self.states.write("status", {"phase": name, "pid": pid, "updated_at": now_iso()})

    def systemctl(self, name, **kwargs):
        self.calls.append(("systemctl", name))
        if name == "stop":
            assert self.service["MainPID"] == "0" and self.state("control")["stop_all"]
            self.service.update(ActiveState="inactive", SubState="dead")
        if name == "reset-failed" and self.reset_unloaded:
            return SimpleNamespace(returncode=1, stderr="Unit not loaded.")
        if name == "start":
            assert collecting(self.state("control"))
            self.service.update(ActiveState="active", SubState="running", MainPID="200",
                                ExecMainStartTimestampMonotonic=str(int(self.elapsed * 10**6)))
            self.service_release = self.link.resolve()
        return SimpleNamespace(returncode=0, stderr="")

    def command(self, release, *args):
        name = args[0]
        self.calls.append((release.name, *args))
        if name == "check":
            return {"ok": True}
        if name == "admit-filter-proof":
            assert self.current() == self.old and release == self.new and self.service["MainPID"] != "0"
            return {"datasets": {"JL237": {"mode": "default_union", "sha256": "b" * 64},
                                 "JL245": {"mode": "option_scopes", "sha256": "c" * 64}}}
        if name == "backfill-filter-scopes":
            assert self.system_ready_for_review(release) and args[1:] == ("--datasets", "JL245")
            return {"JL245": {"scopes": 2, "periods": 3, "tasks": 6}}
        if name == "schedule-attachment-preflight":
            assert self.system_ready_for_review(release)
            assert args[1:] == ("--source-sha256", "d" * 64, "--after-attempt", "123")
            return {"dataset": "JL449", "status": "pending", "source_sha256": "d" * 64, "after_attempt": 123,
                    "max_listing_queries": 1, "max_downloads": 0}
        if name == "pause":
            assert release == self.old
            if self.on_pause:
                self.on_pause()
            return self.states.set_control(paused=True)
        if name == "stop-all":
            assert self.state("status")["phase"] == "paused" and self.state("page_cursor") is None
            return self.states.set_control(stop_all=True)
        if name == "resume":
            if release == self.old:
                self.worker_status("collecting")
            return self.states.set_control(collect=True, paused=False, stop_all=False)
        if name == "ack":
            assert release == self.current() and self.service["MainPID"] == "0"
            return {"cleared": self.states.clear_block(args[1])}
        if name == "review-attempt":
            assert self.system_ready_for_review(release)
            attempt = int(args[1])
            case = self.reviews[attempt]
            if args[2:] == ("--decision", "release-unsent-member"):
                self.db._write("INSERT INTO released_attempts VALUES (?,?,?)", (attempt, self.approval, self.elapsed))
                return {"reviewed": {"dataset": case[0], "period": case[1], "scope": case[2], "attempt": attempt,
                                     "page": 1, "decision": "release-unsent-member", "identity_key": "a" * 64,
                                     "no_original": True, "target_not_sent": True}, "task_status": "pending"}
            assert args[2:] == ("--decision", "recollect-day")
            if case == REVIEW_UNKNOWN:
                for statement in RECOLLECTION_SCHEMA:
                    self.db._write(statement)
                entry = self.recovery_review(attempt)
                self.db._write("INSERT INTO jilin_day_recollections VALUES(?,?,?,?,?,?,'pending',NULL)",
                               (attempt, *case, canonical({**entry, "decision": "recollect-day"}).decode(), self.approval))
            self.db._write("UPDATE tasks SET status='pending',reason=? WHERE dataset=? AND period=? AND scope=?",
                           (RECOLLECT_REASON, *case))
            return {"reviewed": {"dataset": case[0], "period": case[1], "scope": case[2], "attempt": attempt,
                                 "decision": "recollect-day"}, "task_status": "pending"}
        raise AssertionError(name)

    def system_ready_for_review(self, release):
        return (release == self.new == self.current() and self.state("control")["stop_all"]
                and self.service["MainPID"] == "0" and self.service["ActiveState"] == "inactive")

    def sleep(self, delay):
        self.elapsed += delay
        control = self.state("control")
        if control["stop_all"]:
            if self.on_stop:
                self.on_stop()
            self.service.update(ActiveState="activating", SubState="auto-restart", MainPID="0")
        elif control["paused"] and self.pause_ack:
            self.worker_status("paused")
        elif not control["paused"] and self.advance:
            self.advance()

    def cursor(self, key, page, total):
        dataset, period, scope = key
        self.db.seed(dataset, [period], scope)
        self.states.write("page_cursor", {"dataset": dataset, "period": period, "scope": scope, "page_size": 200,
                    "page": page, "reported_total": total, "pages": [{"page": 1}], "records": (page - 1) * 200})

    def attempt(self, key, page, outcome, reason=None):
        dataset, period, scope = key
        page_scope = (scope + "." if scope else "") + f"p{page:04d}"
        finished = self.elapsed if outcome != "pending" else None
        return self.db._write("INSERT INTO attempts(kind,dataset,period,scope,started_at,finished_at,outcome,reason) "
                              "VALUES('collect',?,?,?,?,?,?,?)",
                              (dataset, period, page_scope, self.elapsed, finished, outcome, reason)).lastrowid

    def end_period(self, key, result="saved"):
        dataset, period, scope = key
        self.db.settle_task(dataset, period, result, scope=scope)
        self.states.remove("page_cursor")

    def reviewable(self, key, page, reason):
        dataset, period, scope = key
        self.db.seed(dataset, [period], scope)
        self.db.settle_task(dataset, period, "failed", scope=scope, reason="isolated:" + reason)
        attempt = self.attempt(key, page, "not_sent", reason)
        self.reviews[attempt] = key
        return attempt

    def incomplete_review(self, *, blocked=False, persisted=True, completed_review=True, http_status=200):
        dataset, period, scope = REVIEW_UNKNOWN
        self.cursor(REVIEW_UNKNOWN, 4, 1000)
        self.db.settle_task(dataset, period, "failed", scope=scope, reason=UNKNOWN_ISOLATION)
        attempt = self.attempt(REVIEW_UNKNOWN, 4, "unknown", UNKNOWN_REQUEST)
        identity = lambda page: TaskIdentity("jilin", "fixture", dataset, {"kind": "day", "label": period},
                                             {"_page_size": 200}, page=page)
        self.db._write("INSERT INTO attempt_identities VALUES(?,?,?)",
                       (attempt, identity(4).key, canonical(identity(4).document()).decode()))
        start, end = self.elapsed, self.elapsed + 45
        self.db._write("UPDATE attempts SET finished_at=? WHERE id=?", (end, attempt))
        self.db._write("INSERT INTO production_requests VALUES('fixture-run',459,?,?,?,1,'unknown','POST',"
                       "'/fixture/report',?,?)", (attempt, start, end, http_status, UNKNOWN_REQUEST))
        self.db._write("UPDATE production_budget SET used=used+1")
        target = {"run": "fixture-run", "sequence": 459, "attempt": attempt, "identity_key": identity(4).key,
                  "method": "POST", "path": "/fixture/report", "http_status": http_status, "outcome": "unknown",
                  "reason": UNKNOWN_REQUEST, "charged": 1, "started_at": start, "ended_at": end, "request_line": 10,
                  "stop_line": 11, "response_line": 12, "headers_received": http_status is not None,
                  "response_complete": False, "stage": "response" if http_status is None else "finish",
                  "finish_confirmed": False}
        proof = {"outcome": "unknown", "http_status": None, "business_status": None, "reason": UNKNOWN_REQUEST,
                 "started_at": start, "finished_at": end}
        block = self.states.block(UNKNOWN_REQUEST, category="unknown", keepalive_allowed=False)
        entry = {"attempt": attempt, "dataset": dataset, "period": period, "scope": scope, "attempt_scope": "p0004",
                 "identity_key": identity(4).key, "decision": UNKNOWN_DECISION, "reason": UNKNOWN_ISOLATION,
                 "next_page": 4, "page_size": 200, "no_original": True, "reviewed_attempt": proof,
                 "block_sha256": self.raw_state_sha256("block"), "block_canonical_sha256": canonical_sha256(block),
                 "cursor_sha256": self.raw_state_sha256("page_cursor"), "incomplete_target": target,
                 "at": now_iso(),
                 "saved_pages": [{"page": page, "identity_key": identity(page).key, "records": 200, "sha256": "a" * 64}
                                 for page in (1, 2, 3)]}
        if persisted:
            self.db._write("CREATE TABLE jilin_unknown_attempt_reviews(attempt_id INTEGER PRIMARY KEY, run TEXT, "
                           "sequence INTEGER, entry_json TEXT, approval TEXT, UNIQUE(run,sequence))")
            self.write_incomplete_receipt(entry)
        self.states.remove("page_cursor")
        if persisted and completed_review:
            self.states.event("period_incomplete_isolated", approval=self.approval, **entry)
        if not blocked:
            self.states.clear_block(UNKNOWN_REQUEST)
        self.reviews[attempt] = REVIEW_UNKNOWN
        return attempt, entry

    def write_incomplete_receipt(self, entry, *, approval=None):
        self.db._write("INSERT OR REPLACE INTO jilin_unknown_attempt_reviews VALUES(?,?,?,?,?)",
                       (entry["attempt"], "fixture-run", 459, canonical(entry).decode(), approval or self.approval))

    def stopped(self):
        (self.instance / "state" / ".worker.lock").touch(mode=0o600)
        self.service.update(ActiveState="inactive", SubState="dead", MainPID="0")
        self.states.set_control(stop_all=True)


class JilinPlannedCutoverTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.host = FixtureHost(Path(directory.name).resolve())
        self.addCleanup(self.host.db.close)
        branch_check = patch.object(Cutover, "release_branch", return_value="province/jilin-adapt")
        self.branch_check = branch_check.start()
        self.addCleanup(branch_check.stop)
        self.controller = Cutover(self.host, self.host.old, self.host.new,
                                  clock=lambda: self.host.elapsed, sleep=self.host.sleep)

    def test_refusal_before_pause_when_release_is_not_the_branch_tip(self):
        self.branch_check.side_effect = CutoverError("release_not_at_source_branch_tip")
        with self.assertRaisesRegex(CutoverError, "release_not_at_source_branch_tip"):
            self.controller.run(COMMIT, [], 20)
        self.assertEqual(self.host.calls, [])
        self.assertEqual(self.host.current(), self.host.old)

    def test_branch_change_at_the_period_boundary_resumes_old_worker(self):
        self.branch_check.side_effect = ["province/jilin-adapt", CutoverError("release_not_at_source_branch_tip")]
        with self.assertRaisesRegex(CutoverError, "release_not_at_source_branch_tip"):
            self.controller.run(COMMIT, [], 20)
        self.assertEqual(self.host.current(), self.host.old)
        self.assertTrue(collecting(self.host.state("control")))
        self.assertIn((self.host.old.name, "resume"), self.host.calls)

    def test_source_branch_matches_the_installed_release_mode(self):
        profile = self.host.new / "provinces/jilin/province.json"
        profile.parent.mkdir(parents=True)
        for mode, branch in (("production", "province/jilin-adapt"), ("sampling", "province/jilin-sampling")):
            profile.write_text(json.dumps({"release": {"mode": mode}}), encoding="utf-8")
            repo = self.host.old
            with patch("tools.jilin_planned_cutover.subprocess.run") as git:
                git.return_value = SimpleNamespace(stdout=COMMIT + "\n", returncode=0)
                self.assertEqual(verify_source_branch(self.host.new, COMMIT, repo), branch)
                self.assertEqual(git.call_args.args[0][-1], f"refs/heads/{branch}^{{commit}}")
                git.return_value = SimpleNamespace(stdout=("b" * 40) + "\n", returncode=0)
                with self.assertRaisesRegex(CutoverError, "release_not_at_source_branch_tip"):
                    verify_source_branch(self.host.new, COMMIT, repo)

    def test_attachment_preflight_is_queued_before_the_switched_worker_resumes(self):
        host = self.host
        Cutover(host, host.old, host.new, clock=lambda: host.elapsed, sleep=host.sleep).run(
            COMMIT, [], 20, attachment_binding=("d" * 64, 123))
        calls = host.calls
        reserved = (host.new.name, "schedule-attachment-preflight", "--source-sha256", "d" * 64,
                    "--after-attempt", "123")
        self.assertLess(calls.index(reserved), calls.index((host.new.name, "resume")))
        self.assertIn("attachment_binding_preflight_queued", [event for event, _ in host.events])

    def test_wait_for_a_large_period_then_review_both_days_and_start(self):
        host = self.host
        review_a = host.reviewable(REVIEW_A, 6, "production_target_not_sent")
        review_b = host.reviewable(REVIEW_B, 2, "jilin_page_period_requires_review")
        host.reset_unloaded = True
        host.cursor(DAY, 38, 55_555)
        final = None

        def advance():
            nonlocal final
            self.assertNotIn(("jilin-old", "pause"), host.calls)
            host.elapsed += 7200
            host.cursor(DAY, 278, 55_555)
            final = host.attempt(DAY, 278, "pending")

        def finish_last_after_pause():
            self.assertTrue(active_last_page(host.state("page_cursor"), host.queue()[0]))
            host.db._write("UPDATE attempts SET outcome='success' WHERE id=?", (final,))
            host.end_period(DAY)

        host.advance, host.on_pause = advance, finish_last_after_pause
        self.controller.run(COMMIT, [review_a, review_b], None)
        self.assertEqual(host.calls, [("jilin-new", "check"), ("jilin-old", "pause"), ("jilin-old", "stop-all"),
                         ("systemctl", "stop"), ("jilin-new", "review-attempt", str(review_a), "--decision", "recollect-day"),
                         ("jilin-new", "review-attempt", str(review_b), "--decision", "recollect-day"), ("jilin-new", "resume"),
                         ("systemctl", "reset-failed"), ("systemctl", "start")])
        self.assertEqual(host.current(), host.new)
        self.assertEqual(host.settle_status(DAY)[0], "saved")
        self.assertEqual(host.counts()["tasks"], {"saved": 1, "pending": 2})
        self.assertEqual(host.counts()["charged"], 0)
        self.assertEqual(host.events[-1][0], "started")

    def test_cutover_waits_between_option_requests_until_the_trial_settles(self):
        host = self.host
        trial = {"period": "2026-10-01", "status": "pending", "native": "a" * 64, "queries": {}}
        host.states.write("jilin_filter_trials", {"JL232": trial})

        def advance():
            self.assertNotIn(("jilin-old", "pause"), host.calls)
            host.states.write("jilin_filter_trials", {"JL232": {**trial, "status": "completed"}})

        host.advance = advance
        self.controller.run(COMMIT, [], None)
        self.assertIn(("jilin-old", "pause"), host.calls)
        self.assertEqual(host.current(), host.new)

    def test_pause_releases_a_proof_prefetched_during_the_boundary_check(self):
        host = self.host
        trial = {"period": "2026-10-01", "status": "pending", "native": "a" * 64, "queries": {}}

        def prefetch():
            host.on_pause = None
            host.states.write("jilin_filter_trials", {"JL232": trial})

        def finish_after_resume():
            if ("jilin-old", "resume") in host.calls:
                host.states.write("jilin_filter_trials", {"JL232": {**trial, "status": "completed"}})
                host.advance = None

        host.on_pause, host.advance = prefetch, finish_after_resume
        self.controller.run(COMMIT, [], 20)
        events = [event for event, _ in host.events]
        self.assertIn("pause_met_prefetched_filter_trial", events)
        self.assertEqual(host.calls.count(("jilin-old", "pause")), 2)
        self.assertEqual(host.calls.count(("jilin-old", "resume")), 1)
        self.assertEqual(host.current(), host.new)

    def test_unsent_member_review_uses_switched_release_before_worker_starts(self):
        host = self.host
        key = ("JL596", "2026-11-23", "")
        host.db.seed(key[0], [key[1]])
        attempt = host.attempt(key, 1, "failed", "jilin_native_member_scope_missing")
        host.reviews[attempt] = key
        self.controller.run(COMMIT, [], None, unsent_member=attempt)
        self.assertEqual(host.calls[-4:], [
            ("jilin-new", "review-attempt", str(attempt), "--decision", "release-unsent-member"),
            ("jilin-new", "resume"), ("systemctl", "reset-failed"), ("systemctl", "start")])
        self.assertEqual(host.settle_status(key), ("pending", None))
        self.assertEqual([name for name, _ in host.events][-2:], ["unsent_member_reviewed", "started"])

    def test_cutover_admits_both_verdicts_and_only_seeds_backfill_for_scoped_data(self):
        self.controller.run(COMMIT, [], None, admit_filters=("JL237", "JL245"))
        self.assertIn(("jilin-new", "admit-filter-proof", "--datasets", "JL237,JL245"), self.host.calls)
        self.assertEqual(self.host.calls[-4:], [
            ("jilin-new", "backfill-filter-scopes", "--datasets", "JL245"), ("jilin-new", "resume"),
            ("systemctl", "reset-failed"), ("systemctl", "start")])
        self.assertEqual([name for name, _ in self.host.events][-2:], ["filter_scope_backfill_queued", "started"])

    def test_page_started_in_the_pause_window_can_finish_in_the_same_worker(self):
        host = self.host

        def race():
            host.cursor(DAY, 2, 201)
            host.on_pause = None

        host.on_pause = race
        host.advance = lambda: host.end_period(DAY, "empty")
        self.controller.run(COMMIT, [], None)
        self.assertEqual(host.calls[1:5], [("jilin-old", "pause"), ("jilin-old", "resume"), ("jilin-old", "pause"),
                                          ("jilin-old", "stop-all")])
        self.assertEqual(host.settle_status(DAY)[0], "empty")
        self.assertIn(("old_worker_resumed", {"pid": "100"}), host.events)

    def test_pause_timeout_releases_the_pause_and_keeps_running_current_version(self):
        host = self.host
        host.pause_ack = False
        # A stale status from another PID is not a pause acknowledgement.
        host.on_pause = lambda: host.worker_status("paused", pid=101)
        with self.assertRaisesRegex(CutoverError, "pause_ack_timed_out"):
            self.controller.run(COMMIT, [], 1)
        self.assertEqual(host.current(), host.old)
        self.assertTrue(collecting(host.state("control")))
        self.assertEqual(host.calls[-1], ("jilin-old", "resume"))

    def test_unknown_response_while_waiting_prevents_pause_or_switch(self):
        host = self.host
        host.cursor(DAY, 2, 1000)
        host.advance = lambda: host.db._write("INSERT INTO production_requests VALUES('fixture',1,NULL,0,1,1,'unknown',"
                                              "'POST','/fixture',NULL,'unknown')")
        with self.assertRaisesRegex(CutoverError, "unknown_request_or_attempt"):
            self.controller.run(COMMIT, [], None)
        self.assertEqual(host.calls, [("jilin-new", "check")])
        self.assertTrue(collecting(host.state("control")))
        self.assertEqual(host.current(), host.old)

    def test_only_the_exact_reviewed_unknown_can_go_through_a_planned_cutover(self):
        host = self.host
        attempt, _ = host.incomplete_review()
        self.controller.run(COMMIT, [attempt], None)
        self.assertEqual(host.settle_status(REVIEW_UNKNOWN), ("pending", RECOLLECT_REASON))
        self.assertEqual(host.db.db.execute("SELECT outcome FROM attempts WHERE id=?", (attempt,)).fetchone()[0], "unknown")
        self.assertEqual(tuple(host.db.db.execute("SELECT outcome,http_status,charged FROM production_requests").fetchone()),
                         ("unknown", 200, 1))
        self.assertEqual(host.counts()["charged"], 1)
        host.end_period(REVIEW_UNKNOWN)
        host.db._write("UPDATE jilin_day_recollections SET status='completed',finished_at=?", (host.elapsed,))
        self.assertEqual(host.queue(), ([], False))

    def test_tampered_review_does_not_permit_unknown(self):
        host = self.host
        _, entry = host.incomplete_review()
        host.write_incomplete_receipt({**entry, "incomplete_target": {**entry["incomplete_target"], "path": "/wrong"}})
        with self.assertRaisesRegex(CutoverError, UNKNOWN_GUARD):
            self.controller.run(COMMIT, [], None)
        self.assertEqual(host.calls, [("jilin-new", "check")])
        self.assertEqual(host.current(), host.old)

    def test_reviewed_headers_timeout_can_go_through_a_planned_cutover(self):
        host = self.host
        attempt, _ = host.incomplete_review(http_status=None)
        self.controller.run(COMMIT, [attempt], None)
        self.assertEqual(host.settle_status(REVIEW_UNKNOWN), ("pending", RECOLLECT_REASON))
        fact = host.db.db.execute("SELECT outcome,http_status,charged FROM production_requests").fetchone()
        self.assertEqual(tuple(fact), ("unknown", None, 1))

    def test_an_unreviewed_unknown_request_even_on_the_same_attempt_is_not_permitted(self):
        host = self.host
        attempt, _ = host.incomplete_review()
        host.db._write("INSERT INTO production_requests VALUES('fixture-run',460,?,0,1,1,'unknown','POST',"
                       "'/another',200,?)", (attempt, UNKNOWN_REQUEST))
        with self.assertRaisesRegex(CutoverError, UNKNOWN_GUARD):
            self.controller.run(COMMIT, [attempt], None)
        self.assertEqual(host.calls, [("jilin-new", "check")])
        self.assertEqual(host.current(), host.old)

    def test_only_acknowledged_page_view_unknown_is_permitted_to_remain_in_ledger(self):
        host = self.host
        run, sequence, attempt = REVIEWED_PAGE_VIEW
        host.db._write("INSERT INTO attempts(id,kind,dataset,period,scope,started_at,finished_at,outcome,reason) "
                       "VALUES(?,'collect','JL245','2026-11-26','p0001',0,2,'not_sent',?)", (attempt, UNKNOWN_REQUEST))
        host.db._write("INSERT INTO production_requests VALUES(?,?,?,0,1,1,'unknown','POST',"
                       "'/px-gateway/GatewayConfig/recordPageViews',200,?)", (run, sequence, attempt, UNKNOWN_REQUEST))
        events = host.instance / "state" / "events.jsonl"
        ack = {"at": "2026-11-26T00:42:55+08:00", "phase": "block_acknowledged", "reason": UNKNOWN_REQUEST,
               "approval": PAGE_VIEW_APPROVAL}
        release = {"at": "2026-11-26T00:42:56+08:00", "phase": "dataset_released", "dataset": "JL245",
                   "reason": "unsent:" + UNKNOWN_REQUEST, "approval": PAGE_VIEW_APPROVAL}
        events.write_bytes(canonical(ack) + b"\n")
        with self.assertRaisesRegex(CutoverError, UNKNOWN_GUARD):
            host.queue()
        with self.assertRaisesRegex(ValueError, "review_page_view_receipt_mismatch"):
            reviewed_page_view(host.db.db, events)
        events.write_bytes(canonical(ack) + b"\n" + canonical(release) + b"\n")
        self.assertEqual(host.queue(), ([], False))
        self.assertEqual(reviewed_page_view(host.db.db, events), {REVIEWED_PAGE_VIEW})
        host.db._write("UPDATE production_requests SET path='/formal-target' WHERE attempt_id=?", (attempt,))
        with self.assertRaisesRegex(CutoverError, UNKNOWN_GUARD):
            host.queue()

    def test_held_incomplete_requires_exact_hold_cursor_and_approval(self):
        host = self.host
        run, sequence, attempt = HELD_INCOMPLETE
        host.approval = PAGE_VIEW_APPROVAL
        host.db._write("INSERT INTO attempts(id,kind,dataset,period,scope,started_at,finished_at,outcome,reason) "
                       "VALUES(?,'collect',?,?,'p0078',0,2,'unknown',?)", (attempt, HELD_DATASET, HELD_PERIOD, UNKNOWN_REQUEST))
        host.db._write("INSERT INTO production_requests VALUES(?,?,?,0,1,1,'unknown','POST',"
                       "'/px-spottrade-sn-out/spottradeGeneral/queryList',200,?)", (run, sequence, attempt, UNKNOWN_REQUEST))
        cursor = {"dataset": HELD_DATASET, "period": HELD_PERIOD, "scope": "", "page": 78}
        host.states.write(HELD_CURSOR, cursor)
        host.states.write("block_history_last", HELD_BLOCK)
        hold = {"reason": HELD_REASON, "status": "paused", "attempt_id": attempt, "period": HELD_PERIOD,
                "block": HELD_BLOCK, "at": "2026-11-26T01:14:28+08:00",
                "block_sha256": host.raw_state_sha256("block_history_last"),
                "cursor_sha256": host.raw_state_sha256(HELD_CURSOR)}
        host.states.write("dataset_holds", {HELD_DATASET: hold})
        with self.assertRaisesRegex(CutoverError, UNKNOWN_GUARD):
            host.queue()
        host.held_review = attempt
        self.assertEqual(host.queue(), ([], False))
        host.states.write(HELD_CURSOR, {**cursor, "page": 77})
        with self.assertRaisesRegex(CutoverError, "review_held_incomplete_state_mismatch"):
            host.queue()
        host.states.write(HELD_CURSOR, cursor)
        host.db._write("INSERT INTO production_requests VALUES(?,161,?,0,1,1,'unknown','POST','/another',200,?)",
                       (run, attempt, UNKNOWN_REQUEST))
        with self.assertRaisesRegex(CutoverError, UNKNOWN_GUARD):
            host.queue()

    def test_freshly_isolated_recollection_does_not_reinvalidate_its_historical_unknown(self):
        host = self.host
        attempt, _ = host.incomplete_review()
        self.controller.run(COMMIT, [attempt], None)
        host.db.settle_task(*REVIEW_UNKNOWN[:2], "failed", scope=REVIEW_UNKNOWN[2], reason=RECOLLECT_ISOLATION)
        host.db._write("UPDATE jilin_day_recollections SET status='isolated',finished_at=?", (host.elapsed,))
        self.assertEqual(host.queue(), ([], False))
        host.db._write("INSERT INTO production_requests VALUES('unreviewed-run',1,NULL,0,1,1,'unknown','POST',"
                       "'/fixture/report',200,?)", (UNKNOWN_REQUEST,))
        with self.assertRaisesRegex(CutoverError, UNKNOWN_GUARD):
            host.queue()

    def test_reviewed_5030_isolation_keeps_the_original_unknown_review_valid(self):
        host = self.host
        source, _ = host.incomplete_review()
        self.controller.run(COMMIT, [source], None)
        dataset, period, scope = REVIEW_UNKNOWN
        page, size = 7, 200
        attempt = host.attempt(REVIEW_UNKNOWN, page, "failed", RATE_LIMIT_REQUEST)
        identity = TaskIdentity("jilin", "fixture", dataset, {"kind": "day", "label": period},
                                {"_page_size": size}, page=page)
        host.db._write("INSERT INTO attempt_identities VALUES(?,?,?)",
                       (attempt, identity.key, canonical(identity.document()).decode()))
        start = host.elapsed
        host.db._write("INSERT INTO production_requests VALUES('5030-fixture',1,?,?,?,1,'stopped','POST',?,200,?)",
                       (attempt, start, start, LIST_QUERY, RATE_LIMIT_REQUEST))
        plan = host.db.db.execute("SELECT entry_json FROM jilin_day_recollections WHERE source_attempt_id=?", (source,)).fetchone()[0]
        host.db._write(REVIEW_RECEIPTS)
        host.db._write("INSERT INTO jilin_day_recollection_attempts(attempt_id,source_attempt_id,page,identity_key) VALUES(?,?,?,?)",
                       (attempt, source, page, identity.key))
        host.db._write("UPDATE jilin_day_recollections SET status='isolated',finished_at=?", (host.elapsed,))
        host.db.settle_task(dataset, period, "failed", scope=scope, reason=RECOLLECTION_ISOLATION)
        receipt = {"attempt": attempt, "decision": "isolate-recollection-plan", "dataset": dataset, "period": period,
                   "scope": scope, "attempt_scope": f"p{page:04d}", "recollection_source_attempt_id": source,
                   "next_page": page, "page_size": size, "verified_prefix_pages": page - 1, "identity_key": identity.key,
                   "no_original": True, "block_reason": RATE_LIMIT_REQUEST, "reason": RECOLLECTION_ISOLATION,
                   "previous_sha256": None, "plan_sha256": hashlib.sha256(plan.encode()).hexdigest(),
                   "reviewed_attempt": {"outcome": "failed", "reason": RATE_LIMIT_REQUEST, "http_status": None,
                                        "business_status": None, "started_at": start, "finished_at": start},
                   "target": {"run": "5030-fixture", "sequence": 1, "method": "POST", "path": LIST_QUERY, "charged": 1,
                              "outcome": "stopped", "http_status": 200, "reason": RATE_LIMIT_REQUEST, "business_status": "5030",
                              "response_complete": True, "started_at": start, "ended_at": start}}
        with patch("pmos.production_jilin_review.REVIEWED_RECOLLECTION_5030", (attempt, dataset, period, page, source)):
            with self.assertRaisesRegex(CutoverError, UNKNOWN_GUARD):
                host.queue()
            host.db._write("INSERT INTO jilin_attempt_reviews VALUES(?,?,?)", (attempt, json.dumps(receipt), PAGE_VIEW_APPROVAL))
            self.assertEqual(host.queue(), ([], False))
            host.db._write("UPDATE production_requests SET http_status=429 WHERE attempt_id=?", (attempt,))
            with self.assertRaisesRegex(CutoverError, UNKNOWN_GUARD):
                host.queue()

    def test_recover_exact_reviewed_block_without_switching_release(self):
        host = self.host
        attempt, _ = host.incomplete_review(blocked=True)
        host.stopped()
        host.reset_unloaded = True
        self.controller.recover(attempt)
        self.assertEqual(host.calls, [("jilin-old", "ack", UNKNOWN_REQUEST), ("jilin-old", "resume"),
                                      ("systemctl", "reset-failed"), ("systemctl", "start")])
        self.assertIsNone(host.state("block"))
        self.assertEqual(host.current(), host.old)
        self.assertEqual(host.settle_status(REVIEW_UNKNOWN), ("failed", UNKNOWN_ISOLATION))
        self.assertEqual(host.events[-1][0], "reviewed_unknown_recovered")

    def test_recover_after_ack_accepts_the_exact_block_history(self):
        host = self.host
        attempt, _ = host.incomplete_review()
        host.stopped()
        self.controller.recover(attempt)
        self.assertEqual(host.calls, [("jilin-old", "resume"), ("systemctl", "reset-failed"), ("systemctl", "start")])

    def test_recovery_switches_verified_linked_retry_release_before_ack(self):
        host = self.host
        attempt, entry = host.incomplete_review(blocked=True, completed_review=False)
        entry["linked_retry_original"] = {"attempt": attempt - 1}
        host.write_incomplete_receipt(entry)
        host.states.event("period_incomplete_isolated", approval=host.approval, **entry)
        host.stopped()
        with patch("pmos.production_jilin_list_retry.predecessor", return_value=attempt - 1):
            self.controller.recover(attempt, linked_retry_release=COMMIT)
        self.assertEqual(host.current(), host.new)
        self.assertEqual(host.calls, [("jilin-new", "check"), ("jilin-new", "ack", UNKNOWN_REQUEST),
                                      ("jilin-new", "resume"), ("systemctl", "reset-failed"), ("systemctl", "start")])
        self.assertIsNone(host.state("block"))

    def test_recovery_without_a_persisted_review_does_not_ack_or_start(self):
        host = self.host
        attempt, _ = host.incomplete_review(blocked=True, persisted=False)
        host.stopped()
        with self.assertRaisesRegex(CutoverError, UNKNOWN_GUARD):
            self.controller.recover(attempt)
        self.assertEqual(host.calls, [])
        self.assertEqual(host.state("block")["reason"], UNKNOWN_REQUEST)

    def test_recovery_refuses_a_review_committed_before_its_event_was_written(self):
        host = self.host
        attempt, _ = host.incomplete_review(blocked=True, completed_review=False)
        host.stopped()
        with self.assertRaisesRegex(CutoverError, "recovery_isolation_event_mismatch"):
            self.controller.recover(attempt)
        self.assertEqual(host.calls, [])
        self.assertEqual(host.state("block")["reason"], UNKNOWN_REQUEST)

    def test_recovery_refuses_block_content_even_when_reason_matches(self):
        host = self.host
        attempt, _ = host.incomplete_review(blocked=True)
        host.states.write("block", {**host.state("block"), "dataset": "JL299"})
        host.stopped()
        with self.assertRaisesRegex(CutoverError, "recovery_block_mismatch"):
            self.controller.recover(attempt)
        self.assertEqual(host.calls, [])
        self.assertEqual(host.state("block")["dataset"], "JL299")

    def test_recovery_refuses_a_different_approval_or_automatic_restart(self):
        host = self.host
        attempt, entry = host.incomplete_review(blocked=True)
        host.stopped()
        host.write_incomplete_receipt(entry, approval="another approval")
        with self.assertRaisesRegex(CutoverError, "recovery_approval_or_isolation_mismatch"):
            self.controller.recover(attempt)
        host.write_incomplete_receipt(entry)
        host.service.update(ActiveState="activating", SubState="auto-restart")
        with self.assertRaisesRegex(CutoverError, "service_not_stopped_for_reviewed_recovery"):
            self.controller.recover(attempt)
        self.assertEqual(host.calls, [])
        self.assertIsNotNone(host.state("block"))

    def test_worker_restart_while_waiting_refuses_to_touch_the_new_worker(self):
        host = self.host
        host.cursor(DAY, 2, 1000)
        host.advance = lambda: host.service.update(MainPID="101", ExecMainStartTimestampMonotonic="2000000")
        with self.assertRaisesRegex(CutoverError, "worker_changed_while_waiting"):
            self.controller.run(COMMIT, [], None)
        self.assertEqual(host.calls, [("jilin-new", "check")])
        self.assertEqual(host.current(), host.old)

    def test_recheck_after_worker_exit_rejects_unsettled_request(self):
        host = self.host
        host.on_stop = lambda: host.attempt(DAY, 1, "pending")
        with self.assertRaisesRegex(CutoverError, "stopped_worker_did_not_settle"):
            self.controller.run(COMMIT, [], None)
        self.assertTrue(host.state("control")["stop_all"])
        self.assertEqual(host.calls[-1], ("jilin-old", "stop-all"))
        self.assertEqual(host.current(), host.old)

    def test_tampered_release_fails_before_pmos_command(self):
        host = self.host
        (host.new / "sample.txt").write_text("tampered", encoding="utf-8")
        with self.assertRaisesRegex(CutoverError, "release_file_checksum_mismatch"):
            self.controller.run(COMMIT, [], None)
        self.assertEqual(host.calls, [])
        self.assertEqual(host.current(), host.old)

    def test_tamper_while_waiting_releases_the_pause_before_stop_all(self):
        host = self.host
        host.cursor(DAY, 2, 1000)

        def finish_and_alter_release():
            host.end_period(DAY)
            (host.new / "sample.txt").write_text("tampered after initial validation", encoding="utf-8")

        host.advance = finish_and_alter_release
        with self.assertRaisesRegex(CutoverError, "release_file_checksum_mismatch"):
            self.controller.run(COMMIT, [], None)
        self.assertEqual(host.calls, [("jilin-new", "check"), ("jilin-old", "pause"), ("jilin-old", "resume")])
        self.assertTrue(collecting(host.state("control")))
        self.assertEqual(host.current(), host.old)
