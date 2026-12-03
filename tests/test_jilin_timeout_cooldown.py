from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

from pmos.production_jilin_timeout_cooldown import (DAILY_COOLDOWN, HOURLY_COOLDOWN, fleet_check_receipt,
                                                    validate_cooldown)
from pmos.production_jilin_unknown_evidence import LIST_QUERY, PAGE_VIEW_APPROVAL


class JilinTimeoutCooldownTest(unittest.TestCase):
    def setUp(self):
        database = self.enterContext(closing(sqlite3.connect(":memory:")))
        database.execute("CREATE TABLE production_requests (started_at REAL, ended_at REAL, outcome TEXT)")
        self.ledger = SimpleNamespace(db=database, unsettled=lambda: [])
        self.target = {"method": "POST", "path": LIST_QUERY, "stage": "response", "http_status": None,
                       "headers_received": False, "response_complete": False, "ended_at": 10000}
        self.hourly = {"last_hour": 3, "today": 6}

    def review(self, *, counts=None, seconds=HOURLY_COOLDOWN, elapsed=None, status="logged_in", check_offset=1):
        ready = self.target["ended_at"] + seconds
        auth = {"status": status, "started_at": ready + check_offset, "checked_at": ready + check_offset + 1,
                "sha256": "a" * 64}
        now = ready + 3 if elapsed is None else self.target["ended_at"] + elapsed
        return validate_cooldown(self.ledger, self.target, counts or self.hourly, auth, PAGE_VIEW_APPROVAL, now=now)

    def test_enforces_each_cooldown(self):
        with self.assertRaisesRegex(ValueError, "review_timeout_cooldown_active"):
            self.review(elapsed=HOURLY_COOLDOWN - 1)
        with self.assertRaisesRegex(ValueError, "review_timeout_cooldown_active"):
            self.review(counts={"last_hour": 3, "today": 8}, elapsed=DAILY_COOLDOWN - 1)
        self.assertEqual(self.review()["tier"], "hourly")
        daily = self.review(counts={"last_hour": 3, "today": 8}, seconds=DAILY_COOLDOWN)
        self.assertEqual((daily["tier"], daily["day_limit"]), ("daily", 12))

    def test_refuses_a_business_request_during_cooling(self):
        self.ledger.db.execute("INSERT INTO production_requests VALUES (10010,10011,'finished')")
        with self.assertRaisesRegex(ValueError, "review_timeout_cooldown_requests_present"):
            self.review()

    def test_refuses_unverified_or_premature_login(self):
        for status, offset in (("unknown_session", 1), ("logged_in", -1)):
            with self.subTest(status=status, offset=offset), self.assertRaisesRegex(
                    ValueError, "review_timeout_cooldown_not_logged_in"):
                self.review(status=status, check_offset=offset)

    def test_refuses_at_and_above_the_hard_daily_limit(self):
        for count in (12, 13):
            with self.subTest(count=count), self.assertRaisesRegex(ValueError, "review_timeout_cooldown_hard_limit"):
                self.review(counts={"last_hour": 3, "today": count, "day_limit": 12})

    def test_fleet_receipt_requires_a_completed_bound_device_check(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "fleet.log"
            prefix = "[设备：原绑定] 2026-11-28T17:00:00+08:00  jilin  check_only: "
            path.write_text(prefix + "started\n" + prefix + "logged_out\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "review_timeout_cooldown_not_logged_in"):
                fleet_check_receipt(path)
            path.write_text(prefix + "started\n" + prefix + "logged_in  模块\n", encoding="utf-8")
            self.assertEqual(fleet_check_receipt(path)["status"], "logged_in")
