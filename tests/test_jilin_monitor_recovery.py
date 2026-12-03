import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from pmos import jilin_monitor_recovery as recovery


CHECK_LOG = "[设备：原绑定] 2026-11-30T05:00:00+08:00 jilin check_only: started\n[设备：原绑定] 2026-11-30T05:00:01+08:00 jilin check_only: logged_in\n"
UNKNOWN_LOG = "[设备：原绑定] 2026-11-30T05:00:00+08:00 jilin check_only: started\n[设备：原绑定] 2026-11-30T05:00:01+08:00 jilin check_only: unknown_session\n"
BUSY_LOG = "[设备：原绑定] 2026-11-30T05:00:00+08:00 jilin login_lock: lock_busy\n"


class JilinMonitorRecoveryTests(unittest.TestCase):
    def make_pending(self, root):
        package = root / "incoming"
        package.mkdir()
        window = package / "window-050000.log"
        item = "a" * 64 + "-1"
        event = {"at": "2026-11-30T05:00:00+08:00", "event": recovery.PENDING_EVENT,
                 "item": item, "window_log": str(window)}
        window.write_text(json.dumps(event) + "\n", encoding="utf-8")
        (package / "jl103_config_recovery.py").write_text("# fixture\n", encoding="utf-8")
        return package, item

    def test_pending_event_is_bounded_to_recent_unrecovered_window(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            package, item = self.make_pending(root)
            found = recovery.pending_event([root], now=1795986005)
            self.assertEqual(found["item"], item)
            self.assertEqual(found["package_root"], package)
            self.assertIsNone(recovery.pending_event([root], now=1795986605))

    def test_logged_in_path_reviews_acknowledges_and_resumes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            package, item = self.make_pending(root)
            pending = recovery.pending_event([root], now=1795986005)
            calls = [(0, CHECK_LOG), (0, "reviewed\n"), (0, CHECK_LOG), (0, "resumed\n")]
            with patch.object(recovery, "_run", side_effect=calls) as run:
                result = recovery.recover_pending(pending, fleet_bin="fleet", python_bin="python3",
                                                  now=1795986005)
            self.assertEqual(result["status"], "recovered")
            self.assertEqual(run.call_count, 4)
            resume_log = next(package.glob("fleet-check-resume-*.log"))
            self.assertEqual(resume_log.read_text(encoding="utf-8"), CHECK_LOG)
            self.assertEqual(result["item"], item)

    def test_unknown_session_logs_in_before_review(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            package, _ = self.make_pending(root)
            pending = recovery.pending_event([root], now=1795986005)
            calls = [(0, UNKNOWN_LOG), (0, "login: logged_in\n"), (0, CHECK_LOG),
                     (0, "reviewed\n"), (0, CHECK_LOG), (0, "resumed\n")]
            with patch.object(recovery, "_run", side_effect=calls) as run:
                result = recovery.recover_pending(pending, now=1795986005)
            self.assertEqual(result["status"], "recovered")
            self.assertEqual(run.call_count, 6)
            self.assertEqual(run.call_args_list[1].args[0], [
                "fleet", "login", "jilin", "--login-only", "--device", "bound", "--approval", recovery.APPROVAL,
            ])

    def test_unverified_check_also_logs_in_before_review(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            package, _ = self.make_pending(root)
            pending = recovery.pending_event([root], now=1795986005)
            calls = [(1, "check_only: context_unverified\n"), (0, "login: logged_in\n"), (0, CHECK_LOG),
                     (0, "reviewed\n"), (0, CHECK_LOG), (0, "resumed\n")]
            with patch.object(recovery, "_run", side_effect=calls) as run:
                result = recovery.recover_pending(pending, now=1795986005)
            self.assertEqual(result["status"], "recovered")
            self.assertEqual(run.call_count, 6)

    def test_busy_check_leaves_shared_login_lock_alone(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.make_pending(root)
            pending = recovery.pending_event([root], now=1795986005)
            with patch.object(recovery, "_run", return_value=(1, BUSY_LOG)) as run:
                result = recovery.recover_pending(pending, now=1795986005)
            self.assertEqual(result["status"], "login_lock_busy")
            self.assertEqual(run.call_args.args[0], ["fleet", "login", "jilin", "--check-only", "--device", "bound"])
            self.assertEqual(run.call_count, 1)

    def test_post_ack_unverified_check_relogs_and_uses_final_independent_receipt(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            package, _ = self.make_pending(root)
            pending = recovery.pending_event([root], now=1795986005)
            calls = [(0, CHECK_LOG), (0, "reviewed\n"), (1, UNKNOWN_LOG), (0, "login: logged_in\n"),
                     (0, CHECK_LOG), (0, "resumed\n")]
            with patch.object(recovery, "_run", side_effect=calls) as run:
                result = recovery.recover_pending(pending, now=1795986005)
            self.assertEqual(result["status"], "recovered")
            self.assertEqual(run.call_count, 6)
            self.assertEqual(next(package.glob("fleet-check-resume-*.log")).read_text(encoding="utf-8"), CHECK_LOG)

    def test_protection_does_not_relog_or_review(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.make_pending(root)
            pending = recovery.pending_event([root], now=1795986005)
            with patch.object(recovery, "_run", return_value=(1, "check_only: http_429\n")) as run:
                result = recovery.recover_pending(pending, now=1795986005)
            self.assertEqual(result["status"], "login_protected")
            self.assertEqual(run.call_count, 1)

    def test_session_lost_again_after_ack_does_not_attempt_second_login(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.make_pending(root)
            pending = recovery.pending_event([root], now=1795986005)
            calls = [(1, UNKNOWN_LOG), (0, "login: logged_in\n"), (0, CHECK_LOG), (0, "reviewed\n"), (1, UNKNOWN_LOG)]
            with patch.object(recovery, "_run", side_effect=calls) as run:
                result = recovery.recover_pending(pending, now=1795986005)
            self.assertEqual(result["status"], "post_ack_login_unverified")
            self.assertEqual(run.call_count, 5)


if __name__ == "__main__":
    unittest.main()
