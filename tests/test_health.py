"""Acceptance evidence for fleet's read-only PMOS command (no real instance)."""
import builtins
import contextlib
import hashlib
import io
import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from pmos import cli, monitor
from pmos.health import health

NOW = 1_800_000_000
CODE = Path(__file__).resolve().parents[1]


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="seconds")


def fingerprint(root):
    sidecars = {root / "ledger.sqlite3-shm", root / "ledger.sqlite3-wal"}
    result = {}
    for f in root.rglob("*"):
        info = f.lstat()
        if stat.S_ISREG(info.st_mode):
            if f in sidecars:
                continue
            payload = hashlib.sha256(f.read_bytes()).hexdigest()
        else:
            payload = os.readlink(f) if stat.S_ISLNK(info.st_mode) else None
        result[str(f.relative_to(root))] = (info.st_mode, info.st_mtime_ns, payload)
    return result


class Health(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.instance = self.root / "liaoning"
        self.state = self.instance / "state"
        self.state.mkdir(parents=True)
        self.path = self.instance / "ledger.sqlite3"
        self.write("status", {"phase": "collecting", "updated_at": iso(NOW-600), "pid": 31})
        self.write("control", {"collect": True, "paused": False, "stop_all": False})

    def write(self, name, data):
        (self.state / (name + ".json")).write_text(json.dumps(data), encoding="utf-8")

    def ledger(self, wal=False):
        db = sqlite3.connect(self.path)
        if wal:
            db.execute("PRAGMA journal_mode=WAL")
        db.executescript("CREATE TABLE tasks(status TEXT); INSERT INTO tasks VALUES('pending'),('pending'),('saved');"
                         "CREATE TABLE attempts(kind TEXT,outcome TEXT,started_at REAL,finished_at REAL)")
        db.executemany("INSERT INTO attempts VALUES(?,?,?,?)", [
            ("collect", "success", NOW-86410, NOW-86405),
            ("collect", "empty", NOW-3700, NOW-3660), ("sample", "success", NOW-2500, NOW-2490),
            ("keepalive", "success", NOW-23, NOW-22), ("collect", "pending", NOW-4, None),
            ("sample", "unknown", NOW-3, NOW-1)])
        db.commit()
        return db

    def run_cli(self, *args):
        with patch.dict(os.environ, PMOS_DATA=str(self.root)), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(["liaoning", "health", *args]), 0)
        return json.loads(out.getvalue())

    def test_no_file_mtime_or_sha_changes_and_no_original_or_private_open(self):
        self.ledger().close()
        (self.instance / "original").mkdir()
        (self.instance / "original/manifest.jsonl").write_bytes(b"not a JSON manifest\n")
        (self.instance / "browser.json").write_bytes(b"not a browser configuration\n")
        before = fingerprint(self.instance)
        def guard(real):
            def checked(file, *args, **kwargs):
                if isinstance(file, (str, os.PathLike)):
                    path = Path(file)
                    if (self.instance / "original") in (path, *path.parents) or path == self.instance / "browser.json":
                        self.fail("forbidden read")
                return real(file, *args, **kwargs)
            return checked
        with patch("builtins.open", guard(builtins.open)), patch("io.open", guard(io.open)):
            result = self.run_cli("--unit-state", "active")
        self.assertEqual(result["schema"], "pmos-health/1")
        self.assertEqual(result["worker_pid"], 31)
        self.assertEqual(fingerprint(self.instance), before)

    def test_active_wal_commits_visible_without_changes_except_sqlite_sidecars(self):
        db = self.ledger(wal=True)
        self.addCleanup(db.close)
        before = fingerprint(self.instance)
        # Probe and writer have separate SQLite lock tables, as they do in production.
        result = subprocess.run([sys.executable, "-B", "-m", "pmos", "liaoning", "health", "--unit-state", "active"],
                                cwd=CODE, env={**os.environ, "PMOS_DATA": str(self.root)},
                                capture_output=True, check=True, timeout=10)
        data = json.loads(result.stdout)
        self.assertEqual((data["attempts_unknown"], data["attempts_pending"]), (1, 1))
        self.assertIsInstance(data["conditions"], dict)
        self.assertEqual(fingerprint(self.instance), before)

    def test_committed_wal_without_shm_is_read_and_only_sqlite_sidecars_excluded(self):
        self.ledger(wal=True).close()
        # A dead writer leaves a real committed frame that is absent from the main file.
        script = ("import os, sqlite3, sys; db=sqlite3.connect(sys.argv[1]);"
                  "db.execute('PRAGMA wal_autocheckpoint=0'); db.execute('INSERT INTO tasks VALUES(?)', ('pending',));"
                  "db.commit(); os._exit(0)")
        subprocess.run([sys.executable, "-B", "-c", script, str(self.path)], check=True, timeout=5)
        (self.instance / "ledger.sqlite3-shm").unlink()
        self.assertGreater((self.instance / "ledger.sqlite3-wal").stat().st_size, 0)
        # Similar names anywhere else remain ordinary files, including under state/.
        (self.state / "ledger.sqlite3-wal").write_bytes(b"fixture")
        (self.instance / "another-shm").write_bytes(b"fixture")
        before = fingerprint(self.instance)
        self.assertIn("state/ledger.sqlite3-wal", before)
        self.assertIn("another-shm", before)
        self.assertEqual(self.run_cli("--unit-state", "active")["tasks"]["pending"], 3)
        self.assertEqual(fingerprint(self.instance), before)

    def test_missing_instance_exit_zero_and_no_directory_created(self):
        self.instance.rename(self.root / "elsewhere")
        data = self.run_cli("--unit-state", "active")
        self.assertFalse(data["instance_exists"])
        self.assertFalse(self.instance.exists())
        for key in ("phase", "conditions", "tasks", "last_keepalive_at", "disk_free_bytes", "block"):
            self.assertIsNone(data[key])
            self.assertIn(key, data["unavailable"])

    def test_missing_table_exit_zero_and_independent_metrics_survive(self):
        with contextlib.closing(sqlite3.connect(self.path)) as db:
            db.execute("CREATE TABLE tasks(status TEXT)")
        data = self.run_cli("--unit-state", "active")
        self.assertEqual(data["tasks"], {})
        for key in ("attempts_pending", "last_answer_at", "conditions"):
            self.assertIsNone(data[key])
            self.assertIn(key, data["unavailable"])

    def test_missing_columns_exit_zero_and_independent_metrics_survive(self):
        with contextlib.closing(sqlite3.connect(self.path)) as db:
            db.executescript("CREATE TABLE attempts(outcome TEXT); INSERT INTO attempts VALUES('unknown');"
                             "CREATE TABLE tasks(dataset TEXT)")
        data = self.run_cli()
        self.assertEqual(data["attempts_unknown"], 1)
        self.assertEqual(data["attempts_pending"], 0)
        for key in ("last_answer_at", "last_watch_at", "requests_last_hour", "tasks"):
            self.assertIsNone(data[key])
            self.assertIn(key, data["unavailable"])
        self.assertIsNone(data["conditions"])

    def test_aggregates_and_conditions_match_monitor(self):
        self.ledger().close()
        self.write("dataset_holds", {"daily": {"reason": "daily_error", "at": iso(NOW-71)}})
        for unit in ("active", "inactive"):
            data = health(self.instance, "liaoning", unit, now=NOW)
            self.assertEqual(data["conditions"], monitor.conditions(self.instance, unit, NOW))
        self.assertEqual((data["last_answer_at"], data["last_keepalive_at"]), (iso(NOW-2490), iso(NOW-22)))
        self.assertEqual((data["answers_last_24h"], data["requests_last_hour"]), (2, 3))
        self.assertEqual(data["tasks"], {"pending": 2, "saved": 1})
        self.assertEqual(data["control"], {"collect": True, "paused": False, "stop_all": False})

    def test_publication_watch_expects_a_heartbeat_but_no_business_answer(self):
        with contextlib.closing(self.ledger()) as db:
            for outcome, age, last_age in (("success", 10, 10), ("empty", 5, 5), ("failed", 4, 5),
                                            ("unknown", 3, 5), ("pending", 2, 5)):
                db.execute("INSERT INTO attempts VALUES('watch',?,?,?)", (outcome, NOW-11, NOW-age))
                db.commit()
                sample = health(self.instance, "liaoning", "active", now=NOW)
                self.assertEqual(sample["last_watch_at"], iso(NOW - last_age))
                self.assertEqual(sample["last_answer_at"], iso(NOW-2490))
                self.assertEqual((sample["answers_last_24h"], sample["requests_last_hour"]), (2, 3))
        for phase, expected in (("publication_watching_v2", set()), ("waiting_templates", {"stalled"})):
            for age in (0, 600):
                with self.subTest(phase=phase, heartbeat_age=age):
                    self.write("status", {"phase": phase, "updated_at": iso(NOW - age), "pid": 31})
                    found = health(self.instance, "liaoning", "active", now=NOW)["conditions"]
                    self.assertEqual(set(found), expected | ({"worker_hung"} if age else set()))

    def test_monitor_wrapper_and_pure_rules_receive_equivalent_inputs(self):
        self.ledger().close()
        holds = {"a": {"reason": "review", "at": iso(NOW-90)}}
        options = {"b": {"new": ["fixture"], "count": 1, "period": "2026-11-06"}}
        self.write("dataset_holds", holds)
        self.write("new_options", options)
        for unit in ("active", "inactive"):
            from_files = monitor.conditions(self.instance, unit, NOW)
            pure = monitor.conditions_from_snapshot(
                {"collect": True, "paused": False, "stop_all": False},
                {"phase": "collecting", "updated_at": iso(NOW-600), "pid": 31},
                None, holds, options, NOW-2490, unit, NOW)
            self.assertEqual(pure, from_files)
            self.assertIn("fixture", from_files["new_options:b"])

    def test_only_whitelisted_fields_and_no_option_values_even_in_conditions(self):
        sentinel = "SIMULATED PAGE VALUE"
        self.write("new_options", {"daily": {"period": "2026-11-06", "count": 1, "new": [sentinel]}})
        self.write("block", {"reason": "auth", "category": "auth", "at": iso(NOW), "keepalive_allowed": False,
                             "http_status": 401, "dataset": "daily", "extra": sentinel})
        data = self.run_cli("--unit-state", "inactive")
        self.assertNotIn(sentinel, json.dumps(data))
        self.assertEqual(data["new_options"], [{"dataset": "daily", "count": 1, "period": "2026-11-06"}])
        self.assertEqual(set(data["conditions"]), {"worker_down", "blocked", "new_options:daily"})

    def test_symlink_to_private_file_is_not_followed(self):
        other = self.root / "forbidden"
        other.write_text('{"reason":"untrusted"}')
        (self.state / "block.json").symlink_to(other)
        data = self.run_cli("--unit-state", "active")
        self.assertIsNone(data["block"])
        self.assertIn("block", data["unavailable"])
        self.assertIsNone(data["conditions"])

    def test_instance_directory_symlink_allows_a_mount_but_not_other_tenants(self):
        self.ledger().close()
        mount = self.root / "mounted-instance"
        self.instance.rename(mount)
        self.instance.symlink_to(mount, target_is_directory=True)
        self.assertEqual(self.run_cli()["attempts_unknown"], 1)
        self.instance.unlink()
        for denied in ("jibei", "reporting-private", "browser-profile"):
            dest = self.root / denied
            mount.rename(dest)
            self.instance.symlink_to(dest, target_is_directory=True)
            with patch("pmos.health._ledger", side_effect=AssertionError("forbidden ledger read")):
                data = self.run_cli()
            self.assertFalse(data["instance_exists"])
            self.assertIsNone(data["control"])
            self.instance.unlink()
            dest.rename(mount)

    def test_normal_instance_allows_operator_named_parent_directory(self):
        self.ledger().close()
        parent = self.root / "shared-config-shanxi-private"
        parent.mkdir()
        target = parent / "liaoning"
        self.instance.rename(target)
        self.assertEqual(health(target, "liaoning")["attempts_unknown"], 1)

    def test_symlink_sqlite_sidecar_is_not_an_allowed_write(self):
        self.ledger().close()
        forbidden = self.root / "untouched"
        forbidden.write_bytes(b"fixture")
        (self.instance / "ledger.sqlite3-shm").symlink_to(forbidden)
        with patch("pmos.health.sqlite3.connect", side_effect=AssertionError("unsafe ledger open")):
            result = self.run_cli()
        self.assertIsNone(result["tasks"])
        self.assertIn("tasks", result["unavailable"])
        self.assertEqual(forbidden.read_bytes(), b"fixture")

    def budget_tables(self, db, receipt=None):
        db.executescript("CREATE TABLE owner_handoff(receipt_json TEXT); CREATE TABLE handoff_extensions(added_budget INTEGER)")
        if receipt is not None:
            db.execute("INSERT INTO owner_handoff VALUES(?)", (json.dumps(receipt),))
        db.commit()

    def test_budget_with_handoff_counts_every_kind_except_not_sent_including_null(self):
        with contextlib.closing(self.ledger()) as db:
            self.budget_tables(db, {"request_budget": 100, "approval": "PRIVATE RECEIPT", "account": "PRIVATE ACCOUNT"})
            db.executemany("INSERT INTO attempts VALUES(?,?,?,?)", [("watch", "empty", 1, 2), ("observe", None, 1, None),
                            ("collect", "not_sent", 1, 2), ("keepalive", "local_transition", 1, 2)])
            db.commit()
        before = fingerprint(self.instance)
        data = self.run_cli()
        self.assertEqual((data["request_budget"], data["attempts_used"]), (100, 9))
        self.assertNotIn("PRIVATE", json.dumps(data))
        self.assertEqual(fingerprint(self.instance), before)

    def test_budget_includes_all_extensions_without_reading_approval_or_scope(self):
        with contextlib.closing(self.ledger()) as db:
            self.budget_tables(db, {"request_budget": 5})
            db.executemany("INSERT INTO handoff_extensions VALUES(?)", [(10000,), (85000,)])
            db.commit()
        data = self.run_cli()
        self.assertEqual((data["request_budget"], data["attempts_used"]), (95005, 6))

    def test_no_handoff_is_unavailable_not_a_zero_budget(self):
        with contextlib.closing(self.ledger()) as db:
            self.budget_tables(db)
        data = self.run_cli()
        for key in ("request_budget", "attempts_used"):
            self.assertIsNone(data[key])
            self.assertIn(key, data["unavailable"])
        self.assertEqual(data["attempts_unknown"], 1)

    def test_missing_budget_tables_and_columns_leave_existing_fields_unchanged(self):
        with contextlib.closing(self.ledger()) as db:
            baseline = self.run_cli("--unit-state", "active")
            self.budget_tables(db, {"request_budget": 100})
            data = self.run_cli("--unit-state", "active")
            for key in baseline.keys() - {"request_budget", "attempts_used", "unavailable", "generated_at", "disk_free_bytes"}:
                self.assertEqual(data[key], baseline[key], key)
            db.execute("DROP TABLE handoff_extensions")
            db.commit()
            data = self.run_cli()
            self.assertIsNone(data["request_budget"])
            self.assertIn("request_budget", data["unavailable"])
            self.assertEqual(data["attempts_used"], 6)
            db.execute("DROP TABLE owner_handoff")
            db.execute("CREATE TABLE owner_handoff(other TEXT)")
            db.commit()
            data = self.run_cli()
            self.assertIsNone(data["attempts_used"])
            self.assertIsNone(data["request_budget"])
            self.assertEqual(data["attempts_unknown"], 1)

    def test_invalid_receipt_budget_is_rejected_without_disabling_existing_metrics(self):
        with contextlib.closing(self.ledger()) as db:
            self.budget_tables(db)
            for value in ('not JSON PRIVATE', '{}', '{"request_budget":true}', '{"request_budget":1.5}',
                          '{"request_budget":0}', '{"request_budget":-1}', '{"request_budget":"100"}'):
                with self.subTest(value=value):
                    db.execute("DELETE FROM owner_handoff")
                    db.execute("INSERT INTO owner_handoff VALUES(?)", (value,))
                    db.commit()
                    data = self.run_cli()
                    self.assertIsNone(data["request_budget"])
                    self.assertIsNone(data["attempts_used"])
                    self.assertEqual(data["attempts_pending"], 1)
                    self.assertNotIn("PRIVATE", json.dumps(data))

    def test_invalid_or_overflowing_extension_is_unavailable(self):
        with contextlib.closing(self.ledger()) as db:
            self.budget_tables(db, {"request_budget": 100})
            for value in (-1, 0, "PRIVATE", 1.5, 2**63-1):
                db.execute("DELETE FROM handoff_extensions")
                db.execute("INSERT INTO handoff_extensions VALUES(?)", (value,))
                db.commit()
                data = self.run_cli()
                self.assertIsNone(data["request_budget"])
                self.assertEqual(data["attempts_used"], 6)
