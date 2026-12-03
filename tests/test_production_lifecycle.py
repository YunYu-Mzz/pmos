"""Handoff and promotion checks against stopped synthetic sampling instances."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from pmos import production_lifecycle, sampling
from pmos.archive import Archive
from pmos.contracts import TaskIdentity, canonical, period_matches
from pmos.engine import task_identity
from pmos.ledger import Ledger
from pmos.state import now_iso
from sampling_helpers import DECODER, profile
from test_production import ACCOUNT, TRIAL, approve, sample_instance, set_production


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


def tree_sha(root):
    return {path.relative_to(root): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in root.rglob("*")
            if path.is_file() and not path.name.endswith(("-wal", "-shm", "-journal"))}


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.checkout = self.root / "checkout"
        self.province, _ = profile(self.checkout / "pmos", pages=(1,))
        self.instance = sample_instance(self.province, self.root)
        self.legacy = self.root / "old-release" / "datasets"
        self.legacy.mkdir(parents=True)
        self.database = self.instance / "ledger.sqlite3"
        (self.instance / "state").mkdir(parents=True)
        for name in ("observation.lock", "state/.worker.lock"):
            (self.instance / name).touch()
        with closing(Ledger(self.database)) as ledger:
            ledger.db.executescript(sampling.SCHEMA)
        self.archive = Archive(self.instance / "samples", "jilin")
        env = patch.dict(os.environ, PMOS_DATA=str(self.root / "production"))
        env.start()
        self.addCleanup(env.stop)

    def git_checkout(self):
        if not shutil.which("git"):
            self.skipTest("git required to make a synthetic province worktree")
        subprocess.run(["git", "init", "-q", "-b", "province/jilin-test", str(self.checkout)], check=True)

    def record(self, dataset, period, *, empty=False, sidecar=True, spec=None, page=1):
        spec = spec or self.province.datasets()[dataset]
        identity = task_identity("jilin", ACCOUNT, spec, period, page=page)
        with closing(Ledger(self.database)) as ledger:
            attempt = ledger.begin("sample", dataset, period, f"p{page}", identity=identity)
            ledger.finish(attempt, "empty" if empty else "success", http_status=200)
        raw = canonical({"status": 0, "data": {"current": page, "size": 1, "total": 0 if empty else 1,
                                             "records": [] if empty else [{"value": 1}]}})
        archive = self.archive.store(dataset, period, raw, ".json", scope=f"p{page}", page=page,
                                     official_attempt_id=attempt, identity_key=identity.key)
        fields = {"official_attempt_id": attempt, "identity_key": identity.key, "sha256": archive["sha256"]}
        note = {**fields, "event": "sample_ok", "at": now_iso(), "period": period, "page": page,
                "result": "empty" if empty else "saved", "coverage": "selected_page_only"}
        if sidecar:
            write_json(self.instance / f"samples/lifecycle/attempt_{attempt}.json",
                       {**fields, "dataset": dataset, "note": note})
        return note

    def promote(self, **kwargs):
        return production_lifecycle.promote(self.checkout, "jilin", [self.instance], ACCOUNT, decoder=DECODER, **kwargs)

    def test_mixed_periods_promote_and_handoff_verifies_every_archive(self):
        self.git_checkout()
        specs = self.province.datasets()
        specs["outside"].period = {"kind": "month", "start": "2026-01", "end": "today"}
        specs["outside"].save()
        snapshot = self.province.datasets()["fixture"]
        snapshot.id, snapshot.period = "snap", {"kind": "snapshot"}
        snapshot.save(self.province.datasets_dir / "snap.json")
        self.record("fixture", TRIAL)
        self.record("outside", "2026-01")
        self.record("snap", TRIAL, empty=True)
        self.record("snap", "2026-01-20")
        self.record("snap", "2026-01-21")
        preview = self.promote(dry_run=True)
        self.assertEqual(preview["changed"], {"fixture": "sampled", "outside": "sampled", "snap": "verified"})
        self.assertEqual(preview["verified_evidence"], 5)
        self.assertEqual([item["result"] for item in preview["datasets"]["snap"]["evidence"]], ["empty", "saved", "saved"])
        set_production(self.province)
        for name in ("outside", "snap"):
            spec = self.province.datasets()[name]
            spec.status = "enabled"
            spec.save()
        report = approve(self.province, self.root, 3, datasets="fixture,outside,snap",
                         keepalive_dataset="outside", keepalive_period="2026-01")
        self.assertEqual(report["tombstones"], 5)
        self.assertEqual(report["trial_periods"], {"fixture": TRIAL, "outside": "2026-01", "snap": TRIAL})
        with closing(Ledger(self.province.instance() / "ledger.sqlite3")) as ledger:
            observed = [tuple(row) for row in ledger.db.execute("SELECT state,consumed FROM legacy_records ORDER BY legacy_key")]
        self.assertEqual(observed, [("saved", 1), ("saved", 1), ("empty", 1), ("saved", 1), ("saved", 1)])

    def test_entire_handoff_rejects_bad_archive_or_page_size_before_writes(self):
        spec = self.province.datasets()["outside"]
        spec.period = {"kind": "snapshot"}
        spec.save()
        self.record("fixture", TRIAL)
        self.record("outside", TRIAL, empty=True)
        set_production(self.province)
        manifest = self.archive.manifest
        before = manifest.read_bytes()
        records = self.archive.records()
        cases = [(0, "period", "2026-02-30"), (0, "identity_key", "0" * 64), (0, "page", 2),
                 (0, "sha256", "0" * 64), (1, "period", "2026-01-20"), (1, "path", None)]
        for index, field, value in cases:
            with self.subTest(field=field, value=value):
                altered = [{**record} for record in records]
                altered[index][field] = value
                manifest.write_bytes(b"".join(canonical(record) + b"\n" for record in altered))
                with self.assertRaisesRegex(ValueError, "^sampling_handoff_archive_mismatch$"):
                    approve(self.province, self.root, 3)
                self.assertFalse(self.province.instance().exists())
        manifest.write_bytes(before)
        original = self.archive.root / records[0]["path"]
        real_file = original.with_name("actual.json")
        original.rename(real_file)
        original.symlink_to(real_file)
        with self.assertRaisesRegex(ValueError, "^sampling_handoff_archive_mismatch$"):
            approve(self.province, self.root, 3)
        self.assertFalse(self.province.instance().exists())
        original.unlink()
        real_file.rename(original)
        spec = self.province.datasets()["outside"].with_page_size(2)
        spec.save()
        with self.assertRaisesRegex(ValueError, "^sampling_handoff_archive_mismatch$"):
            approve(self.province, self.root, 3)
        self.assertFalse(self.province.instance().exists())

    def test_legacy_sources_and_only_dry_run_preserve_inputs(self):
        self.git_checkout()
        notes = [self.record("fixture", day, sidecar=False) for day in (TRIAL, "2026-01-20")]
        self.record("outside", TRIAL)
        old = self.legacy / "fixture.json"
        write_json(old, {"id": "fixture", "history": notes})
        before = tree_sha(self.root)
        self.assertEqual(self.promote(only=["fixture"], dry_run=True)["verified_evidence"], 1)
        full = self.promote(only=["fixture"], legacy_spec_dirs=[self.legacy], dry_run=True)
        self.assertEqual(full["changed"], {"fixture": "verified"})
        self.assertEqual(full["datasets"]["fixture"]["current_status"], "candidate")
        self.assertEqual(full["datasets"]["outside"]["decision"], "skipped_not_listed")
        self.assertEqual(full["datasets"]["outside"]["evidence"][0]["source"], "sidecar")
        self.assertEqual([row["source"] for row in full["datasets"]["fixture"]["evidence"]], ["legacy_spec_note"] * 2)
        self.assertEqual(full["legacy_spec_files"], {str(old): before[old.relative_to(self.root)]})
        with self.assertRaisesRegex(ValueError, "^lifecycle_enable_outside_only$"):
            self.promote(only=["fixture"], enable=["outside"], legacy_spec_dirs=[self.legacy])
        self.assertEqual(tree_sha(self.root), before)
        outside = self.province.datasets()["outside"].path
        self.assertEqual(self.promote(only=["fixture"], legacy_spec_dirs=[self.legacy])["changed"], {"fixture": "verified"})
        self.assertEqual(hashlib.sha256(outside.read_bytes()).hexdigest(), before[outside.relative_to(self.root)])
        self.assertEqual(tree_sha(self.legacy), {old.relative_to(self.legacy): full["legacy_spec_files"][str(old)]})

    def test_legacy_notes_distinguish_metadata_from_attempt_claims(self):
        self.git_checkout()
        legacy = self.record("fixture", TRIAL, sidecar=False)
        sidecar = self.record("fixture", "2026-01-20")
        unaudited = self.record("fixture", "2026-01-21", sidecar=False)
        metadata = {"at": legacy["at"], "event": "candidate_from_saved_evidence", "new_business_requests": 0}
        null_metadata = {**metadata, "official_attempt_id": None}
        missing_attempt = {key: value for key, value in unaudited.items() if key != "official_attempt_id"}
        other_event = {**unaudited, "event": "offline_replay"}
        mismatch = "lifecycle_evidence_mismatch"
        unmatched = "lifecycle_legacy_note_unmatched"
        cases = [
            ("formal legacy note and sidecar", [legacy], None, None),
            ("ordinary note without attempt", [metadata, legacy], None, None),
            ("ordinary note with null attempt", [null_metadata, legacy], None, None),
            ("ordinary null cannot count as a second proven period", [null_metadata], None,
             "lifecycle_enable_requires_two_proven_periods:fixture"),
            *((f"sample_ok with attempt {bad!r}", [legacy, {**unaudited, "official_attempt_id": bad}], None, mismatch)
              for bad in (None, False, 0, -1, "1")),
            ("sample_ok without attempt", [legacy, missing_attempt], None, mismatch),
            ("other event with matching attempt", [legacy, other_event], None, mismatch),
            ("other event with false attempt", [legacy, {**other_event, "official_attempt_id": False}], None, mismatch),
            ("other event with unmatched attempt", [legacy], {**other_event, "official_attempt_id": 99}, unmatched),
            ("unmatched sample_ok outside only", [legacy], {**unaudited, "official_attempt_id": 99}, unmatched),
        ]
        outside = self.legacy / "outside.json"
        for name, history, outside_note, expected_error in cases:
            with self.subTest(case=name):
                write_json(self.legacy / "fixture.json", {"id": "fixture", "history": history})
                if outside_note is None:
                    outside.unlink(missing_ok=True)
                else:
                    write_json(outside, {"id": "outside", "history": [outside_note]})
                before = tree_sha(self.root)
                options = {"only": ["fixture"], "enable": ["fixture"], "legacy_spec_dirs": [self.legacy]}
                if expected_error is None:
                    result = self.promote(**options, dry_run=True)
                    self.assertEqual(result["changed"], {"fixture": "enabled"})
                    self.assertEqual(result["verified_evidence"], 2)
                    evidence = result["datasets"]["fixture"]["evidence"]
                    self.assertEqual([(row["source"], row["official_attempt_id"]) for row in evidence],
                                     [("legacy_spec_note", legacy["official_attempt_id"]),
                                      ("sidecar", sidecar["official_attempt_id"])])
                else:
                    with self.assertRaises(ValueError) as raised:
                        self.promote(**options, dry_run=False)
                    self.assertEqual(str(raised.exception), expected_error)
                self.assertEqual(tree_sha(self.root), before)

    def test_legacy_rejects_modified_or_unbacked_notes_without_writing_specs(self):
        self.git_checkout()
        note = self.record("fixture", TRIAL, sidecar=False)
        self.record("outside", TRIAL)
        specs = tree_sha(self.province.datasets_dir)
        old = self.legacy / "fixture.json"
        for field, invalid in {"at": "bad date", "event": "sample_failed", "period": "2026-02-30", "page": True,
                               "official_attempt_id": 99, "identity_key": "0" * 64, "sha256": "0" * 64,
                               "coverage": "complete", "result": "empty"}.items():
            with self.subTest(field=field):
                write_json(old, {"id": "fixture", "history": [{**note, field: invalid}]})
                with self.assertRaisesRegex(ValueError, "^lifecycle_(evidence_mismatch|legacy_note_unmatched)$"):
                    self.promote(legacy_spec_dirs=[self.legacy])
                self.assertEqual(tree_sha(self.province.datasets_dir), specs)
        write_json(old, {"id": "fixture", "history": [note]})
        (self.archive.root / self.archive.records("fixture")[0]["path"]).unlink()
        with self.assertRaisesRegex(ValueError, "^sampling_handoff_archive_mismatch$"):
            self.promote(legacy_spec_dirs=[self.legacy])
        self.assertEqual(tree_sha(self.province.datasets_dir), specs)

    def test_matching_sidecar_and_legacy_are_checked_and_conflicts_fail(self):
        self.git_checkout()
        note = self.record("fixture", TRIAL)
        old = self.legacy / "fixture.json"
        write_json(old, {"id": "fixture", "history": [note]})
        result = self.promote(dry_run=True, legacy_spec_dirs=[self.legacy])
        self.assertEqual(result["datasets"]["fixture"]["evidence"][0]["source"], "sidecar")
        write_json(old, {"id": "fixture", "history": [{**note, "at": "2026-01-19T15:01:20+08:00"}]})
        with self.assertRaisesRegex(ValueError, "^lifecycle_legacy_note_conflict$"):
            self.promote(legacy_spec_dirs=[self.legacy])

    def test_dry_run_reads_uncheckpointed_attempt_without_touching_source_wal(self):
        self.git_checkout()
        self.record("fixture", TRIAL)
        writer = """from pmos.ledger import Ledger
from pmos.contracts import TaskIdentity
from pathlib import Path
import os, sys
ledger = Ledger(Path(sys.argv[1]))
identity = TaskIdentity('jilin', 'fixture-account', 'fixture', {'kind': 'day', 'label': '2026-01-20'})
ledger.begin('sample', 'fixture', '2026-01-20', identity=identity)
os._exit(0)
"""
        project = Path(__file__).resolve().parents[1]
        subprocess.run([sys.executable, "-B", "-c", writer, str(self.database)], cwd=project, check=True)
        self.database.with_name("ledger.sqlite3-shm").unlink()
        before = tree_sha(self.instance)
        with self.assertRaisesRegex(ValueError, "^sampling_handoff_unsettled$"):
            self.promote(dry_run=True)
        self.assertEqual(tree_sha(self.instance), before)

    def test_period_identity_supports_anchor_kinds_and_rejects_malformed_strings(self):
        for kind, recorded, canonical_period in (
                ("snapshot", "2026-01-19T08:00:00+08:00", {"anchor": "2026-01-19T00:00:00.000000+00:00"}),
                ("week_start_monday", TRIAL, {"anchor": TRIAL}), ("request_anchor", TRIAL, {"anchor": TRIAL}),
                ("native_open_range", TRIAL, {"start": TRIAL, "end": None})):
            expected = TaskIdentity("jilin", ACCOUNT, "fixture", {"kind": kind, **canonical_period}).document()["period"]
            self.assertTrue(period_matches(recorded, kind, expected))
            self.assertFalse(period_matches("2026-02-30", kind, expected))
            self.assertFalse(period_matches(None, kind, expected))
