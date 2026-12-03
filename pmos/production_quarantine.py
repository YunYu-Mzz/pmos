"""Settle an already consumed production task from its quarantined response."""
from contextlib import closing, contextmanager
from copy import copy
from dataclasses import replace
from datetime import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile

from . import paging, production_directory_recollect as directory_recollect
from . import production_directory_snapshot as directory_snapshot
from . import production_early_recheck as early, production_ownership as ownership, production_reopen as reopen
from .archive import Archive
from .browser.observation import province_owner
from .contracts import canonical
from .engine import (Engine, Result, collection_page_scope, echo_mismatch, settle_collection_task,
                     store_collection_result, task_identity, whole_day_mismatch)
from .ledger import CONSUMED_IDENTITY, CONSUMED_REFUSAL, Ledger, validate_ledger_path
from .platform import SUCCESS_STATUS
from .production import _decode, collection_page_result, pending_requests
from .production_handoff import ensure_receipt, validate_scope
from .production_originals import decoder_original_sha, read_attempt_original
from .province_registry import registration
from .sampling_decoders import load_decoder
from .state import StateStore, now_iso
from .validate import Response, decoded_outcome, evaluate


ACCEPTANCES = """
CREATE TABLE IF NOT EXISTS production_quarantine_acceptances(
    attempt_id INTEGER PRIMARY KEY REFERENCES attempts(id),
    source_sha256 TEXT NOT NULL, spec_sha256 TEXT NOT NULL,
    approval TEXT NOT NULL, accepted_at TEXT NOT NULL,
    outcome TEXT NOT NULL CHECK(outcome IN ('saved','empty')))
"""
HOLD_RELEASES = """
CREATE TABLE IF NOT EXISTS production_quarantine_hold_releases(
    attempt_id INTEGER PRIMARY KEY REFERENCES production_quarantine_acceptances(attempt_id),
    receipt_json TEXT NOT NULL)
"""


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


def _eligible_attempt(ledger, attempt, province, *, reviewing_directory=False):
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
    rules = registration(province)
    decoder_sha = decoder_original_sha(ledger, attempt) if rules.accept_any_decoder_quarantine else None
    legacy = reviewing_directory and rules.production_directory_ownership and reason == ownership.LEGACY_FIELDS_CHANGED
    if (not reason or (decoder_sha is None and reason not in rules.quarantine_reasons and not legacy
                       and not re.fullmatch(r"(?:[a-z][a-z0-9_]*_)?nonempty_schema_not_yet_observed", reason))):
        raise ValueError("quarantined_attempt_reason_not_allowed")
    latest = db.execute("SELECT id FROM attempts WHERE dataset=? AND period=? AND scope=? ORDER BY id DESC LIMIT 1",
                        (row["dataset"], row["period"], row["scope"])).fetchone()
    latest_identity = db.execute("SELECT MAX(attempt_id) FROM attempt_identities WHERE identity_key=?",
                                 (row["identity_key"],)).fetchone()[0]
    if latest["id"] != attempt or (latest_identity is not None and latest_identity != attempt):
        raise ValueError("quarantined_attempt_not_latest")
    return {**row, "decoder_sha256": decoder_sha}


def _identity_fields_match(record, entry, scope, page):
    fields = {"attempt": entry["id"], "identity_key": entry["identity_key"], "period": entry["period"],
              "scope": scope, "attempt_scope": entry["scope"], "page": page}
    return all(key not in record or record[key] == expected for key, expected in fields.items())


def _names_identity(record):
    return "attempt" in record or "identity_key" in record or ("period" in record and "scope" in record)


def _latest_sent_collection(ledger, entry):
    latest = ledger.db.execute("SELECT MAX(id) FROM attempts WHERE dataset=? AND kind='collect' AND outcome!='not_sent'",
                               (entry["dataset"],)).fetchone()[0]
    return latest == entry["id"]


def _consumed_protection_matches(ledger, state, entry, record, scope, page):
    if _names_identity(record):
        return True
    if page is not None:
        cursor = state.collection_cursor(entry["dataset"], entry["period"], scope)
        return cursor.get("page") == page

    # Older holds only named the dataset. Require one open consumed slot
    # and the dataset's latest sent collection, so a different day cannot
    # be used to release a pause that belonged to this one.
    candidates = ledger.db.execute(
        "SELECT DISTINCT t.period,t.scope FROM tasks t JOIN attempts a USING(dataset,period,scope) "
        "WHERE t.dataset=? AND (t.status='pending' OR (t.status,t.reason)=('failed',?)) "
        "AND a.kind IN ('collect','sample') AND a.outcome!='not_sent' AND a.id NOT IN (SELECT attempt_id FROM released_attempts) "
        "LIMIT 2", (entry["dataset"], CONSUMED_REFUSAL)).fetchall()
    return _latest_sent_collection(ledger, entry) and [tuple(item) for item in candidates] == [(entry["period"], scope)]


def _matching_hold(ledger, state, entry, scope, page, rules):
    holds = state.read("dataset_holds", {})
    if isinstance(holds, dict) and entry["dataset"] not in holds and rules.accept_any_decoder_quarantine:
        return None
    hold = holds.get(entry["dataset"]) if isinstance(holds, dict) else None
    if isinstance(hold, dict) and hold.get("until") is None:
        matches = _identity_fields_match(hold, entry, scope, page)
        if ((hold.get("status"), hold.get("reason")) == ("quarantined", entry["reason"])
                and (matches or not rules.accept_any_decoder_quarantine)):
            return hold
        if (rules.accept_consumed_quarantine and matches
                and (hold.get("status"), hold.get("reason")) == ("paused", CONSUMED_IDENTITY)
                and _consumed_protection_matches(ledger, state, entry, hold, scope, page)):
            return hold
    raise ValueError("quarantined_hold_mismatch")


def _require_task(ledger, entry, scope, *, hold, plan):
    task = ledger.task(entry["dataset"], entry["period"], scope)
    if plan is not None and "early_recheck" in plan:
        if not reopen.original_task_matches(task, plan, plan["early_recheck"]):
            raise ValueError("quarantined_task_not_open")
        return
    allowed = {"isolated:" + entry["reason"]}
    if hold is not None and hold["status"] == "paused":
        allowed.add(CONSUMED_REFUSAL)
    expected_sha = plan["original_sha256"] if plan is not None else None
    if (task is None or task["artifact_sha256"] != expected_sha
            or (task["status"] != "pending" and not (hold is not None and task["status"] == "failed" and task["reason"] in allowed))):
        raise ValueError("quarantined_task_not_open")


def _matching_block(ledger, state, entry, scope, page):
    block = state.blocked()
    if (not isinstance(block, dict) or block.get("dataset") != entry["dataset"]
            or block.get("keepalive_allowed") is not False or not _identity_fields_match(block, entry, scope, page)):
        return None
    if not _names_identity(block):
        # Legacy Engine blocks carry only the dataset and reason. Their second-granularity
        # timestamps must still be consistent with the attempt having already finished.
        try:
            at = datetime.fromisoformat(block["at"])
            if at.tzinfo is None or entry["finished_at"] >= at.timestamp() + 1:
                return None
        except (KeyError, TypeError, ValueError):
            return None
    category, reason = block.get("category"), block.get("reason")
    if (category, reason) == ("unknown", CONSUMED_IDENTITY):
        if (block.get("http_status") is None and block.get("business_status") is None
                and _consumed_protection_matches(ledger, state, entry, block, scope, page)):
            return block
    if (category, reason) == ("local", entry["reason"]):
        if (block.get("http_status") in (None, 200) and block.get("business_status") in (None, *SUCCESS_STATUS)
                and (_names_identity(block) or _latest_sent_collection(ledger, entry))):
            return block
    return None


def _task_coordinates(ledger, province, account, spec, entry, *, directory_review=False):
    period, scope = entry["period"], entry["scope"]
    page = None
    if pagination := spec.request.get("pagination"):
        page = paging.first_page(pagination)
        scope, _, suffix = scope.rpartition(".")
        if directory_review and re.fullmatch(r"p[0-9]{4,9}", suffix):
            page = int(suffix[1:])
        if (suffix != collection_page_scope("", page) or page < paging.first_page(pagination)
                or not directory_review and page != paging.first_page(pagination)):
            raise ValueError("quarantined_answer_incomplete")
        sizes = ledger.page_sizes(spec.id, period)
        if len(sizes) > 1:
            raise ValueError("period_page_sizes_mixed")
        spec = Engine._sized(spec, sizes[0] if sizes else None)
    identity = task_identity(province, account, spec, period, scope, page=page)
    if reopen.early_attempt(ledger, entry["id"]):
        identity = replace(identity, operation=reopen.EARLY_PURPOSE)
    if (identity.key != entry["identity_key"] or canonical(identity.document()).decode() != entry["identity_json"]):
        raise ValueError("quarantined_identity_mismatch")
    return spec, scope, page


def _complete_result(decoder, spec, period, page, values, raw):
    response = Response(200, "application/json", raw)
    outcome = evaluate(spec.response, response)
    parsed = _decode(decoder, spec, period, page, raw, scope=values)
    outcome = decoded_outcome(response, outcome, parsed)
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


def _directory_result(decoder, rule, spec, period, page, values, raw):
    if page is None:
        result, count, cursor = _complete_result(decoder, spec, period, page, values, raw)
        rule.check_response(raw, result.parsed, result.outcome)
        return result, count, cursor, False
    response = Response(200, "application/json", raw)
    outcome = evaluate(spec.response, response)
    parsed = _decode(decoder, spec, period, page, raw, scope=values)
    rule.check_response(raw, parsed, outcome)
    result = Result(outcome, response, parsed=parsed)
    cursor = {"page": page, "records": len(parsed.rows), "pages": []}
    try:
        count, done = collection_page_result(result, spec.request["pagination"], cursor)
    except paging.PagingError:
        raise ValueError("quarantined_answer_incomplete") from None
    if count != len(parsed.rows) or parsed.empty is not (not count):
        raise ValueError("quarantined_answer_outcome_mismatch")
    return result, count, cursor, not done or page != paging.first_page(spec.request["pagination"])


def _check_directory_review_wire(ledger, spec, rule, entry, review):
    decision, source_sha, _ = review
    rows = ledger.db.execute(
        "SELECT outcome,http_status FROM production_requests WHERE attempt_id=? AND charged=1 AND path=? AND method=?",
        (entry["id"], rule.path, spec.request["method"])).fetchall()
    if [tuple(row) for row in rows] != [("finished", 200)]:
        raise ValueError("directory_ownership_target_response_unverified")
    if rule.response_pinned and ledger.db.execute(
            "SELECT COUNT(*) FROM production_requests WHERE attempt_id=? AND charged=1 AND path=?",
            (entry["id"], rule.path)).fetchone()[0] != 1:
        raise ValueError("directory_ownership_target_response_unverified")
    if decision == "accept" and not rule.shared:
        proof = ownership.wire_proof(ledger, entry["id"], source_sha) or {}
        if (proof.get("path"), proof.get("request_column_sha256")) != (rule.path, rule.request_sha256):
            raise ValueError("directory_ownership_request_column_unverified")


def _review_hold(ledger, state, entry, scope, page, rules, review):
    try:
        return _matching_hold(ledger, state, entry, scope, page, rules)
    except ValueError as error:
        if review is None or str(error) != "quarantined_hold_mismatch":
            raise
        return None  # Other pauses, including older manual holds, belong to release-hold.


def accept_quarantined(province, attempt, *, approval, _review=None):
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
        return _accept(province, instance, path, attempt, approval, review=_review)


def review_directory_ownership(province, attempt, *, approval, decision, source_sha256, record):
    if not registration(province.id).production_directory_ownership:
        raise ValueError("production_directory_ownership_not_registered")
    if decision not in ("accept", "reject", directory_recollect.ACCEPT_RECOLLECTED) or not ownership.is_digest(source_sha256):
        raise ValueError("directory_ownership_review_arguments_invalid")
    return accept_quarantined(province, attempt, approval=approval, _review=(decision, source_sha256, record))


def _release_hold(state, dataset, match):
    with state.edit_dataset_holds() as holds:
        if holds.get(dataset) != match:
            return False
        del holds[dataset]
    return True


def _release_targets(ledger, state, entry, scope, page, hold, rules, *, rejecting=False):
    if rejecting and directory_recollect.keep_rejected_replacement_hold(
            ledger, entry["dataset"], entry["period"], scope, page, entry["id"]):
        return {}
    releasable_hold = None
    if hold is not None and (hold["status"] == "paused" or (
            rules.accept_any_decoder_quarantine and (_names_identity(hold) or _latest_sent_collection(ledger, entry)))):
        releasable_hold = hold
    block = _matching_block(ledger, state, entry, scope, page) if rules.accept_any_decoder_quarantine else None
    return {key: target for key, target in (("hold", releasable_hold), ("block", block)) if target is not None}


def _finish_acceptance(state, accepted, targets, *, at=None, retry=False):
    released = {}
    if (hold := targets.get("hold")) is not None and _release_hold(state, accepted["dataset"], hold):
        released["hold_released"] = True
    if (block := targets.get("block")) is not None and state.blocked() == block:
        state.clear_block(block["reason"])
        released["block_cleared"] = block["reason"]
    if retry and not released:
        raise ValueError("quarantined_attempt_already_accepted")
    result = {**accepted, **released}
    try:
        state.event("quarantined_response_accepted", **result, **({"at": at} if at is not None else {}))
    except OSError:
        result["event_logged"] = False
    return result


def _finish_directory_review(state, receipt, *, retry=False):
    result = receipt["result"]
    released = {}
    if (hold := receipt.get("hold")) is not None and _release_hold(state, result["dataset"], hold):
        released["hold_released"] = True
    if retry and not released:
        raise ValueError("directory_ownership_already_reviewed")
    result = {**result, **released}
    try:
        state.event("production_directory_ownership_reviewed", **result)
    except OSError:
        result["event_logged"] = False
    return result


def _decide_directory_page(ledger, instance, province, spec, page, values, plan, receipt, *, result=None, count=None):
    dataset, period, scope = (receipt[key] for key in ("dataset", "period", "scope"))
    if result is None:
        if plan is None:
            ledger.settle_task(dataset, period, "failed", scope=scope, reason=ownership.REJECTED)
        elif "early_recheck" not in plan:
            ledger.settle_task(dataset, period, plan["original_status"], scope=scope, reason=plan["original_reason"])
        return {**receipt, "outcome": "rejected"}
    if count:
        archive = Archive(instance / "original", province)
        kept = store_collection_result(archive, spec, period, scope, values, result, page=page, count=count,
                                       acquisition="directory_ownership_review", source_attempt_id=receipt["attempt"])
        receipt["artifact_sha256"] = kept["sha256"]
    reason = (directory_snapshot.AUTHORIZED if directory_snapshot.REVIEW_KEY in receipt else
              directory_recollect.AUTHORIZED if directory_recollect.REVIEW_KEY in receipt else None)
    ledger.db.execute("UPDATE tasks SET status='pending',reason=?,updated_at=? WHERE (dataset,period,scope)=(?,?,?)",
                      (reason, ledger.clock(), dataset, period, scope))
    return {**receipt, "outcome": "accepted_page", "page": page}


def _accept(province, instance, path, attempt, approval, *, review=None):
    state = StateStore(instance / "state")  # Already exists with the worker lock.
    province = copy(province)
    province.extra_scopes = state.read("discovered_options", {}) or {}
    rules = registration(province.id)
    rejecting = review is not None and review[0] == "reject"
    replacement = review is not None and review[0] == directory_recollect.ACCEPT_RECOLLECTED
    with _unchanged_ledger(path) as ledger:
        handoff = ensure_receipt(ledger, province)
        replacement_owner = (province.id, handoff["account_alias"]) if replacement else None
        if review is not None and ledger._table_exists("production_directory_ownership_reviews"):
            prior = ledger.db.execute("SELECT decision,source_sha256,receipt_json FROM production_directory_ownership_reviews "
                                      "WHERE attempt_id=?", (attempt,)).fetchone()
            if prior is not None:
                receipt = json.loads(prior["receipt_json"])
                if (prior["decision"], prior["source_sha256"]) != ("accept" if replacement else review[0], review[1]):
                    raise ValueError("directory_ownership_already_reviewed")
                if (receipt.get("result") or {}).get("decision", prior["decision"]) != review[0]:
                    raise ValueError("directory_ownership_already_reviewed")
                if ledger.unsettled() or pending_requests(ledger):
                    raise ValueError("production_unsettled_requires_review")
                return _finish_directory_review(state, receipt, retry=True)
        if (review is None and (rules.accept_consumed_quarantine or rules.accept_any_decoder_quarantine)
                and ledger._table_exists("production_quarantine_hold_releases")):
            row = ledger.db.execute("SELECT receipt_json FROM production_quarantine_hold_releases WHERE attempt_id=?",
                                    (attempt,)).fetchone()
            if row is not None:
                if ledger.unsettled() or pending_requests(ledger):
                    raise ValueError("production_unsettled_requires_review")
                receipt = json.loads(row[0])
                return _finish_acceptance(state, receipt["accepted"], receipt, retry=True)
        entry = _eligible_attempt(ledger, attempt, province.id, reviewing_directory=review is not None)
        dataset, period = entry["dataset"], entry["period"]
        if dataset not in handoff["scope"]:
            raise ValueError("dataset_outside_handoff_scope")
        specs = validate_scope(province, [dataset])
        spec = specs[dataset]
        directory_rule = ownership.rule(rules, specs, spec)
        if (directory_rule is not None or entry["reason"] == ownership.PENDING) and review is None:
            raise ValueError("directory_ownership_review_required")
        if review is not None and directory_rule is None:
            raise ValueError("directory_ownership_review_not_applicable")
        if (review is not None and entry["reason"] == ownership.LEGACY_FIELDS_CHANGED
                and entry["decoder_sha256"] is None and not directory_rule.response_pinned):
            raise ValueError("quarantined_attempt_reason_not_allowed")
        if spec.response.get("kind", "json") != "json":
            raise ValueError("quarantined_response_kind_unsupported")
        spec_sha = directory_recollect.spec_sha(spec)
        spec, scope, page = _task_coordinates(ledger, province.id, handoff["account_alias"], spec, entry,
                                              directory_review=review is not None)
        if replacement and directory_recollect.spec_sha(spec) != spec_sha:
            # Do not hide a request spec change behind the period's already-pinned page size.
            raise ValueError(directory_recollect.SPEC_CHANGED)
        if (review is not None and directory_snapshot.plan_for(ledger, dataset, period, scope)
                and directory_recollect.spec_sha(spec) != spec_sha):
            raise ValueError(directory_recollect.SPEC_CHANGED)
        if review is not None and review[0] == "accept" and page is not None:
            grants = directory_recollect.plans_for(ledger, dataset, period, scope)
            if grants and page >= min(grants):
                # A page-only acceptance cannot certify continuity of a repaired snapshot.
                raise ValueError(directory_recollect.SPENT)
        hold = _review_hold(ledger, state, entry, scope, page, rules, review)
        plan = reopen.plan_for_quarantined_attempt(ledger, entry, scope, page)
        _require_task(ledger, entry, scope, hold=hold, plan=plan)
        if replacement:
            task = ledger.task(dataset, period, scope)
            if (plan is not None or (task["status"], task["reason"]) != ("pending", directory_recollect.AUTHORIZED)):
                raise ValueError(directory_recollect.REPLACEMENT_UNVERIFIED)
        releases = _release_targets(ledger, state, entry, scope, page, hold, rules, rejecting=rejecting)
        if review is not None:
            _check_directory_review_wire(ledger, spec, directory_rule, entry, review)
        raw, digest = read_attempt_original(instance, province.id, entry, quarantined=True)
        review_evidence = {}
        if review is not None:
            decision, supplied_sha, record = review
            if digest != supplied_sha:
                raise ValueError("directory_ownership_original_sha_mismatch")
            if (replacement or decision == "accept") and directory_rule.response_pinned:
                review_evidence = ownership.review_evidence(
                    ledger, instance, rules, spec, directory_rule, entry, digest, scope=scope, page=page, raw=raw,
                    replacement_owner=replacement_owner)
            elif replacement:
                raise ValueError(directory_recollect.REPLACEMENT_UNVERIFIED)
    values = spec.scope_values(scope)
    partial_page = False
    if review is None:
        result, count, cursor = _complete_result(load_decoder(province.id), spec, period, page, values, raw)
    elif not rejecting:
        result, count, cursor, partial_page = _directory_result(load_decoder(province.id), directory_rule,
                                                                spec, period, page, values, raw)
        if partial_page and plan is not None:
            raise ValueError("quarantined_recollection_requires_complete_answer")
    accepted = {"attempt": attempt, "dataset": dataset, "period": period, "scope": scope,
                "source_sha256": digest, "spec_sha256": spec_sha, **review_evidence}
    special_review = review is not None and (decision == "reject" or partial_page)

    # Archive first. If interrupted before SQLite commits, the same hash and manifest key can be reused.
    with closing(Ledger(path)) as ledger, ledger.db:
        ledger.db.execute("BEGIN IMMEDIATE")
        if _eligible_attempt(ledger, attempt, province.id, reviewing_directory=review is not None) != entry:
            raise ValueError("quarantined_attempt_changed")
        if _review_hold(ledger, state, entry, scope, page, rules, review) != hold:
            raise ValueError("quarantined_hold_mismatch")
        if _release_targets(ledger, state, entry, scope, page, hold, rules, rejecting=rejecting) != releases:
            raise ValueError("quarantined_protection_changed")
        if reopen.plan_for_quarantined_attempt(ledger, entry, scope, page) != plan:
            raise ValueError("quarantined_recollection_mismatch")
        _require_task(ledger, entry, scope, hold=hold, plan=plan)
        if review is not None:
            _check_directory_review_wire(ledger, spec, directory_rule, entry, review)
            if replacement:
                # Recheck the release, task, original and grant under the transaction before recording approval.
                current_specs = validate_scope(province, [dataset])
                task = ledger.task(dataset, period, scope)
                if (ensure_receipt(ledger, province) != handoff or directory_recollect.spec_sha(current_specs[dataset]) != spec_sha
                        or ownership.rule(rules, current_specs, current_specs[dataset]) != directory_rule
                        or (task["status"], task["reason"]) != ("pending", directory_recollect.AUTHORIZED)):
                    raise ValueError("directory_ownership_review_evidence_changed")
                checked_raw, checked_digest = read_attempt_original(instance, province.id, entry, quarantined=True)
                if checked_digest != digest or checked_raw != raw:
                    raise ValueError("directory_ownership_review_evidence_changed")
            if review_evidence and ownership.review_evidence(
                    ledger, instance, rules, spec, directory_rule, entry, digest, scope=scope, page=page, raw=raw,
                    replacement_owner=replacement_owner) != review_evidence:
                raise ValueError("directory_ownership_review_evidence_changed")
            record()
        if special_review:
            accepted = _decide_directory_page(ledger, instance, province.id, spec, page, values, plan, accepted,
                                              result=result if partial_page else None,
                                              count=count if partial_page else None)
        else:
            accepted["outcome"] = "saved" if count else "empty"
            if cursor is not None and count:
                cursor["pages"].append({"page": page, "sha256": digest})
            automatic = plan is not None and "early_recheck" in plan
            unchanged = automatic and early.same_content(plan, result, cursor)
            if count and not unchanged:
                archive = Archive(instance / "original", province.id)
                kept = store_collection_result(archive, spec, period, scope, values, result, page=page, count=count,
                                               acquisition="quarantine_acceptance", source_attempt_id=attempt)
                accepted["artifact_sha256"] = kept["sha256"]
            if not unchanged:
                settle_collection_task(ledger, spec, period, scope, result, cursor=cursor,
                                       empty_reason="verified_empty_listing" if cursor is not None else None)
                if plan is not None:
                    reopen.record_replacement(ledger, plan)
            if automatic:
                early.finish(ledger, plan, "unchanged" if unchanged else "replaced", sha=digest)
            at = now_iso()
            ledger.db.execute(ACCEPTANCES)
            ledger.db.execute("INSERT INTO production_quarantine_acceptances VALUES (?,?,?,?,?,?)",
                              (attempt, digest, spec_sha, approval, at, accepted["outcome"]))
            if plan is None and (config := early.rule(rules, spec)) is not None:
                early.register(ledger, province, spec, period, scope, config, result, cursor)
            if review is None and releases:
                ledger.db.execute(HOLD_RELEASES)
                ledger.db.execute("INSERT INTO production_quarantine_hold_releases VALUES (?,?)",
                                  (attempt, canonical({**releases, "accepted": accepted}).decode()))
        if review is not None:
            receipt = {"result": {**accepted, "decision": decision}, "hold": releases.get("hold")}
            ledger.db.execute(ownership.REVIEWS)
            ledger.db.execute("INSERT INTO production_directory_ownership_reviews VALUES (?,?,?,?,?,?,?,?)",
                              (attempt, digest, spec_sha, "accept" if replacement else decision, now_iso(), approval, int(partial_page),
                               canonical(receipt).decode()))

    # The SQLite receipt is authoritative even if writing the separate event log fails.
    if review is not None:
        return _finish_directory_review(state, receipt)
    return _finish_acceptance(state, accepted, releases, at=at)
