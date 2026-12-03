"""Settle an already consumed production task from its quarantined response."""
from contextlib import closing, contextmanager
from copy import copy
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile

from . import paging
from .archive import Archive
from .browser.observation import province_owner
from .contracts import canonical
from .engine import (Engine, Result, collection_page_scope, echo_mismatch, settle_collection_task,
                     store_collection_result, task_identity, whole_day_mismatch)
from .ledger import Ledger, validate_ledger_path
from .production import _decode, collection_page_result, pending_requests
from .production_handoff import ensure_receipt, validate_scope
from .sampling_decoders import load_decoder
from .state import StateStore, now_iso
from .validate import Response, evaluate


ACCEPTANCES = """
CREATE TABLE IF NOT EXISTS production_quarantine_acceptances(
    attempt_id INTEGER PRIMARY KEY REFERENCES attempts(id),
    source_sha256 TEXT NOT NULL, spec_sha256 TEXT NOT NULL,
    approval TEXT NOT NULL, accepted_at TEXT NOT NULL,
    outcome TEXT NOT NULL CHECK(outcome IN ('saved','empty')))
"""
JILIN_NATIVE_EMPTY = {36473: "JL227", 36741: "JL307"}
JILIN_NATIVE_EMPTY_SHA = "49ccd307c2bc2f51331897c76ec909ad4360e66726f6373a8547e59fe311fa00"
JILIN_NATIVE_SIZE_MISMATCH = "jilin_request_response_pagination_mismatch"


@contextmanager
def _stopped_worker(instance):
    path = instance / "state" / ".worker.lock"
    if not path.is_file() or path.resolve() != path:
        raise ValueError("production_worker_stop_evidence_missing")
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("production_instance_worker_owned") from None
        yield
    finally:
        os.close(descriptor)


@contextmanager
def _unchanged_ledger(path):
    """A refused operation must not create or checkpoint the instance's SQLite sidecars."""
    wal = path.with_name(path.name + "-wal")
    if wal.is_symlink() or (wal.exists() and not wal.is_file()):
        raise ValueError("quarantined_ledger_path_invalid")
    if wal.exists() and wal.stat().st_size:
        with tempfile.TemporaryDirectory(prefix="pmos-quarantine-") as directory:
            backup = Path(directory) / path.name
            shutil.copyfile(path, backup)
            shutil.copyfile(wal, backup.with_name(wal.name))
            with closing(Ledger(backup, read_only=True)) as ledger:
                yield ledger
    else:
        with closing(Ledger(path, read_only=True, immutable=True)) as ledger:
            yield ledger


def _eligible_attempt(ledger, attempt):
    db = ledger.db
    if (db.execute("SELECT 1 FROM sqlite_master WHERE name='production_quarantine_acceptances'").fetchone()
            and db.execute("SELECT 1 FROM production_quarantine_acceptances WHERE attempt_id=?", (attempt,)).fetchone()):
        raise ValueError("quarantined_attempt_already_accepted")
    if ledger.unsettled() or pending_requests(ledger):
        raise ValueError("production_unsettled_requires_review")
    row = db.execute(
        "SELECT a.*,i.identity_key,i.identity_json FROM attempts a LEFT JOIN attempt_identities i ON i.attempt_id=a.id "
        "WHERE a.id=? AND a.id NOT IN (SELECT attempt_id FROM released_attempts)", (attempt,)).fetchone()
    if (row is None or (row["kind"], row["outcome"], row["http_status"]) != ("collect", "failed", 200)
            or row["finished_at"] is None or not row["dataset"] or not row["period"]):
        raise ValueError("quarantined_attempt_not_eligible")
    reason = row["reason"] or ""
    if (not re.fullmatch(r"(?:[a-z][a-z0-9_]*_)?nonempty_schema_not_yet_observed", reason)
            and reason != "jilin_object_rows_required"
            and not (reason == JILIN_NATIVE_SIZE_MISMATCH and JILIN_NATIVE_EMPTY.get(attempt) == row["dataset"]
                     and row["period"] == "2026-11-23" and row["scope"] == "p0001")):
        raise ValueError("quarantined_attempt_reason_not_allowed")
    latest = db.execute("SELECT id FROM attempts WHERE dataset=? AND period=? AND scope=? ORDER BY id DESC LIMIT 1",
                        (row["dataset"], row["period"], row["scope"])).fetchone()
    if latest["id"] != attempt:
        raise ValueError("quarantined_attempt_not_latest")
    return dict(row)


def _require_hold(state, entry):
    holds = state.read("dataset_holds", {})
    hold = holds.get(entry["dataset"]) if isinstance(holds, dict) else None
    if (not isinstance(hold, dict) or hold.get("status") != "quarantined"
            or hold.get("reason") != entry["reason"] or hold.get("until") is not None):
        raise ValueError("quarantined_hold_mismatch")


def _require_task(ledger, entry, scope):
    task = ledger.task(entry["dataset"], entry["period"], scope)
    if (task is None or task["artifact_sha256"] is not None
            or (task["status"] != "pending" and (task["status"], task["reason"]) !=
                ("failed", "isolated:" + entry["reason"]))):
        raise ValueError("quarantined_task_not_open")


def _original(instance, province, entry):
    root = instance / "quarantine"
    manifest = root / "manifest.jsonl"
    if manifest.resolve() != manifest or not manifest.is_file():
        raise ValueError("quarantined_manifest_missing")
    scope = f"attempt_{entry['id']}"
    matches = []
    with manifest.open(encoding="utf-8") as stream:
        for line in stream:
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except ValueError:
                raise ValueError("quarantined_manifest_invalid") from None
            if not isinstance(record, dict):
                raise ValueError("quarantined_manifest_invalid")
            if record.get("scope") == scope:
                matches.append(record)
    if len(matches) != 1:
        raise ValueError("quarantined_manifest_entry_not_unique")
    record = matches[0]
    dataset, period = entry["dataset"], entry["period"]
    digest, size = record.get("sha256"), record.get("size")
    if (any(record.get(key) != expected for key, expected in
            (("province", province), ("dataset", dataset), ("period", period), ("reason", entry["reason"])))
            or not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest)
            or type(size) is not int or size < 1):
        raise ValueError("quarantined_manifest_entry_mismatch")
    expected = Path(dataset) / period / scope / (digest + ".bin")
    path = root / expected
    if (record.get("path") != expected.as_posix() or not path.is_relative_to(root)
            or path.resolve() != path or not path.is_file()):
        raise ValueError("quarantined_original_missing_or_invalid_path")
    if path.stat().st_size != size:
        raise ValueError("quarantined_original_size_mismatch")
    raw = path.read_bytes()
    if len(raw) != size or hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("quarantined_original_hash_mismatch")
    return raw, digest


def _task_coordinates(ledger, province, account, spec, entry, *, allow_continuation=False):
    period, scope = entry["period"], entry["scope"]
    page = None
    if pagination := spec.request.get("pagination"):
        page = paging.first_page(pagination)
        scope, _, suffix = scope.rpartition(".")
        if allow_continuation and re.fullmatch(r"p[0-9]{4,5}", suffix):
            reviewed_page = int(suffix[1:])
            if page <= reviewed_page < page + pagination.get("max_pages", 500):
                page = reviewed_page
        if suffix != collection_page_scope("", page):
            raise ValueError("quarantined_answer_incomplete")
        sizes = ledger.page_sizes(spec.id, period)
        if len(sizes) > 1:
            raise ValueError("period_page_sizes_mixed")
        identity_spec = Engine._sized(spec, sizes[0] if sizes else None)
        if entry["reason"] == JILIN_NATIVE_SIZE_MISMATCH and province == "jilin":
            if sizes != [20] or page != 1:
                raise ValueError("quarantined_jilin_native_empty_unproven")
        else:
            spec = identity_spec
    else:
        identity_spec = spec
    identity = task_identity(province, account, identity_spec, period, scope, page=page)
    if (identity.key != entry["identity_key"] or canonical(identity.document()).decode() != entry["identity_json"]):
        raise ValueError("quarantined_identity_mismatch")
    _require_task(ledger, entry, scope)
    return spec, scope, page


def _complete_result(decoder, spec, period, page, values, raw):
    response = Response(200, "application/json", raw)
    outcome = evaluate(spec.response, response)
    parsed = _decode(decoder, spec, period, page, raw)
    result = Result(outcome, response, parsed=parsed)
    page_proof = parsed.pagination
    if (page is not None or page_proof is not None) and (
            not isinstance(page_proof, dict) or page_proof.get("all_pages_verified") is not True):
        raise ValueError("quarantined_answer_incomplete")
    count, cursor = len(parsed.rows), None
    if page is not None:
        cursor = {"page": page, "records": count, "pages": []}
        try:
            wire_count, done = collection_page_result(result, spec.request["pagination"], cursor)
        except paging.PagingError:
            raise ValueError("quarantined_answer_incomplete") from None
        if not done or count != wire_count:
            raise ValueError("quarantined_answer_incomplete")
    elif outcome.result == "saved":
        echo_mismatch(spec, values, raw)
        whole_day_mismatch(spec, values, raw)
    if parsed.empty is not (not count) or (page is None and (outcome.result == "empty") != parsed.empty):
        raise ValueError("quarantined_answer_outcome_mismatch")
    return result, count, cursor


def accept_quarantined(province, attempt, *, approval):
    if not approval.strip():
        raise ValueError("approval_required")
    if not 0 < attempt < 2**63:
        raise ValueError("quarantined_attempt_id_invalid")
    instance = Path(province.instance()).resolve()
    path = instance / "ledger.sqlite3"
    if not path.is_file() or path.is_symlink():
        raise ValueError("production_handoff_required")
    validate_ledger_path(path)
    with province_owner(province.id, create=False), _stopped_worker(instance):
        return _accept(province, instance, path, attempt, approval)


def _accept(province, instance, path, attempt, approval):
    state = StateStore(instance / "state")  # Already exists with the worker lock.
    province = copy(province)
    province.extra_scopes = state.read("discovered_options", {}) or {}
    with _unchanged_ledger(path) as ledger:
        handoff = ensure_receipt(ledger, province)
        entry = _eligible_attempt(ledger, attempt)
        dataset, period = entry["dataset"], entry["period"]
        _require_hold(state, entry)
        if dataset not in handoff["scope"]:
            raise ValueError("dataset_outside_handoff_scope")
        spec = validate_scope(province, [dataset])[dataset]
        if spec.response.get("kind", "json") != "json":
            raise ValueError("quarantined_response_kind_unsupported")
        spec_sha = hashlib.sha256(canonical(spec.to_json())).hexdigest()
        spec, scope, page = _task_coordinates(ledger, province.id, handoff["account_alias"], spec, entry)
    raw, digest = _original(instance, province.id, entry)
    values = spec.scope_values(scope)
    result, count, cursor = _complete_result(load_decoder(province.id), spec, period, page, values, raw)
    if entry["reason"] == JILIN_NATIVE_SIZE_MISMATCH and (
            province.id != "jilin" or digest != JILIN_NATIVE_EMPTY_SHA or page != 1 or count != 0
            or spec.request["pagination"]["page_size"] != 10):
        raise ValueError("quarantined_jilin_native_empty_unproven")
    accepted = {"attempt": attempt, "dataset": dataset, "period": period, "scope": scope,
                "source_sha256": digest, "spec_sha256": spec_sha, "outcome": "saved" if count else "empty"}

    # Archive first. If interrupted before SQLite commits, the same hash and manifest key can be reused.
    with closing(Ledger(path)) as ledger, ledger.db:
        ledger.db.execute("BEGIN IMMEDIATE")
        if _eligible_attempt(ledger, attempt) != entry:
            raise ValueError("quarantined_attempt_changed")
        _require_hold(state, entry)
        _require_task(ledger, entry, scope)
        if count:
            archive = Archive(instance / "original", province.id)
            record = store_collection_result(archive, spec, period, scope, values, result, page=page, count=count,
                                             acquisition="quarantine_acceptance", source_attempt_id=attempt)
            if cursor is not None:
                cursor["pages"].append({"sha256": record["sha256"]})
            accepted["artifact_sha256"] = record["sha256"]
        settle_collection_task(ledger, spec, period, scope, result, cursor=cursor,
                               empty_reason="verified_empty_listing" if cursor is not None else None)
        at = now_iso()
        ledger.db.execute(ACCEPTANCES)
        ledger.db.execute("INSERT INTO production_quarantine_acceptances VALUES (?,?,?,?,?,?)",
                          (attempt, digest, spec_sha, approval, at, accepted["outcome"]))

    # The SQLite receipt is authoritative even if writing the separate event log fails.
    try:
        state.event("quarantined_response_accepted", **accepted, at=at)
    except OSError:
        accepted["event_logged"] = False
    return accepted
