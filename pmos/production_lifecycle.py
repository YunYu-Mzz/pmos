"""Replay stopped sampling evidence into a province's Git worktree."""
from collections import defaultdict
from contextlib import closing, contextmanager
from datetime import datetime
import hashlib
import json
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tempfile

from . import adapt
from .browser.observation import save_bytes
from .contracts import canonical, period_matches
from .engine import task_identity
from .faults import Fault
from .production import _decode
from .production_handoff import _sampling_rows, sampling_period_proved, stopped_sampling, verified_manifest
from .province import Province
from .province_registry import PRODUCTION_PROVINCES, registration
from .sampling_decoders import load_decoder
from .spec import scope_key
from .validate import Response, evaluate


def _worktree_province(path, province):
    root = Path(path).resolve()
    if province not in PRODUCTION_PROVINCES:
        raise ValueError("production_province_not_allowed")

    def git(*args):
        return subprocess.run(["git", "-C", str(root), *args], check=True,
                              capture_output=True, text=True, timeout=5).stdout.strip()

    try:
        checkout, branch = git("rev-parse", "--show-toplevel"), git("symbolic-ref", "--short", "HEAD")
    except (OSError, subprocess.SubprocessError):
        raise ValueError("lifecycle_province_worktree_required") from None
    if Path(checkout).resolve() != root or not re.fullmatch(rf"province/{province}(?:[-/][a-zA-Z0-9_./-]+)?", branch):
        raise ValueError("lifecycle_province_worktree_required")
    project = root / "pmos"
    if project.resolve() != project or any((project / name).exists() for name in ("RELEASE.json", "SHA256SUMS")):
        raise ValueError("lifecycle_province_worktree_required")
    profiles = project / "provinces"
    spec_root = profiles / province / "datasets"
    if spec_root.resolve() != spec_root:
        raise ValueError("lifecycle_spec_path_outside_worktree")
    return Province.load(province, profiles)


@contextmanager
def _stopped_ledger(instance):
    """Read WAL commits without letting SQLite create or modify source sidecars."""
    with stopped_sampling(instance):
        path = instance / "ledger.sqlite3"
        wal = path.with_name(path.name + "-wal")
        if path.is_symlink() or not path.is_file() or wal.is_symlink():
            raise ValueError("sampling_ledger_missing")
        if wal.exists():
            if not wal.is_file():
                raise ValueError("sampling_ledger_missing")
            with tempfile.TemporaryDirectory(prefix="pmos-lifecycle-") as directory:
                copy = Path(directory) / path.name
                shutil.copyfile(path, copy)
                shutil.copyfile(wal, copy.with_name(wal.name))
                with closing(sqlite3.connect(copy.as_uri() + "?mode=ro", uri=True)) as db:
                    yield db
        else:
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
                yield db


def _legacy_key(dataset, note):
    attempt = note.get("official_attempt_id")
    identity_key, sha = note.get("identity_key"), note.get("sha256")
    if (type(attempt) is not int or attempt < 1 or not isinstance(identity_key, str) or not isinstance(sha, str)
            or not isinstance(dataset, str)):
        raise ValueError("lifecycle_evidence_mismatch")
    return dataset, attempt, identity_key, sha


def _legacy_notes(directories, target):
    records = defaultdict(list)
    for directory in dict.fromkeys(Path(directory).resolve() for directory in directories):
        if not directory.is_dir():
            raise ValueError("lifecycle_legacy_spec_dir_invalid")
        if directory == target:
            raise ValueError("lifecycle_legacy_spec_dir_is_target")
        for path in sorted(directory.glob("*.json")):
            if path.is_symlink() or not path.is_file():
                raise ValueError("lifecycle_legacy_spec_file_invalid")
            raw = path.read_bytes()
            value = _object(raw)
            history = value.get("history", [])
            if value.get("id") != path.stem or not isinstance(history, list):
                raise ValueError("lifecycle_legacy_spec_file_invalid")
            file = {"path": str(path), "sha256": hashlib.sha256(raw).hexdigest()}
            for note in history:
                if not isinstance(note, dict):
                    raise ValueError("lifecycle_legacy_spec_file_invalid")
                if note.get("event") == "sample_ok" or note.get("official_attempt_id") is not None:
                    key = _legacy_key(path.stem, note)
                    records[key].append((note, file))
    return records


def _object(raw):
    try:
        value = json.loads(raw)
    except ValueError:
        raise ValueError("lifecycle_evidence_mismatch") from None
    if not isinstance(value, dict):
        raise ValueError("lifecycle_evidence_mismatch")
    return value


def _verify_note(note, row, attempt, spec, sha):
    identity = row.identity
    try:
        timestamp = datetime.fromisoformat(note.get("at", "")) if isinstance(note, dict) else None
    except (ValueError, TypeError):
        timestamp = None
    if (not timestamp or timestamp.tzinfo is None or note.get("event") != "sample_ok"
            or set(note) != {"at", "event", "period", "page", "official_attempt_id", "identity_key", "result", "sha256", "coverage"}
            or note.get("coverage") != "selected_page_only" or not period_matches(note.get("period"), spec.period["kind"], identity.period)
            or "page" not in note or type(note["page"]) is not type(identity.page) or note["page"] != identity.page
            or note.get("result") != row.state or _legacy_key(row.dataset, note) != (row.dataset, attempt, identity.key, sha)):
        raise ValueError("lifecycle_evidence_mismatch")


def _evidence(province, specs, instance, account_alias, decoder, legacy, matched):
    with _stopped_ledger(instance) as db:
        rows = _sampling_rows(db, province.id, account_alias)
        originals = verified_manifest(instance, rows, specs)
        lifecycle = instance / "samples" / "lifecycle"
        for row in rows:
            spec, identity = specs.get(row.dataset), row.identity
            attempt = int(row.legacy_key.split(":")[1])
            sidecar = lifecycle / f"attempt_{attempt}.json"
            original = originals.get(attempt)
            key = (row.dataset, attempt, identity.key, original[0]["sha256"]) if original else None
            historical = legacy.get(key, ())
            has_sidecar = sidecar.exists() or sidecar.is_symlink()
            if spec is None or not (has_sidecar or historical):
                continue
            if not original:
                raise ValueError("lifecycle_original_missing")
            if has_sidecar:
                if sidecar.resolve() != sidecar or not sidecar.is_file():
                    raise ValueError("lifecycle_evidence_mismatch")
                value = _object(sidecar.read_bytes())
                if _legacy_key(value.get("dataset"), value) != key:
                    raise ValueError("lifecycle_evidence_mismatch")
                note, source = value.get("note"), "sidecar"
            else:
                note, source = historical[0][0], "legacy_spec_note"
            _verify_note(note, row, attempt, spec, key[3])
            for old_note, _ in historical:
                _verify_note(old_note, row, attempt, spec, key[3])
                if canonical(old_note) != canonical(note):
                    raise ValueError("lifecycle_legacy_note_conflict")
            dimensions = {name: value for name, value in identity.dimensions.items() if name != "_page_size"}
            scope = scope_key(dimensions)
            try:
                matches = (spec.scope_index().get(scope) == dimensions
                           and task_identity(province.id, account_alias, spec, note["period"], scope, page=identity.page).key == identity.key)
            except (KeyError, TypeError, ValueError, Fault):
                matches = False
            if not matches:
                raise ValueError("lifecycle_spec_identity_mismatch")
            raw = original[1].read_bytes()
            if hashlib.sha256(raw).hexdigest() != key[3]:
                raise ValueError("lifecycle_evidence_mismatch")
            period_bound = registration(province.id).bind_empty_period and sampling_period_proved(db, attempt, identity.key, key[3])
            decoded = _decode(decoder, spec, note["period"], identity.page, raw, period_bound=period_bound, scope=dimensions)
            outcome = evaluate(spec.response, Response(200, "application/json", raw))
            if outcome.result != row.state or decoded.empty != (row.state == "empty"):
                raise ValueError("lifecycle_response_outcome_mismatch")
            if historical:
                matched.add(key)
            yield row.dataset, note, canonical(identity.period), {
                "official_attempt_id": attempt, "instance": str(instance), "period": note["period"],
                "page": identity.page, "identity_key": identity.key, "result": row.state,
                "source": source, "legacy_spec_files": [file for _, file in historical],
            }


def _note_key(note):
    return note.get("identity_key"), note.get("sha256"), note.get("period"), note.get("result")


def promote(worktree, province_id, instances, account_alias, *, enable=(), only=(), legacy_spec_dirs=(),
            dry_run=False, decoder=None):
    """Validate all evidence and requested enables before writing any spec."""
    province = _worktree_province(worktree, province_id)
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", account_alias):
        raise ValueError("sampling_account_alias_invalid")
    specs = province.datasets()
    only, enable = set(only), set(enable)
    if only and not enable <= only:
        raise ValueError("lifecycle_enable_outside_only")
    for dataset in sorted((only | enable) - specs.keys()):
        raise ValueError("lifecycle_dataset_not_found:" + dataset)
    decoder = decoder or load_decoder(province_id)
    legacy, matched = _legacy_notes(legacy_spec_dirs, province.datasets_dir), set()
    notes, evidence = defaultdict(dict), defaultdict(list)
    for instance in dict.fromkeys(Path(instance).resolve() for instance in instances):
        for dataset, note, period, entry in _evidence(province, specs, instance, account_alias, decoder, legacy, matched):
            notes[dataset].setdefault(_note_key(note), (note, period))
            evidence[dataset].append(entry)
    if matched != legacy.keys():
        raise ValueError("lifecycle_legacy_note_unmatched")

    changed, items = {}, {}
    for dataset, spec in specs.items():
        before = (spec.status, len(spec.history))
        decision = "skipped_not_listed" if only and dataset not in only else "unchanged"
        if decision != "skipped_not_listed":
            candidates = notes.get(dataset, {})
            if spec.documents is None and spec.status not in ("denied", "retired"):
                prior = []
                existing = {_note_key(note) for note in spec.history if note.get("event") == "sample_ok"}
                for key, (note, period) in candidates.items():
                    adapt.record_sample(spec, note, verified_history=[entry for entry, seen in prior if seen != period],
                                        append=key not in existing)
                    prior.append((note, period))
            if dataset in enable and spec.status != "enabled":
                periods = {period for note, period in candidates.values() if note["result"] == "saved"}
                if len(periods) < 2:
                    raise ValueError("lifecycle_enable_requires_two_proven_periods:" + dataset)
                adapt.enable(spec, save=False)
            if before != (spec.status, len(spec.history)):
                changed[dataset] = spec
                decision = "would_change" if dry_run else "changed"
        items[dataset] = {"current_status": before[0], "target_status": spec.status,
                          "decision": decision, "evidence": evidence.get(dataset, [])}
    for spec in changed.values():
        if spec.path is None or spec.path.parent != province.datasets_dir or spec.path.is_symlink():
            raise ValueError("lifecycle_spec_path_outside_worktree")
        spec.check()
    if not dry_run:
        for spec in changed.values():
            save_bytes(spec.path, (json.dumps(spec.to_json(), ensure_ascii=False, indent=2) + "\n").encode())
    files = {file["path"]: file["sha256"] for entries in evidence.values() for entry in entries
             for file in entry["legacy_spec_files"]}
    return {"province": province_id, "changed": {name: spec.status for name, spec in changed.items()},
            "dry_run": dry_run, "datasets": items, "legacy_spec_files": files,
            "verified_evidence": sum(map(len, notes.values()))}
