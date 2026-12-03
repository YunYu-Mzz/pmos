"""Review production attempts with a proven unsent or unauthenticated target."""
from contextlib import closing
from copy import copy
from datetime import datetime
import hashlib
import json
import re
from urllib.parse import urlsplit

from . import paging, production_directory_recollect as directory_recollect, production_reopen as reopen
from .browser.entry_remount import CANCELLED_BY_NAVIGATION
from .browser.observation import province_owner
from .browser.sampling import GUARD_FAILED
from .contracts import canonical
from .engine import Engine, collection_page_scope, task_identity
from .faults import Fault
from .ledger import (CONSUMED_IDENTITY, LEGACY_DEFAULT_UNSENT_PAUSED, OPTION_LIST_EMPTY, OPTION_NOT_LISTED,
                     OPTION_NOT_LISTED_RETRY, Ledger, validate_ledger_path)
from .production import TARGET_NOT_SENT, pending_requests
from .production_accounting import (AUTH_RECOLLECT_CATEGORIES,
                                    NAVIGATION_AUTH_RECOLLECT_REASON, REQUEST_EVIDENCE_MISMATCH, UNKNOWN_REQUEST,
                                    auth_block_attempt,
                                    auth_target_evidence, completed_option_list, dated_option_list, navigation_auth_target_evidence,
                                    option_list_reason,
                                    option_list_source_reference, review_entry_guard_evidence, review_entry_reload_evidence,
                                    review_empty_response_evidence, review_unsent_evidence,
                                    scoped_option_binding, settled_empty_option_list, unsent_target_evidence,
                                    witnessed_option_list, witnessed_option_list_source)
from .production_handoff import ensure_receipt, validate_scope
from .production_option_lists import SOURCE_TABLE, dated_option_lists, review_multi_option_lists
from .production_option_retry import witnessed_source
from .production_quarantine import _identity_fields_match, _release_hold, _stopped_worker, _unchanged_ledger
from .province_registry import OPTION_LIST_EMPTY_FAULT, OPTION_NOT_LISTED_FAULT, registration
from .state import StateError, StateStore, now_iso


RECOLLECT_AFTER_RELOGIN = "recollect-after-relogin"
RELEASE_UNSENT = "release-unsent"
RELEASE_ENTRY_RELOAD = "release-entry-reload"
RELEASE_LEGACY_DEFAULT = "release-legacy-default"
RETRY_EMPTY_RESPONSE = "retry-empty-response"
REVIEWS = """
CREATE TABLE IF NOT EXISTS production_attempt_reviews(
    attempt_id INTEGER PRIMARY KEY REFERENCES attempts(id),
    decision TEXT NOT NULL CHECK(decision IN ('retry','isolated','recollect-after-relogin','release-unsent','release-entry-reload','retry-empty-response','release-legacy-default')),
    approval TEXT NOT NULL, reviewed_at TEXT NOT NULL,
    details_json TEXT NOT NULL, block_json TEXT NOT NULL)
"""


def _ensure_reviews(ledger, decision):
    db = ledger.db
    schema = db.execute("SELECT sql FROM sqlite_master WHERE name='production_attempt_reviews'").fetchone()
    if schema is None:
        db.execute(REVIEWS)
    elif decision in (RECOLLECT_AFTER_RELOGIN, RELEASE_UNSENT, RELEASE_ENTRY_RELOAD, RETRY_EMPTY_RESPONSE,
                      RELEASE_LEGACY_DEFAULT) and decision not in schema["sql"]:
        # Upgrade older CHECK constraints in the same transaction as the review.
        db.execute("ALTER TABLE production_attempt_reviews RENAME TO production_attempt_reviews_previous")
        db.execute(REVIEWS)
        db.execute("INSERT INTO production_attempt_reviews SELECT * FROM production_attempt_reviews_previous")
        db.execute("DROP TABLE production_attempt_reviews_previous")


def _task_coordinates(ledger, province, account, spec, attempt):
    period, scope = attempt["period"], attempt["scope"]
    page = None
    if pagination := spec.request.get("pagination"):
        scope, _, suffix = scope.rpartition(".")
        match = re.fullmatch(r"p([0-9]{4,9})", suffix)
        if (match is None or (page := int(match[1])) < paging.first_page(pagination)
                or collection_page_scope(scope, page) != attempt["scope"]):
            raise ValueError("review_attempt_page_invalid")
        sizes = ledger.page_sizes(spec.id, period)
        if len(sizes) > 1:
            raise ValueError("period_page_sizes_mixed")
        spec = Engine._sized(spec, sizes[0] if sizes else None)
    identity = task_identity(province, account, spec, period, scope, page=page)
    if (identity.key != attempt["identity_key"] or canonical(identity.document()).decode() != attempt["identity_json"]
            or identity.file_key):
        raise ValueError("review_attempt_identity_mismatch")
    return scope


EMPTY_BODY_SHA256 = hashlib.sha256(b"").hexdigest()


def _require_no_original(instance, attempt, *, earlier_original=False):
    # GATE-94: an early recheck's item already has its saved original; then only this attempt's own
    # answer, proven to be the empty body, must not have been archived.
    dataset, period, scope = attempt["dataset"], attempt["period"], attempt["scope"]
    attempt_scope = f"attempt_{attempt['id']}"

    def attempt_slot(value):
        return value == attempt_scope or value.startswith(attempt_scope + ".")

    def children(path):
        if path.resolve() != path or path.exists() and not path.is_dir():
            raise ValueError("review_archive_path_invalid")
        return path.iterdir() if path.is_dir() else ()

    for name in ("responses", "quarantine", "original"):
        root = instance / name
        directory = root / dataset / period
        manifest = root / "manifest.jsonl"
        if manifest.resolve() != manifest or manifest.exists() and not manifest.is_file():
            raise ValueError("review_archive_path_invalid")
        if manifest.is_file():
            with manifest.open(encoding="utf-8") as stream:
                for line in stream:
                    if not line.strip():
                        continue
                    record = json.loads(line)
                    if not isinstance(record, dict) or not isinstance(record.get("scope", ""), str):
                        raise ValueError("review_archive_manifest_invalid")
                    slot = record.get("scope", "")
                    if (record.get("source_attempt_id") == attempt["id"] or record.get("attempt_id") == attempt["id"]
                            or name != "original" and attempt_slot(slot)
                            or name == "original" and (record.get("dataset"), record.get("period"), slot)
                            == (dataset, period, scope)
                            and (not earlier_original or record.get("sha256") == EMPTY_BODY_SHA256)):
                        raise ValueError("review_attempt_original_exists")
        # An interruption can leave a raw file before its manifest entry.
        if name == "original":
            if any(path.is_symlink() or not path.is_dir()
                   and (not earlier_original or path.name.startswith(EMPTY_BODY_SHA256))
                   for path in children(directory / scope)):
                raise ValueError("review_attempt_original_exists")
        else:
            for path in children(directory):
                if attempt_slot(path.name) and any(children(path)):
                    raise ValueError("review_attempt_original_exists")


def _latest_collect(ledger, dataset, attempt):
    return not ledger.db.execute("SELECT 1 FROM attempts WHERE dataset=? AND id>? AND kind='collect' LIMIT 1",
                                 (dataset, attempt)).fetchone()


def _related_block(ledger, state, attempt, scope):
    block = state.blocked()
    dataset, period, reason = attempt["dataset"], attempt["period"], attempt["reason"]

    def matches(value, category, code):
        return (isinstance(value, dict) and value.get("dataset") == dataset and value.get("category") == category
                and value.get("reason") == code and value.get("http_status") is None
                and value.get("business_status") is None and value.get("attempt", attempt["id"]) == attempt["id"])

    if not _latest_collect(ledger, dataset, attempt["id"]):
        return None
    if matches(block, "local", reason):
        return block
    if matches(block, "unknown", "consumed_identity_requires_review"):
        # Older blocks did not record the attempt number. Link an identity
        # refusal to this task through the preceding local block or its queue slot.
        cursor = state.collection_cursor(dataset, period, scope)
        pending = ledger.db.execute("SELECT period,scope FROM tasks WHERE dataset=? AND status='pending' LIMIT 2",
                                    (dataset,)).fetchall()
        if (block.get("attempt") == attempt["id"] or matches(state.read("block_history_last"), "local", reason)
                or (cursor and cursor.get("page") == json.loads(attempt["identity_json"])["page"])
                or [tuple(row) for row in pending] == [(period, scope)]):
            return block
    return None


def _related_auth_block(instance, block, attempt, target):
    if (not isinstance(block, dict) or block.get("reason") != attempt["reason"]
            or block.get("dataset") not in (None, attempt["dataset"])):
        return None
    try:
        if auth_block_attempt(instance, block) != attempt["id"]:
            return None
    except ValueError:
        return None
    target = target.get("target", target) if isinstance(target, dict) else target
    if "attempt" in block and (block.get("request_run"), block.get("request_sequence")) != (
            target["run"], target["sequence"]):
        return None
    return block


def _require_latest_identity(ledger, attempt, key):
    if ledger.db.execute("SELECT 1 FROM attempt_identities WHERE identity_key=? AND attempt_id>? LIMIT 1",
                         (key, attempt)).fetchone():
        raise ValueError("review_attempt_not_latest")


def _unsent_cleanup_targets(ledger, state, attempt, scope):
    dataset, period, reason = attempt["dataset"], attempt["period"], attempt["reason"]
    page = json.loads(attempt["identity_json"])["page"]
    latest = _latest_collect(ledger, dataset, attempt["id"])
    cursor = state.collection_cursor(dataset, period, scope)
    same_cursor = bool(cursor) and cursor.get("page") == page

    def names_identity(record):
        return ("attempt" in record or "identity_key" in record
                or ("period" in record and "scope" in record and (page is None or "page" in record)))

    def eligible(record):
        if not isinstance(record, dict) or not _identity_fields_match(record, attempt, scope, page):
            return False
        if names_identity(record):
            return True
        try:
            return latest and attempt["finished_at"] < datetime.fromisoformat(record["at"]).timestamp() + 1
        except (KeyError, ValueError, TypeError):
            return False

    def is_block(record):
        return (eligible(record) and record.get("dataset") == dataset and record.get("category") in ("local", "unknown")
                and record.get("http_status") is None and record.get("business_status") is None)

    def points_to_identity(record):
        if names_identity(record) or same_cursor:
            return True
        # After an ack, the refusal to dispatch can replace the original block.
        history = state.read("block_history_last")
        return is_block(history) and history.get("reason") == reason

    block = state.blocked()
    if not (is_block(block) and (block.get("reason") == reason
                                or block.get("reason") == CONSUMED_IDENTITY and points_to_identity(block))):
        block = None
    holds = state.read("dataset_holds") or {}
    hold = holds.get(dataset) if isinstance(holds, dict) else None
    if not (eligible(hold) and hold.get("status") == "paused"
            and hold.get("reason") in (reason, "unsent:" + reason, CONSUMED_IDENTITY)
            and (points_to_identity(hold) or block is not None and block["reason"] == reason)):
        hold = None
    return block, hold


def _require_no_recheck_reservation(ledger, key):
    if ledger._table_exists("production_empty_period_rechecks") and ledger.db.execute(
            "SELECT 1 FROM production_empty_period_rechecks WHERE identity_key=?", (key,)).fetchone():
        raise ValueError("review_attempt_recheck_reserved")
    if ledger._table_exists("production_settled_recollection_attempts") and ledger.db.execute(
            "SELECT 1 FROM production_settled_recollection_attempts WHERE identity_key=?", (key,)).fetchone():
        raise ValueError("review_attempt_recheck_reserved")


def _require_releasable(ledger, attempt):
    key = attempt["identity_key"]
    _require_no_recheck_reservation(ledger, key)
    if (ledger.db.execute("SELECT 1 FROM legacy_records WHERE identity_key=? AND consumed=1", (key,)).fetchone()
            or ledger.db.execute("SELECT 1 FROM attempts a LEFT JOIN attempt_identities i ON i.attempt_id=a.id "
                "WHERE a.kind IN ('collect','sample') AND a.outcome!='not_sent' AND a.id!=? "
                "AND a.id NOT IN (SELECT attempt_id FROM released_attempts) "
                "AND (i.identity_key=? OR (a.dataset=? AND a.period=? AND a.scope=?)) LIMIT 1",
                (attempt["id"], key, attempt["dataset"], attempt["period"], attempt["scope"])).fetchone()):
        raise ValueError("review_attempt_identity_already_consumed")


def _require_auth_retry_unused(ledger, province, key):
    # A GATE-13 retry releases an unsent target and does not spend this allowance.
    used = (ledger._table_exists("production_attempt_reviews") and ledger.db.execute(
        "SELECT 1 FROM attempt_identities i JOIN production_attempt_reviews r USING(attempt_id) "
        "WHERE i.identity_key=? AND r.decision=? LIMIT 1", (key, RECOLLECT_AFTER_RELOGIN)).fetchone())
    if not used and province.id == "jilin" and ledger._table_exists("jilin_attempt_reviews"):
        used = ledger.db.execute(
            "SELECT 1 FROM attempt_identities i JOIN jilin_attempt_reviews r USING(attempt_id) "
            "WHERE i.identity_key=? AND json_extract(r.entry_json,'$.decision')=? LIMIT 1",
            (key, RECOLLECT_AFTER_RELOGIN)).fetchone()
    if used:
        raise ValueError("review_auth_identity_already_retried")


def _require_empty_response_retry_unused(ledger, key):
    if (ledger._table_exists("production_attempt_reviews") and ledger.db.execute(
            "SELECT 1 FROM attempt_identities i JOIN production_attempt_reviews r USING(attempt_id) "
            "WHERE i.identity_key=? AND r.decision=? LIMIT 1", (key, RETRY_EMPTY_RESPONSE)).fetchone()):
        raise ValueError("review_empty_response_identity_already_retried")


def _option_list_retry(ledger, instance, attempt, spec, scope, reason, *, rules):
    db = ledger.db
    entry = db.execute(
        "SELECT d.*,r.path,r.attempt_id AS source_attempt_id FROM production_option_list_deferrals d JOIN attempts a ON a.id=d.attempt_id "
        "LEFT JOIN production_requests r ON (r.run,r.sequence)=(d.request_run,d.request_sequence) "
        "WHERE a.dataset=? AND a.period=? AND d.scope=? ORDER BY d.attempt_id DESC LIMIT 1",
        (attempt["dataset"], attempt["period"], scope)).fetchone()
    if entry is None or entry["attempt_id"] != attempt["id"]:
        raise ValueError("review_attempt_not_current_option_list_deferral")
    source_attempt = entry["source_attempt_id"]
    wire = completed_option_list(db, source_attempt, entry["path"], entry["request_run"], entry["request_sequence"])
    evidence = unsent_target_evidence(db, attempt["id"], entry["target_path"],
                                      window=(attempt["started_at"], attempt["finished_at"]))
    digest = entry["response_sha256"]
    if (wire is None or evidence is None or entry["path"] == entry["target_path"]
            or not re.fullmatch(r"[a-f0-9]{64}", digest)):
        raise ValueError("review_request_evidence_mismatch")
    reviewed = {"attempt": attempt["id"], "dataset": attempt["dataset"], "period": attempt["period"], "scope": scope,
                "attempt_scope": attempt["scope"], "identity_key": attempt["identity_key"], "decision": "retry",
                "category": "local", "reason": reason, "response_sha256": digest,
                "navigation_requests": evidence[0], "target_not_sent": evidence[1]}
    if ledger._table_exists(SOURCE_TABLE):
        rows = db.execute("SELECT * FROM production_option_list_deferral_sources WHERE attempt_id=?",
                          (attempt["id"],)).fetchall()
        if rows:
            values = spec.scope_values(scope)
            request = spec.build(attempt["period"], values)
            binding = scoped_option_binding(request, attempt["period"], values, multi=rules.production_multi_field_options,
                                            template=spec.request_for_scope(values))
            if (not spec.keep_unscoped_legacy or binding is None
                    or request["path"] != entry["target_path"]):
                raise ValueError("review_request_evidence_mismatch")
            configs = dated_option_lists(binding, request["path"], attempt["period"], values)
            reviewed["list_sources"] = review_multi_option_lists(db, instance, attempt, configs, entry, rows,
                reason=reason, menu_sha256=spec.source.get("menu_identity_sha256"))
            _require_no_original(instance, attempt)
            _require_releasable(ledger, attempt)
            return reviewed
    path = instance / "evidence" / digest
    if path.resolve() != path or not path.is_file():
        raise ValueError("review_option_list_evidence_missing")
    raw = path.read_bytes()
    config = {"path": entry["path"], "period": attempt["period"]}
    reused = source_attempt != attempt["id"]
    empty_reused = reused and reason == OPTION_LIST_EMPTY
    if empty_reused and (not rules.production_reuse_empty_option_list or db.execute(
            "SELECT 1 FROM production_requests WHERE attempt_id=? AND path=? AND charged=1 LIMIT 1",
            (attempt["id"], entry["path"])).fetchone()):
        raise ValueError("review_request_evidence_mismatch")
    if reason == OPTION_NOT_LISTED or empty_reused:
        values = spec.scope_values(scope)
        request = spec.build(attempt["period"], values)
        binding = scoped_option_binding(request, attempt["period"], values)
        config = dated_option_list(binding, request["path"], attempt["period"]) if binding else None
        if (not spec.keep_unscoped_legacy or config is None or request["path"] != entry["target_path"]
                or config["path"] != entry["path"]):
            raise ValueError("review_request_evidence_mismatch")
    legacy_empty = reason == OPTION_LIST_EMPTY and db.execute(
        "SELECT 1 FROM production_requests WHERE attempt_id=? AND path=? AND charged=1 AND sequence<>? LIMIT 1",
        (attempt["id"], entry["path"], wire["sequence"])).fetchone() is None
    if hashlib.sha256(raw).hexdigest() != digest or option_list_reason(raw, config) != reason:
        raise ValueError("review_request_evidence_mismatch")
    if reused:
        source = db.execute("SELECT * FROM attempts WHERE id=?", (source_attempt,)).fetchone()
        retried = source is not None and source["kind"] == "probe" and witnessed_source(
            db, wire, attempt["dataset"], attempt["period"], entry["target_path"], digest, empty=empty_reused)
        if (source is None or source_attempt >= attempt["id"]
                or (source["dataset"], source["period"]) != (attempt["dataset"], attempt["period"])
                or (source["kind"] != "collect" and not retried)
                or source["finished_at"] is None
                or not source["started_at"] <= wire["started_at"] <= wire["ended_at"] <= source["finished_at"] <= attempt["started_at"]
                or empty_reused and not retried and not settled_empty_option_list(
                    db, wire, attempt["dataset"], attempt["period"], entry["target_path"], digest)
                or not witnessed_option_list_source(instance, wire, config, digest, reused_by=attempt["id"],
                                                    empty=empty_reused, target_path=entry["target_path"])):
            raise ValueError("review_request_evidence_mismatch")
    elif not witnessed_option_list(instance, wire, config, entry["target_path"], digest, legacy_empty=legacy_empty):
        raise ValueError("review_request_evidence_mismatch")
    _require_no_original(instance, attempt)
    _require_releasable(ledger, attempt)
    return {**reviewed, **(option_list_source_reference(wire) if reused else {})}


def _validate(ledger, province, instance, state, attempt_id, decision):
    handoff = ensure_receipt(ledger, province)
    if ledger.unsettled() or pending_requests(ledger):
        raise ValueError("production_unsettled_requires_review")
    attempt = ledger.db.execute(
        "SELECT a.*,i.identity_key,i.identity_json FROM attempts a JOIN attempt_identities i ON i.attempt_id=a.id "
        "WHERE a.id=? AND a.id NOT IN (SELECT attempt_id FROM released_attempts)", (attempt_id,)).fetchone()
    auth = decision == RECOLLECT_AFTER_RELOGIN
    navigation_auth = auth and province.id == "heilongjiang"
    unsent = decision == RELEASE_UNSENT
    entry_reload = decision == RELEASE_ENTRY_RELOAD
    empty_response = decision == RETRY_EMPTY_RESPONSE
    legacy_default = decision == RELEASE_LEGACY_DEFAULT
    rules = registration(province.id)
    option_retry = None
    if (attempt is not None and decision == "retry" and rules.production_option_list_empty_limit
            and attempt["outcome"] == "not_sent" and ledger._table_exists("production_option_list_deferrals")):
        if attempt["reason"] == OPTION_LIST_EMPTY_FAULT:
            option_retry = OPTION_LIST_EMPTY
        elif attempt["reason"] == OPTION_NOT_LISTED_FAULT and rules.production_scoped_options:
            option_retry = OPTION_NOT_LISTED
    if (attempt is None or attempt["kind"] != "collect"
            or (attempt["outcome"] != "failed" and not (option_retry or entry_reload or legacy_default))
            or attempt["finished_at"] is None or attempt["finished_at"] < attempt["started_at"]
            or not attempt["dataset"] or not attempt["period"] or unsent and not attempt["reason"]):
        category = ("legacy_default" if legacy_default else "entry_reload" if entry_reload
                    else "auth" if auth else "unsent" if unsent else "local")
        raise ValueError(f"reviewable_{category}_attempt_required")
    if auth:
        if attempt["reason"] not in AUTH_RECOLLECT_CATEGORIES and not (
                navigation_auth and attempt["reason"] == NAVIGATION_AUTH_RECOLLECT_REASON):
            raise ValueError("reviewable_auth_attempt_required")
    elif entry_reload:
        if ((attempt["outcome"], attempt["reason"]) not in (("unknown", UNKNOWN_REQUEST), ("failed", CANCELLED_BY_NAVIGATION))
                or attempt["http_status"] is not None or attempt["business_status"] is not None):
            raise ValueError("reviewable_entry_reload_attempt_required")
    elif empty_response:
        if (province.id != "heilongjiang" or (attempt["http_status"], attempt["business_status"], attempt["reason"])
                != (200, None, "observation_business_json_invalid")):
            raise ValueError("reviewable_empty_response_attempt_required")
    elif legacy_default:
        if (province.id != "heilongjiang" or attempt["dataset"] not in rules.production_legacy_default_unsent_retry_datasets
                or (attempt["scope"], attempt["outcome"], attempt["reason"], attempt["http_status"], attempt["business_status"])
                != ("", "not_sent", TARGET_NOT_SENT, None, None)):
            raise ValueError("reviewable_legacy_default_attempt_required")
    elif not unsent and (attempt["http_status"] is not None or attempt["business_status"] is not None
                        or attempt["reason"] not in rules.production_preparation_faults):
        raise ValueError("reviewable_local_attempt_required")
    dataset, period = attempt["dataset"], attempt["period"]
    if dataset not in handoff["scope"]:
        raise ValueError("dataset_outside_handoff_scope")
    spec = validate_scope(province, [dataset])[dataset]
    scope = _task_coordinates(ledger, province.id, handoff["account_alias"], spec, attempt)
    reason = "isolated:" + attempt["reason"]
    task = ledger.task(dataset, period, scope)
    if task is None or task["artifact_sha256"] is not None:
        raise ValueError("review_attempt_task_not_open")
    if legacy_default:
        if not spec.keep_unscoped_legacy or (task["status"], task["reason"]) != ("deferred", LEGACY_DEFAULT_UNSENT_PAUSED):
            raise ValueError("legacy_default_task_not_paused")
        _require_latest_identity(ledger, attempt_id, attempt["identity_key"])
        _require_releasable(ledger, attempt)
        target = spec.build(period, {})["path"]
        proof = unsent_target_evidence(ledger.db, attempt_id, target,
                                       window=(attempt["started_at"], attempt["finished_at"]))
        if proof is None:
            raise ValueError(REQUEST_EVIDENCE_MISMATCH)
        _require_no_original(instance, attempt)
        return {"attempt": attempt_id, "dataset": dataset, "period": period, "scope": scope,
                "identity_key": attempt["identity_key"], "decision": decision, "reason": LEGACY_DEFAULT_UNSENT_PAUSED,
                "navigation_requests": proof[0], "target_not_sent": proof[1]}, None, task["status"]
    if option_retry:
        if (task["status"], task["reason"]) != ("deferred", option_retry):
            raise ValueError("review_attempt_task_not_open")
        return _option_list_retry(ledger, instance, attempt, spec, scope, option_retry, rules=rules), None, "deferred"
    already_isolated = decision == "isolated" and (task["status"], task["reason"]) == ("failed", reason)
    empty_response_isolated = empty_response and (task["status"], task["reason"]) == (
        "failed", "isolated:observation_business_json_invalid")
    cancelled_item = (entry_reload and (task["status"], task["reason"]) == ("failed", f"{CANCELLED_BY_NAVIGATION}:{attempt_id}"))
    if task["status"] != "pending" and not (already_isolated or empty_response_isolated or cancelled_item):
        raise ValueError("review_attempt_task_not_open")
    if entry_reload:
        _require_latest_identity(ledger, attempt_id, attempt["identity_key"])
        _require_releasable(ledger, attempt)
        _require_no_original(instance, attempt)
        target = spec.build(period, spec.scope_values(scope))["path"]
        target_paths = {urlsplit(item.request["path"]).path for item in province.datasets().values() if item.request.get("path")}
        proof = review_entry_reload_evidence(ledger.db, instance, attempt, target_paths | {urlsplit(target).path})
        return {"attempt": attempt_id, "dataset": dataset, "period": period, "scope": scope,
                "attempt_scope": attempt["scope"], "identity_key": attempt["identity_key"],
                "decision": decision, "reason": attempt["reason"], "entry_reload": proof}, None, task["status"]
    if unsent:
        _require_latest_identity(ledger, attempt_id, attempt["identity_key"])
        entry_guard = None
        recovery = None
        if rules.production_guard_request_gone_limit is not None and attempt["reason"] == GUARD_FAILED:
            if not rules.production_directory_ownership:
                _require_releasable(ledger, attempt)
            target = spec.build(period, spec.scope_values(scope))["path"]
            entry_guard = review_entry_guard_evidence(ledger.db, instance, attempt, target)
            if rules.production_directory_ownership:
                if entry_guard["error_category"] == "invalid_interception_id":
                    recovery = directory_recollect.guard_recovery_facts(ledger, province, instance, attempt)
                if recovery is None:
                    _require_releasable(ledger, attempt)
                else:
                    # The grant separately checks which older attempts consumed this page.
                    _require_no_recheck_reservation(ledger, attempt["identity_key"])
            evidence = (0, 0)  # No business navigation or target-abort ledger rows.
            block = hold = None  # An operator acknowledges blocks and removes holds separately.
        else:
            _require_releasable(ledger, attempt)
            evidence = review_unsent_evidence(ledger.db, instance, attempt, spec.request["path"])
            block, hold = _unsent_cleanup_targets(ledger, state, attempt, scope)
        _require_no_original(instance, attempt)
        entry = {"attempt": attempt_id, "dataset": dataset, "period": period, "scope": scope,
                 "attempt_scope": attempt["scope"], "identity_key": attempt["identity_key"], "decision": decision,
                 "reason": attempt["reason"], "navigation_requests": evidence[0], "target_not_sent": evidence[1]}
        if entry_guard is not None:
            entry["entry_guard"] = entry_guard
        if recovery is not None:
            entry["directory_page_authorization_restored"] = recovery
        if hold is not None:
            entry["dataset_hold"] = hold
        return entry, block, task["status"]
    if auth:
        _require_auth_retry_unused(ledger, province, attempt["identity_key"])
        _require_releasable(ledger, attempt)
        if attempt["reason"] == NAVIGATION_AUTH_RECOLLECT_REASON:
            try:
                target = navigation_auth_target_evidence(
                    ledger.db, instance, attempt, spec.request["path"],
                    allowed_paths=set(rules.navigation_auth_paths))
            except ValueError as error:
                if str(error).startswith("review_navigation_auth_"):
                    raise ValueError(REQUEST_EVIDENCE_MISMATCH) from error
                raise
        else:
            target = auth_target_evidence(ledger.db, instance, attempt, spec.request)
        _require_no_original(instance, attempt)
        entry = {"attempt": attempt_id, "dataset": dataset, "period": period, "scope": scope,
                 "attempt_scope": attempt["scope"], "identity_key": attempt["identity_key"], "decision": decision,
                 "category": AUTH_RECOLLECT_CATEGORIES.get(attempt["reason"], "auth"),
                 "reason": attempt["reason"], "target": target}
        if attempt["reason"] == NAVIGATION_AUTH_RECOLLECT_REASON:
            entry.update(navigation_path=target["path"], business_status=target["business_status"],
                         navigation_stage=target["navigation_stage"], target_not_sent=target["target_not_sent"],
                         navigation_requests=target["navigation_requests"])
        block = _related_auth_block(instance, state.blocked(), attempt, target)
        return entry, block, task["status"]
    if empty_response:
        target_path = urlsplit(spec.build(period, spec.scope_values(scope))["path"]).path
        if dataset not in rules.production_empty_response_retry_datasets:
            raise ValueError("review_empty_response_target_unregistered")
        _require_empty_response_retry_unused(ledger, attempt["identity_key"])
        _require_releasable(ledger, attempt)
        proof = review_empty_response_evidence(ledger.db, instance, attempt, target_path)
        _require_no_original(instance, attempt)
        entry = {"attempt": attempt_id, "dataset": dataset, "period": period, "scope": scope,
                 "attempt_scope": attempt["scope"], "identity_key": attempt["identity_key"],
                 "decision": decision, "category": "empty_response", "reason": attempt["reason"],
                 "empty_response": proof}
        return entry, _related_block(ledger, state, attempt, scope), task["status"]
    evidence = unsent_target_evidence(ledger.db, attempt_id, spec.request["path"],
                                      window=(attempt["started_at"], attempt["finished_at"]))
    if evidence is None:
        raise ValueError("review_request_evidence_mismatch")
    _require_no_original(instance, attempt)
    if decision == "retry":
        _require_releasable(ledger, attempt)
    entry = {"attempt": attempt_id, "dataset": dataset, "period": period, "scope": scope, "attempt_scope": attempt["scope"],
             "decision": decision, "category": "local", "reason": reason if decision == "isolated" else attempt["reason"],
             "navigation_requests": evidence[0], "target_not_sent": evidence[1]}
    return entry, _related_block(ledger, state, attempt, scope), task["status"]


def _ledger_path(province):
    path = province.instance().resolve() / "ledger.sqlite3"
    if not path.is_file() or path.is_symlink():
        raise ValueError("production_handoff_required")
    return validate_ledger_path(path)


def _review_locked(path, province, state, attempt, decision, approval, *, ack_block=None):
    instance = path.parent
    province = copy(province)
    province.extra_scopes = state.read("discovered_options", {}) or {}
    with _unchanged_ledger(path) as ledger:
        previous = (ledger.db.execute("SELECT * FROM production_attempt_reviews WHERE attempt_id=?", (attempt,)).fetchone()
                    if ledger._table_exists("production_attempt_reviews") else None)
        try:
            if previous is None:
                review = _validate(ledger, province, instance, state, attempt, decision)
                entry, block, task_status = review
            else:
                ensure_receipt(ledger, province)
                if ledger.unsettled() or pending_requests(ledger):
                    raise ValueError("production_unsettled_requires_review")
                if previous["decision"] != decision:
                    raise ValueError("review_attempt_already_reviewed")
                entry = json.loads(previous["details_json"])
                if decision in (RELEASE_UNSENT, RELEASE_ENTRY_RELOAD, RELEASE_LEGACY_DEFAULT):
                    _require_latest_identity(ledger, attempt, entry["identity_key"])
                block = (json.loads(previous["block_json"]) if decision in (RECOLLECT_AFTER_RELOGIN, RELEASE_UNSENT,
                                                                              RELEASE_ENTRY_RELOAD, RETRY_EMPTY_RESPONSE,
                                                                              RELEASE_LEGACY_DEFAULT)
                         or _latest_collect(ledger, entry["dataset"], attempt) else None)
        except (ValueError, Fault):
            if ack_block is not None:
                return None  # Acknowledgement still clears the block, without releasing an ineligible identity.
            raise
    if ack_block is not None and block != ack_block:
        return None
    if previous is None:
        with closing(Ledger(path)) as ledger, ledger.db:
            ledger.db.execute("BEGIN IMMEDIATE")
            if _validate(ledger, province, instance, state, attempt, decision) != review:
                raise ValueError("review_attempt_changed")
            entry = {**entry, "at": now_iso()}
            if decision == RETRY_EMPTY_RESPONSE:
                entry["reviewed_at"] = entry["at"]
            if entry.get("reason") == NAVIGATION_AUTH_RECOLLECT_REASON:
                entry["reviewed_at"] = entry["at"]
            if task_status == "deferred":
                # The target did not consume its identity. Only the exact task
                # returns to the queue; the list charge and receipt stay intact.
                retry = OPTION_NOT_LISTED_RETRY if entry["reason"] == OPTION_NOT_LISTED else None
                ledger.db.execute("UPDATE tasks SET status='pending',reason=?,updated_at=? "
                                  "WHERE dataset=? AND period=? AND scope=?",
                                  (retry, ledger.clock(), entry["dataset"], entry["period"], entry["scope"]))
            elif decision in ("retry", RECOLLECT_AFTER_RELOGIN, RELEASE_UNSENT, RELEASE_ENTRY_RELOAD, RETRY_EMPTY_RESPONSE):
                ledger.db.execute("INSERT INTO released_attempts VALUES(?,?,?)", (attempt, approval, ledger.clock()))
                if recovery := entry.get("directory_page_authorization_restored"):
                    directory_recollect.restore_guard_claim(ledger, recovery["source_attempt_id"], attempt)
                if decision == RELEASE_ENTRY_RELOAD and task_status == "failed":
                    ledger.db.execute("UPDATE tasks SET status='pending',reason=NULL,updated_at=? "
                                      "WHERE dataset=? AND period=? AND scope=?",
                                      (ledger.clock(), entry["dataset"], entry["period"], entry["scope"]))
                elif decision == RETRY_EMPTY_RESPONSE and task_status == "failed":
                    ledger.db.execute("UPDATE tasks SET status='pending',reason=NULL,updated_at=? "
                                      "WHERE dataset=? AND period=? AND scope=?",
                                      (ledger.clock(), entry["dataset"], entry["period"], entry["scope"]))
            elif task_status == "pending":
                ledger.settle_task(entry["dataset"], entry["period"], "failed", scope=entry["scope"], reason=entry["reason"])
            _ensure_reviews(ledger, decision)
            ledger.db.execute("INSERT INTO production_attempt_reviews VALUES(?,?,?,?,?,?)",
                              (attempt, decision, approval, entry["at"], json.dumps(entry), json.dumps(block)))

    # The durable receipt allows the same decision to finish state cleanup
    # after a crash between the SQLite commit and clearing the old block.
    if decision == "isolated":
        items = state.read("isolated_items", []) or []
        if not any(item.get("attempt") == attempt for item in items):
            state.write("isolated_items", items[-999:] + [entry])
    if previous is None:
        state.event("attempt_reviewed", approval=approval, **entry)
    cleared = None
    if ack_block is None and block is not None and state.blocked() == block:
        cleared = block["reason"]
        state.clear_block(cleared)
    result = {"reviewed": entry, "block_cleared": cleared, "already_reviewed": previous is not None}
    if decision == RELEASE_UNSENT:
        hold = entry.get("dataset_hold")
        result["hold_released"] = hold is not None and _release_hold(state, entry["dataset"], hold)
        if result["hold_released"]:
            state.event("attempt_review_hold_released", attempt=attempt, dataset=entry["dataset"], reason=hold["reason"])
    return result


def review_attempt(province, attempt, *, decision, approval):
    rules = registration(province.id)
    if decision == RELEASE_ENTRY_RELOAD:
        if rules.production_entry_drain_seconds is None:
            raise ValueError("production_review_decision_unsupported")
    elif decision == RETRY_EMPTY_RESPONSE:
        if not rules.production_empty_response_retry_datasets:
            raise ValueError("production_review_decision_unsupported")
    elif decision == RELEASE_LEGACY_DEFAULT:
        if province.id != "heilongjiang" or not rules.production_legacy_default_unsent_retry_datasets:
            raise ValueError("production_review_decision_unsupported")
    elif decision != RECOLLECT_AFTER_RELOGIN and (not rules.production_preparation_faults or decision not in ("retry", "isolated")):
        raise ValueError("production_review_decision_unsupported")
    return _manual_review(province, attempt, decision, approval)


AUTO_EMPTY_RESPONSE_APPROVAL = "auto:retry-empty-response"


def auto_retry_empty_response(ledger, province, instance, state, attempt, *, per_hour):
    """GATE-92: the worker itself releases one proven empty answer, once per identity.

    Exactly the checks of ``review-attempt --decision retry-empty-response``
    (complete HTTP 200 body of 0 bytes on a registered target, no original,
    identity not consumed by any other attempt and never retried for an empty
    answer before), in one write transaction of the worker's own ledger.
    Anything else raises and the caller keeps the existing quarantine.
    """
    db = ledger.db
    province = copy(province)
    province.extra_scopes = state.read("discovered_options", {}) or {}
    with db:
        db.execute("BEGIN IMMEDIATE")
        if _recent_automatic_empty_answers(db, ledger.clock()) >= per_hour:
            raise ValueError("auto_empty_response_hourly_limit")
        entry, block, task_status = _validate(ledger, province, instance, state, attempt, RETRY_EMPTY_RESPONSE)
        if block is not None or task_status not in ("pending", "failed"):
            raise ValueError("auto_empty_response_needs_review")
        entry = {**entry, "at": now_iso(), "automatic": True}
        entry["reviewed_at"] = entry["at"]
        db.execute("INSERT INTO released_attempts VALUES(?,?,?)", (attempt, AUTO_EMPTY_RESPONSE_APPROVAL, ledger.clock()))
        if task_status == "failed":
            db.execute("UPDATE tasks SET status='pending',reason=NULL,updated_at=? WHERE dataset=? AND period=? AND scope=?",
                       (ledger.clock(), entry["dataset"], entry["period"], entry["scope"]))
        _ensure_reviews(ledger, RETRY_EMPTY_RESPONSE)
        db.execute("INSERT INTO production_attempt_reviews VALUES(?,?,?,?,?,?)",
                   (attempt, RETRY_EMPTY_RESPONSE, AUTO_EMPTY_RESPONSE_APPROVAL, entry["at"], json.dumps(entry),
                    json.dumps(None)))
    state.event("attempt_reviewed", approval=AUTO_EMPTY_RESPONSE_APPROVAL, **entry)
    return entry


EARLY_EMPTY_SKIPS = """
CREATE TABLE IF NOT EXISTS production_early_recheck_empty_skips(
    source_attempt_id INTEGER PRIMARY KEY, attempt_id INTEGER NOT NULL UNIQUE,
    skipped_at REAL NOT NULL, evidence_json TEXT NOT NULL)
"""


def _recent_automatic_empty_answers(db, now):
    released, = db.execute("SELECT COUNT(*) FROM released_attempts WHERE approval=? AND released_at>?",
                           (AUTO_EMPTY_RESPONSE_APPROVAL, now - 3600)).fetchone()
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='production_early_recheck_empty_skips'").fetchone():
        return released
    skipped, = db.execute("SELECT COUNT(*) FROM production_early_recheck_empty_skips WHERE skipped_at>?",
                          (now - 3600,)).fetchone()
    return released + skipped


def auto_skip_empty_early_recheck(ledger, province, instance, state, attempt_id, source, *, per_hour):
    """GATE-94: a proven 0-byte answer to a one-shot early recheck no longer quarantines its table.

    Heilongjiang 2026-12-02 02:17: HL022's early recheck of a saved 11-30 item answered 0 bytes;
    the whole table was quarantined and the run ended. An early recheck is sent once by design
    (its claim is unique), so it cannot be retried like GATE-92. Its saved original stays as it
    is, the recheck stays settled ``failed`` and listed for review, and the table goes on. The
    same proof as ``retry-empty-response`` (complete HTTP 200 body of 0 bytes on a registered
    target, no original kept), the claim must be this early recheck's, and the hourly limit is
    shared with GATE-92. Anything else raises and the caller keeps the existing quarantine.
    """
    db = ledger.db
    province = copy(province)
    province.extra_scopes = state.read("discovered_options", {}) or {}
    rules = registration(province.id)
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(EARLY_EMPTY_SKIPS)
        now = ledger.clock()
        if _recent_automatic_empty_answers(db, now) >= per_hour:
            raise ValueError("auto_empty_response_hourly_limit")
        if ledger.unsettled() or pending_requests(ledger):
            raise ValueError("production_unsettled_requires_review")
        attempt = db.execute("SELECT a.*,i.identity_key FROM attempts a JOIN attempt_identities i ON i.attempt_id=a.id "
                             "WHERE a.id=?", (attempt_id,)).fetchone()
        if (attempt is None or (attempt["kind"], attempt["outcome"], attempt["http_status"], attempt["business_status"],
                                attempt["reason"]) != ("collect", "failed", 200, None, "observation_business_json_invalid")
                or attempt["finished_at"] is None or attempt["finished_at"] < attempt["started_at"]):
            raise ValueError("reviewable_empty_response_attempt_required")
        dataset, period = attempt["dataset"], attempt["period"]
        if dataset not in rules.production_empty_response_retry_datasets:
            raise ValueError("review_empty_response_target_unregistered")
        claim = db.execute("SELECT * FROM production_settled_recollection_attempts WHERE attempt_id=?",
                           (attempt_id,)).fetchone()
        plan = db.execute("SELECT * FROM production_settled_recollections WHERE source_attempt_id=?", (source,)).fetchone()
        early = reopen.early_info(ledger, source)
        if (claim is None or (claim["source_attempt_id"], claim["identity_key"], claim["attempt_scope"])
                != (source, attempt["identity_key"], attempt["scope"])
                or plan is None or plan["superseded_at"] is not None or (plan["dataset"], plan["period"]) != (dataset, period)
                or early is None or (early["status"], early["result_reason"]) != ("failed", attempt["reason"])):
            raise ValueError("early_recheck_empty_response_mismatch")
        if not reopen.original_task_matches(ledger.task(dataset, period, plan["scope"]), plan, early):
            raise ValueError("early_recheck_original_changed")
        spec = validate_scope(province, [dataset])[dataset]
        target_path = urlsplit(spec.build(period, spec.scope_values(plan["scope"]))["path"]).path
        proof = review_empty_response_evidence(db, instance, attempt, target_path)
        _require_no_original(instance, attempt, earlier_original=True)
        entry = {"attempt": attempt_id, "source_attempt_id": source, "dataset": dataset, "period": period,
                 "scope": plan["scope"], "attempt_scope": attempt["scope"], "identity_key": attempt["identity_key"],
                 "reason": attempt["reason"], "original_status": plan["original_status"],
                 "original_sha256": plan["original_sha256"], "empty_response": proof}
        db.execute("INSERT INTO production_early_recheck_empty_skips VALUES(?,?,?,?)",
                   (source, attempt_id, now, json.dumps(entry, sort_keys=True)))
    state.event("early_recheck_empty_response_skipped", automatic=True, **entry)
    return entry


def review_unsent_attempt(province, attempt, *, approval):
    registration(province.id)
    return _manual_review(province, attempt, RELEASE_UNSENT, approval)


def _manual_review(province, attempt, decision, approval):
    if not approval.strip():
        raise ValueError("approval_required")
    if not 0 < attempt < 2**63:
        raise ValueError("review_attempt_id_invalid")
    path = _ledger_path(province)
    with province_owner(province.id, create=False), _stopped_worker(path.parent):
        state = StateStore(path.parent / "state")
        return _review_locked(path, province, state, attempt, decision, approval)


def acknowledge_auth_block(province, reason, *, approval, record):
    """Keep ownership through both the offline review and acknowledgement."""
    if not approval.strip():
        raise ValueError("approval_required")
    path = _ledger_path(province)
    with province_owner(province.id, create=False), _stopped_worker(path.parent):
        state = StateStore(path.parent / "state")
        with _unchanged_ledger(path) as ledger:
            ensure_receipt(ledger, province)
        block = state.blocked()
        if block is None:
            raise StateError("no_block")
        if block["reason"] != reason:
            raise StateError("block_reason_mismatch")
        record()
        try:
            attempt = auth_block_attempt(path.parent, block)
        except ValueError:
            attempt = None
        review = (_review_locked(path, province, state, attempt, RECOLLECT_AFTER_RELOGIN, approval, ack_block=block)
                  if attempt is not None else None)
        if state.blocked() != block:
            raise StateError("block_changed")
        result = {"cleared": state.clear_block(reason)}
        state.event("block_acknowledged", reason=reason, approval=approval)
        if review is not None:
            result["reviewed"] = review["reviewed"]
        return result
