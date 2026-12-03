"""Real-subprocess end-to-end tests for ``pmos <province> collect-triggered`` (P-H1 Batch 4).

Launches real child processes in independent process groups (``start_new_session=True``),
signals the whole process group with ``os.killpg`` just like fleet's handoff coordinator,
and verifies lock/browser ordering, SIGTERM grace & cancellation settling, zero surviving
process-group members, and strict stdout contract compliance.
"""
from __future__ import annotations

import fcntl
import json
import os
import signal
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from pmos.ledger import Ledger
from pmos.periods import today
from pmos.queue_compat import QueueContext, import_shadow

from helpers import TempDir
from test_collect_triggered import parse_contract_stdout, valid_budget_payload, write_budget_file

TODAY = today().isoformat()
VALID_HANDOFF_ID = "ho-20261202T110500-a1b2c3d4"
VALID_APPROVAL = "用户授权监听触发单次采集交接（端到端测试v1）"
TESTS_DIR = Path(__file__).resolve().parent
PMOS_ROOT = TESTS_DIR.parent
RUNNER = TESTS_DIR / "_triggered_e2e_runner.py"


def _wait_file(path: Path, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not path.exists():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for marker file {path}")
        time.sleep(0.02)


def _read_events(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


class CollectTriggeredProcessE2ETests(unittest.TestCase):
    def setUp(self):
        self.tmp = TempDir()
        self.addCleanup(self.tmp.cleanup)
        self.data = self.tmp.path / "pmos_data"
        self.data.mkdir(parents=True)
        self.budget_path = write_budget_file(self.tmp.path / "shared_budget.json", valid_budget_payload())
        self._grant_shanxi_handoff()

    def _grant_shanxi_handoff(self) -> None:
        instance = self.data / "shanxi"
        instance.mkdir(parents=True, exist_ok=True)
        ledger = Ledger(instance / "ledger.sqlite3")
        try:
            with patch("pmos.queue_compat.PROVINCES", {"liaoning", "anhui", "shanxi"}):
                import_shadow(
                    ledger,
                    [],
                    QueueContext("shanxi", "sx-acct"),
                    source_id="queue",
                    snapshot_sha256="a" * 64,
                )
            ledger.grant_handoff({
                "version": 1,
                "province": "shanxi",
                "account_alias": "sx-acct",
                "legacy_owner": {"stopped_evidence": "e2e-fixture"},
                "snapshots": [{"source_id": "queue", "snapshot_sha256": "a" * 64}],
                "scope": ["queryMarketClearingRT", "candidate_df09f44e4a27"],
                "request_budget": 100,
                "code_sha": "e2e",
                "approval": "e2e-fixture",
                "session": {},
                "seeding": "legacy_pending_only",
            })
        finally:
            ledger.close()

    def _lock_path(self) -> Path:
        return self.data / "shanxi" / "state" / ".worker.lock"

    def _ledger_path(self) -> Path:
        return self.data / "shanxi" / "ledger.sqlite3"

    def _assert_pgroup_gone_and_lock_free(self, pgid: int) -> None:
        # Process group must have zero surviving members.
        deadline = time.monotonic() + 2.0
        while True:
            try:
                os.killpg(pgid, 0)
            except ProcessLookupError:
                break
            if time.monotonic() > deadline:
                raise AssertionError(f"process group {pgid} still has live processes")
            time.sleep(0.02)

        # Test process must be able to acquire LOCK_EX | LOCK_NB on .worker.lock.
        lock_path = self._lock_path()
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise AssertionError(".worker.lock is still held after subprocess exited") from exc
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def _assert_stop_before_unlock(self, events: list[dict]) -> None:
        names = [e["event"] for e in events]
        self.assertIn("playwright.stop", names)
        self.assertIn("release_lock", names)
        stop_idx = names.index("playwright.stop")
        rel_idx = names.index("release_lock")
        self.assertLess(stop_idx, rel_idx, f"expected playwright.stop before release_lock, got {events}")
        self.assertTrue(events[stop_idx]["lock_held"], "lock must still be held during playwright.stop()")
        self.assertFalse(events[rel_idx]["lock_held"], "lock must be released after release_lock")

    def _spawn(
        self,
        *,
        dataset: str,
        max_requests: int = 5,
        deadline_seconds: int = 120,
        runner_cfg: dict | None = None,
    ) -> tuple[subprocess.Popen[str], Path]:
        events_file = self.tmp.path / f"events_{time.monotonic_ns()}.jsonl"
        cfg = {"events_file": str(events_file), **(runner_cfg or {})}
        cfg_file = self.tmp.path / f"cfg_{time.monotonic_ns()}.json"
        cfg_file.write_text(json.dumps(cfg), encoding="utf-8")

        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": os.environ.get("HOME", str(self.tmp.path)),
            "PMOS_DATA": str(self.data),
            "PYTHONPATH": str(PMOS_ROOT),
            "PYTHONDONTWRITEBYTECODE": "1",
            "LC_ALL": "C.UTF-8",
        }
        cmd = [
            sys.executable,
            "-B",
            str(RUNNER),
            str(cfg_file),
            "shanxi",
            "collect-triggered",
            "--dataset", dataset,
            "--period", TODAY,
            "--handoff-id", VALID_HANDOFF_ID,
            "--max-requests", str(max_requests),
            "--deadline-seconds", str(deadline_seconds),
            "--shared-budget-file", str(self.budget_path),
            "--approval", VALID_APPROVAL,
        ]
        proc = subprocess.Popen(
            cmd,
            cwd=str(PMOS_ROOT),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        self.addCleanup(self._cleanup_proc, proc)
        return proc, events_file

    @staticmethod
    def _cleanup_proc(proc: subprocess.Popen[str]) -> None:
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        if proc.stdout is not None:
            proc.stdout.close()
        if proc.stderr is not None:
            proc.stderr.close()

    def test_1_normal_collected_end_to_end(self):
        proc, events_file = self._spawn(
            dataset="queryMarketClearingRT",
            runner_cfg={"send_delay_seconds": 0.05},
        )
        stdout, stderr = proc.communicate(timeout=15)
        self.assertEqual(proc.returncode, 0, f"stderr={stderr!r}, stdout={stdout!r}")
        parsed = parse_contract_stdout(stdout, VALID_HANDOFF_ID, proc.returncode)
        self.assertEqual(parsed, {
            "schema": "pmos-collect-triggered/1",
            "handoff_id": VALID_HANDOFF_ID,
            "outcome": "collected",
            "requests_used": 1,
            "items_collected": 1,
        })

        events = _read_events(events_file)
        self._assert_stop_before_unlock(events)
        self._assert_pgroup_gone_and_lock_free(proc.pid)

        ledger = Ledger(self._ledger_path())
        try:
            self.assertEqual(ledger.unsettled(), [])
            row = ledger.task("queryMarketClearingRT", TODAY, "")
            self.assertIsNotNone(row)
            self.assertEqual(row["status"], "saved")
        finally:
            ledger.close()

    def test_2_sigterm_between_requests_exits_within_3s_without_pending(self):
        spacing_ready = self.tmp.path / "spacing.ready"
        proc, events_file = self._spawn(
            dataset="candidate_df09f44e4a27",
            max_requests=5,
            deadline_seconds=120,
            runner_cfg={
                "send_delay_seconds": 0.05,
                "response_interval_seconds": 20.0,
                "spacing_ready_file": str(spacing_ready),
            },
        )
        _wait_file(spacing_ready, timeout=10.0)
        t_sig = time.monotonic()
        os.killpg(proc.pid, signal.SIGTERM)
        stdout, stderr = proc.communicate(timeout=5.0)
        elapsed = time.monotonic() - t_sig

        self.assertLess(elapsed, 3.0, f"expected prompt exit after SIGTERM between requests, took {elapsed:.2f}s")
        parsed = parse_contract_stdout(stdout, VALID_HANDOFF_ID, proc.returncode)
        self.assertEqual(
            (parsed["outcome"], parsed["reason"], parsed["requests_used"], parsed["items_collected"]),
            ("failed", "interrupted", 1, 1),
            f"stderr={stderr!r}",
        )

        events = _read_events(events_file)
        self.assertEqual(sum(1 for e in events if e["event"] == "send_start"), 1, "must not start a second request")
        self._assert_stop_before_unlock(events)
        self._assert_pgroup_gone_and_lock_free(proc.pid)

        ledger = Ledger(self._ledger_path())
        try:
            self.assertEqual(ledger.unsettled(), [])
            attempts = list(ledger.db.execute("SELECT outcome, reason FROM attempts ORDER BY id"))
            self.assertEqual([(a["outcome"], a["reason"]) for a in attempts], [("success", None)])
        finally:
            ledger.close()

    def test_3_sigterm_while_inflight_finishes_within_grace_settles_saved(self):
        inflight_ready = self.tmp.path / "inflight_2s.ready"
        proc, events_file = self._spawn(
            dataset="candidate_df09f44e4a27",
            max_requests=5,
            deadline_seconds=120,
            runner_cfg={
                "send_delay_seconds": 2.0,
                # Grace stays at default 12 seconds.
                "inflight_ready_file": str(inflight_ready),
            },
        )
        _wait_file(inflight_ready, timeout=10.0)
        os.killpg(proc.pid, signal.SIGTERM)
        stdout, stderr = proc.communicate(timeout=10.0)

        parsed = parse_contract_stdout(stdout, VALID_HANDOFF_ID, proc.returncode)
        self.assertEqual(
            (parsed["outcome"], parsed["reason"], parsed["requests_used"], parsed["items_collected"]),
            ("failed", "interrupted", 1, 1),
            f"stderr={stderr!r}",
        )

        events = _read_events(events_file)
        self.assertEqual(sum(1 for e in events if e["event"] == "send_start"), 1)
        self.assertEqual(sum(1 for e in events if e["event"] == "send_done"), 1)
        self._assert_stop_before_unlock(events)
        self._assert_pgroup_gone_and_lock_free(proc.pid)

        ledger = Ledger(self._ledger_path())
        try:
            self.assertEqual(ledger.unsettled(), [])
            attempts = list(ledger.db.execute("SELECT outcome, reason FROM attempts ORDER BY id"))
            self.assertEqual([(a["outcome"], a["reason"]) for a in attempts], [("success", None)])
            saved_rows = list(ledger.db.execute(
                "SELECT status FROM tasks WHERE dataset=? AND period=? AND status='saved'",
                ("candidate_df09f44e4a27", TODAY),
            ))
            self.assertEqual(len(saved_rows), 1)
        finally:
            ledger.close()

    def test_4_sigterm_while_inflight_exceeds_grace_cancels_and_settles_unknown(self):
        inflight_ready = self.tmp.path / "inflight_60s.ready"
        proc, events_file = self._spawn(
            dataset="queryMarketClearingRT",
            max_requests=5,
            deadline_seconds=120,
            runner_cfg={
                "send_delay_seconds": 60.0,
                "grace_seconds": 1.0,
                "inflight_ready_file": str(inflight_ready),
            },
        )
        _wait_file(inflight_ready, timeout=10.0)
        t_sig = time.monotonic()
        os.killpg(proc.pid, signal.SIGTERM)
        stdout, stderr = proc.communicate(timeout=8.0)
        elapsed = time.monotonic() - t_sig

        self.assertGreaterEqual(elapsed, 0.8, f"should wait ~1s grace before cancelling, exited in {elapsed:.2f}s")
        self.assertLess(elapsed, 3.5, f"expected exit within ~1-3s, took {elapsed:.2f}s")
        parsed = parse_contract_stdout(stdout, VALID_HANDOFF_ID, proc.returncode)
        self.assertEqual(
            (parsed["outcome"], parsed["reason"], parsed["requests_used"], parsed["items_collected"]),
            ("failed", "interrupted", 1, 0),
            f"stderr={stderr!r}",
        )

        events = _read_events(events_file)
        self._assert_stop_before_unlock(events)
        self._assert_pgroup_gone_and_lock_free(proc.pid)

        ledger = Ledger(self._ledger_path())
        try:
            self.assertEqual(ledger.unsettled(), [])
            attempts = list(ledger.db.execute("SELECT outcome, reason FROM attempts ORDER BY id"))
            self.assertEqual([(a["outcome"], a["reason"]) for a in attempts], [("unknown", "interrupted")])
        finally:
            ledger.close()

    def test_5_double_sigterm_cancels_immediately_ignoring_12s_grace(self):
        inflight_ready = self.tmp.path / "inflight_double.ready"
        proc, events_file = self._spawn(
            dataset="queryMarketClearingRT",
            max_requests=5,
            deadline_seconds=120,
            runner_cfg={
                "send_delay_seconds": 60.0,
                # Grace stays at default 12 seconds.
                "inflight_ready_file": str(inflight_ready),
            },
        )
        _wait_file(inflight_ready, timeout=10.0)
        os.killpg(proc.pid, signal.SIGTERM)
        time.sleep(0.25)
        self.assertIsNone(proc.poll(), "first SIGTERM must NOT cancel immediately while request is in flight")

        t_second = time.monotonic()
        os.killpg(proc.pid, signal.SIGTERM)
        stdout, stderr = proc.communicate(timeout=6.0)
        elapsed = time.monotonic() - t_second

        self.assertLess(elapsed, 3.0, f"second SIGTERM must cancel immediately, took {elapsed:.2f}s")
        parsed = parse_contract_stdout(stdout, VALID_HANDOFF_ID, proc.returncode)
        self.assertEqual(
            (parsed["outcome"], parsed["reason"], parsed["requests_used"], parsed["items_collected"]),
            ("failed", "interrupted", 1, 0),
            f"stderr={stderr!r}",
        )

        events = _read_events(events_file)
        self._assert_stop_before_unlock(events)
        self._assert_pgroup_gone_and_lock_free(proc.pid)

        ledger = Ledger(self._ledger_path())
        try:
            self.assertEqual(ledger.unsettled(), [])
            attempts = list(ledger.db.execute("SELECT outcome, reason FROM attempts ORDER BY id"))
            self.assertEqual([(a["outcome"], a["reason"]) for a in attempts], [("unknown", "interrupted")])
        finally:
            ledger.close()

    def test_6_lock_held_by_another_real_process_refuses_without_browser(self):
        lock_path = self._lock_path()
        lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        holder_ready = self.tmp.path / "holder.ready"
        holder_script = (
            "import fcntl, os, sys\n"
            "fd = os.open(sys.argv[1], os.O_CREAT | os.O_RDWR, 0o600)\n"
            "fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
            "open(sys.argv[2], 'w', encoding='utf-8').write('held')\n"
            "sys.stdin.read()\n"
        )
        holder = subprocess.Popen(
            [sys.executable, "-c", holder_script, str(lock_path), str(holder_ready)],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            _wait_file(holder_ready, timeout=5.0)
            proc, events_file = self._spawn(dataset="queryMarketClearingRT")
            stdout, stderr = proc.communicate(timeout=15.0)

            parsed = parse_contract_stdout(stdout, VALID_HANDOFF_ID, proc.returncode)
            self.assertEqual(
                (parsed["outcome"], parsed["reason"], parsed["requests_used"], parsed["items_collected"]),
                ("refused", "lock_conflict", 0, 0),
                f"stderr={stderr!r}",
            )
            events = _read_events(events_file)
            self.assertEqual(events, [], f"fake browser must not be called on lock conflict: {events}")

            # Ensure collector's own process group has no survivors.
            with self.assertRaises(ProcessLookupError):
                os.killpg(proc.pid, 0)
        finally:
            if holder.stdin is not None:
                holder.stdin.close()
            holder.wait(timeout=5)

        # Once external holder exits, lock is free and both process groups are gone.
        self._assert_pgroup_gone_and_lock_free(holder.pid)


if __name__ == "__main__":
    unittest.main()
