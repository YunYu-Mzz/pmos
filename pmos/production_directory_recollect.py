"""Authorize exact shared-directory page replacements without erasing consumption."""
from contextlib import closing
from copy import copy
import json
from itertools import product
from pathlib import Path
import re

from . import paging, production_ownership as ownership
from .contracts import canonical
from .engine import collection_page_scope, task_identity
from .production_accounting import unsent_target_evidence
from .production_originals import decoder_original_sha, read_attempt_original
from .validate import classify_envelope

TABLE = "production_directory_page_recollections"
REAUTHORIZATIONS = "production_directory_page_reauthorizations"
REJECTED_REAUTHORIZATIONS = "production_directory_page_rejected_reauthorizations"
GUARD_RECOVERIES = "production_directory_page_guard_recoveries"
MAX_REAUTHORIZATIONS = 2
MAX_REPLACEMENT_SENDS = 2
AUTHORIZED = "directory_page_recollection_authorized"
DENIED = "directory_page_recollection_not_authorized"
SPENT = "directory_page_recollection_requires_review"
DRIFT = "production_directory_snapshot_changed"
UNSENT_UNVERIFIED = "directory_page_recollection_unsent_unverified"
REAUTHORIZATION_LIMIT = "directory_page_recollection_reauthorization_limit"
REJECTED_UNVERIFIED = "directory_page_recollection_rejected_replacement_unverified"
REJECTED_LIMIT = "directory_page_recollection_rejected_reauthorization_limit"
WRONG_PAGE_UNVERIFIED = "directory_page_recollection_wrong_page_unverified"
GUARD_RECOVERY_LIMIT = "directory_page_recollection_guard_recovery_limit"
REPLACEMENT_SEND_LIMIT = "directory_page_recollection_target_send_limit"
CONTINUATION_REQUIRED = "directory_page_recollection_native_continuation_required"
NATIVE_CONTINUATION = "native_page_trace_v1"
ACCEPT_RECOLLECTED = "accept-recollected"
REVIEW_KEY = "directory_page_recollection"
REPLACEMENT_UNVERIFIED = "directory_page_recollection_replacement_unverified"
SPEC_CHANGED = "directory_snapshot_spec_changed"
DECODER_SWITCHES = ("reviewed_later_page_placeholders", "reviewed_page_two_placeholders")
SCHEMA = f"""
CREATE TABLE IF NOT EXISTS {TABLE}(
    source_attempt_id INTEGER PRIMARY KEY REFERENCES attempts(id),
    dataset TEXT NOT NULL, period TEXT NOT NULL, scope TEXT NOT NULL, page INTEGER NOT NULL,
    identity_key TEXT NOT NULL UNIQUE, source_sha256 TEXT NOT NULL, spec_sha256 TEXT NOT NULL,
    review_sha256 TEXT NOT NULL, request_sha256 TEXT NOT NULL, request_run TEXT NOT NULL, request_sequence INTEGER NOT NULL,
    approval TEXT NOT NULL, granted_at REAL NOT NULL,
    replacement_attempt_id INTEGER UNIQUE REFERENCES attempts(id),
    UNIQUE(dataset,period,scope,page))
"""
REAUTHORIZATION_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS {REAUTHORIZATIONS}(
    source_attempt_id INTEGER NOT NULL REFERENCES {TABLE}(source_attempt_id),
    unsent_attempt_id INTEGER PRIMARY KEY REFERENCES attempts(id),
    number INTEGER NOT NULL CHECK(number BETWEEN 1 AND {MAX_REAUTHORIZATIONS}),
    target_path TEXT NOT NULL, reason TEXT NOT NULL, request_ledger_sha256 TEXT NOT NULL,
    navigation_requests INTEGER NOT NULL, target_aborts INTEGER NOT NULL,
    approval TEXT NOT NULL, granted_at REAL NOT NULL,
    UNIQUE(source_attempt_id,number))
"""
REJECTED_REAUTHORIZATION_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS {REJECTED_REAUTHORIZATIONS}(
    source_attempt_id INTEGER PRIMARY KEY REFERENCES {TABLE}(source_attempt_id),
    rejected_attempt_id INTEGER NOT NULL UNIQUE REFERENCES attempts(id),
    receipt_json TEXT NOT NULL, approval TEXT NOT NULL, granted_at REAL NOT NULL)
"""
GUARD_RECOVERY_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS {GUARD_RECOVERIES}(
    source_attempt_id INTEGER PRIMARY KEY REFERENCES {TABLE}(source_attempt_id),
    guard_attempt_id INTEGER NOT NULL UNIQUE REFERENCES attempts(id))
"""


def supported(spec, rule):
    return (rule is not None and rule.shared and rule.response_pinned and rule.configuration_column is not None
            and not rule.member_record_key and spec.period["kind"] == "snapshot" and bool(spec.request.get("pagination")))


def spec_sha(spec):
    return ownership.sha(canonical(spec.to_json()))


def decoder_spec_changes(spec, prior_sha):
    """Reconstruct the exact old spec from its digest, varying only reviewed switches."""
    document = spec.to_json()
    contract = document["source"]["decoder_contract"]
    if any(name in contract and type(contract[name]) is not bool for name in DECODER_SWITCHES):
        raise ValueError(SPEC_CHANGED)
    if ownership.sha(canonical(document)) == prior_sha:
        return []
    current = tuple(contract.get(name) for name in DECODER_SWITCHES)  # None means absent.
    for prior in product((None, False, True), repeat=len(DECODER_SWITCHES)):
        old = dict(contract)
        for name, value in zip(DECODER_SWITCHES, prior):
            if value is None:
                old.pop(name, None)
            else:
                old[name] = value
        candidate = {**document, "source": {**document["source"], "decoder_contract": old}}
        if ownership.sha(canonical(candidate)) == prior_sha:
            return [{"path": f"source.decoder_contract.{name}", "before": a, "after": b}
                    for name, a, b in zip(DECODER_SWITCHES, prior, current) if a is not b]
    raise ValueError(SPEC_CHANGED)


def plans_for(ledger, dataset, period, scope):
    if not ledger._table_exists(TABLE):
        return {}
    return {row["page"]: row for row in ledger.db.execute(
        f"SELECT * FROM {TABLE} WHERE (dataset,period,scope)=(?,?,?) ORDER BY page", (dataset, period, scope))}


def attempt_entry(ledger, attempt):
    return ledger.db.execute(
        "SELECT a.*,i.identity_key,i.identity_json FROM attempts a JOIN attempt_identities i ON i.attempt_id=a.id "
        "WHERE a.id=? AND a.id NOT IN (SELECT attempt_id FROM released_attempts)", (attempt,)).fetchone()


def _only_consumptions(ledger, entry, *other_attempts):
    key = entry["identity_key"]
    rows = ledger.db.execute(
        "SELECT id FROM attempts WHERE kind IN ('collect','sample') AND outcome!='not_sent' "
        "AND id NOT IN (SELECT attempt_id FROM released_attempts) AND id IN ("
        "SELECT id FROM attempts WHERE (dataset,period,scope)=(?,?,?) "
        "UNION SELECT attempt_id FROM attempt_identities WHERE identity_key=?)",
        (entry["dataset"], entry["period"], entry["scope"], key))
    expected = {entry["id"], *other_attempts} - {None}
    return {row[0] for row in rows} == expected and not ledger.legacy_states(key)


def _replacement_sends(ledger, entry, target_path):
    # Count every recorded send (or uncertain send), including released attempts.
    return ledger.db.execute(
        "SELECT COUNT(*) FROM production_requests WHERE path=? AND attempt_id!=? "
        "AND attempt_id IN (SELECT id FROM attempts WHERE (dataset,period,scope)=(?,?,?) "
        "UNION SELECT attempt_id FROM attempt_identities WHERE identity_key=?) "
        "AND (charged!=0 OR outcome!='not_sent' OR http_status IS NOT NULL OR ended_at IS NULL)",
        (target_path, entry["id"], entry["dataset"], entry["period"], entry["scope"], entry["identity_key"])).fetchone()[0]


def _single_target_receipt(ledger, entry, path, method, digest):
    if not ledger._table_exists("production_requests") or ledger.db.execute(
            "SELECT 1 FROM production_requests WHERE attempt_id=? AND path=? AND charged!=1 "
            "AND (charged!=0 OR outcome!='not_sent' OR http_status IS NOT NULL OR ended_at IS NULL)", (entry["id"], path)).fetchone():
        raise ValueError("directory_page_recollection_target_unverified")
    return _request_receipt(ledger, entry, path, method, digest)


def _guard_recovery(ledger, source):
    if ledger._table_exists(GUARD_RECOVERIES):
        return ledger.db.execute(f"SELECT guard_attempt_id FROM {GUARD_RECOVERIES} WHERE source_attempt_id=?", (source,)).fetchone()


def _rejection(ledger, entry, scope, source_sha):
    refused = "directory_page_recollection_rejection_unverified"
    row = ledger.db.execute("SELECT * FROM production_directory_ownership_reviews WHERE attempt_id=?",
                            (entry["id"],)).fetchone() if ledger._table_exists("production_directory_ownership_reviews") else None
    if (row is None or (row["decision"], row["accepted_page"], row["source_sha256"]) != ("reject", 0, source_sha)
            or not row["approval"].strip() or not ownership.is_digest(row["spec_sha256"])):
        raise ValueError(refused)
    try:
        receipt = json.loads(row["receipt_json"], object_pairs_hook=ownership._json_fields)
        result = receipt.get("result") if isinstance(receipt, dict) else None
    except (ValueError, RecursionError):
        raise ValueError(refused) from None
    expected = {"attempt": entry["id"], "dataset": entry["dataset"], "period": entry["period"], "scope": scope,
                "decision": "reject", "outcome": "rejected", "source_sha256": source_sha, "spec_sha256": row["spec_sha256"]}
    if not isinstance(result, dict) or any(result.get(key) != value for key, value in expected.items()):
        raise ValueError(refused)
    return ownership.sha(canonical(dict(row)))


def _request_receipt(ledger, entry, path, method, source_sha):
    rows = ledger.db.execute(
        "SELECT * FROM production_requests WHERE attempt_id=? AND path=? AND charged=1", (entry["id"], path)).fetchall()
    if len(rows) != 1:
        raise ValueError("directory_page_recollection_target_unverified")
    wire, = rows
    if ((wire["method"], wire["outcome"], wire["http_status"], wire["reason"]) != (method, "finished", 200, None)
            or not wire["run"] or wire["sequence"] < 1 or wire["ended_at"] is None
            or not entry["started_at"] <= wire["started_at"] <= wire["ended_at"] <= entry["finished_at"]):
        raise ValueError("directory_page_recollection_target_unverified")
    if ledger._table_exists("production_directory_ownership") and ledger.db.execute(
            "SELECT 1 FROM production_directory_ownership WHERE attempt_id=?", (entry["id"],)).fetchone():
        proof = ownership.wire_proof(ledger, entry["id"], source_sha)
        if (not isinstance(proof, dict) or (proof.get("request_run"), proof.get("request_sequence"), proof.get("path")) !=
                (wire["run"], wire["sequence"], wire["path"])):
            raise ValueError("directory_page_recollection_target_unverified")
    return wire["run"], wire["sequence"], ownership.sha(canonical(dict(wire)))


def verify_original(ledger, instance, province, entry, source_sha):
    raw, digest = read_attempt_original(instance, province, {
        **entry, "decoder_sha256": decoder_original_sha(ledger, entry["id"]),
    }, quarantined=True)
    if digest != source_sha:
        raise ValueError("directory_ownership_original_sha_mismatch")
    return raw


def _replacement_evidence(ledger, province, source, replacement_id, target_path):
    from .production import GUARD_REQUEST_GONE, STATIC_ASSETS_SLOW, TARGET_NOT_SENT
    from .province_registry import REQUEST_OUTSIDE_SCOPE, registration

    replacement = attempt_entry(ledger, replacement_id)
    coordinates = ("dataset", "period", "scope", "identity_key", "identity_json")
    if (replacement is None or replacement_id <= source["id"]
            or tuple(replacement[key] for key in coordinates) != tuple(source[key] for key in coordinates)
            or (replacement["kind"], replacement["outcome"], replacement["http_status"], replacement["business_status"])
            != ("collect", "not_sent", None, None)
            or replacement["finished_at"] is None or replacement["finished_at"] < replacement["started_at"]
            or decoder_original_sha(ledger, replacement_id) is not None):
        raise ValueError(UNSENT_UNVERIFIED)
    reason = replacement["reason"]
    if (reason not in (ownership.PENDING, TARGET_NOT_SENT, STATIC_ASSETS_SLOW, GUARD_REQUEST_GONE)
            and reason not in registration(province).production_preparation_faults):
        raise ValueError(UNSENT_UNVERIFIED)
    counts = unsent_target_evidence(
        ledger.db, replacement_id, target_path, window=(replacement["started_at"], replacement["finished_at"]),
        required_target_aborts=({"reason": reason},) if reason == REQUEST_OUTSIDE_SCOPE else ())
    if counts is None:
        raise ValueError(UNSENT_UNVERIFIED)
    rows = ledger.db.execute("SELECT * FROM production_requests WHERE attempt_id=? ORDER BY run,sequence", (replacement_id,))
    return replacement, {"target_path": target_path, "reason": reason,
                         "request_ledger_sha256": ownership.sha(canonical([dict(row) for row in rows])),
                         "navigation_requests": counts[0], "target_aborts": counts[1]}


def _last_reauthorization(ledger, source):
    if ledger._table_exists(REAUTHORIZATIONS):
        return ledger.db.execute(f"SELECT * FROM {REAUTHORIZATIONS} WHERE source_attempt_id=? ORDER BY number DESC LIMIT 1",
                                 (source,)).fetchone()


def _rejected_grant(ledger, source):
    if ledger._table_exists(REJECTED_REAUTHORIZATIONS):
        return ledger.db.execute(f"SELECT * FROM {REJECTED_REAUTHORIZATIONS} WHERE source_attempt_id=?",
                                 (source,)).fetchone()


def keep_rejected_replacement_hold(ledger, dataset, period, scope, page, attempt):
    grant = plans_for(ledger, dataset, period, scope).get(page)
    return bool(grant and grant["replacement_attempt_id"] == attempt and
                _rejected_grant(ledger, grant["source_attempt_id"]))


def _require_continuation():
    from .production import ProductionGate

    if getattr(ProductionGate, "directory_page_continuation", None) != NATIVE_CONTINUATION:
        raise ValueError(CONTINUATION_REQUIRED)


def _rejected_replacement(ledger, source, scope, attempt, digest, path, method):
    entry = attempt_entry(ledger, attempt)
    if (entry is None or attempt <= source["id"] or (entry["kind"], entry["outcome"], entry["http_status"]) !=
            ("collect", "failed", 200) or entry["finished_at"] is None or not entry["reason"]
            or any(entry[key] != source[key] for key in ("dataset", "period", "scope", "identity_key", "identity_json"))):
        raise ValueError(REJECTED_UNVERIFIED)
    review_sha = _rejection(ledger, entry, scope, digest)
    run, sequence, wire_sha = _single_target_receipt(ledger, entry, path, method, digest)
    return entry, {"rejected_attempt_id": attempt, "rejected_sha256": digest,
                   "rejected_review_sha256": review_sha, "rejected_request_run": run,
                   "rejected_request_sequence": sequence, "rejected_request_sha256": wire_sha}


def _accepted_page_match(ledger, instance, province, account, spec, period, scope, page, digest):
    """Find the same bytes in a different formally archived page of this snapshot."""
    pagination = spec.request["pagination"]
    first = paging.first_page(pagination)
    end = first + pagination.get("max_pages", 500)
    candidates = ledger.db.execute(
        "SELECT a.*,i.identity_key,i.identity_json FROM attempts a JOIN attempt_identities i ON a.id=i.attempt_id "
        "WHERE (a.dataset,a.period,a.kind,a.http_status)=(?,?,'collect',200) AND a.outcome IN ('success','failed') "
        "AND a.finished_at IS NOT NULL AND a.id NOT IN (SELECT attempt_id FROM released_attempts) ORDER BY a.id DESC",
        (spec.id, period))
    for peer in candidates:
        peer_scope, _, suffix = peer["scope"].rpartition(".")
        if peer_scope != scope or not re.fullmatch(r"p[0-9]{4,9}", suffix):
            continue
        other = int(suffix[1:])
        if other == page or not first <= other < end or peer["scope"] != collection_page_scope(scope, other):
            continue
        identity = task_identity(province, account, spec, period, scope, page=other)
        if (peer["identity_key"], peer["identity_json"]) != (identity.key, canonical(identity.document()).decode()):
            continue
        archived = instance / "original" / spec.id / period / peer["scope"] / (digest + ".json")
        if archived.resolve() != archived or not archived.is_file():
            continue
        if peer["outcome"] == "success":
            try:
                _, peer_sha = read_attempt_original(instance, province, dict(peer), quarantined=False)
            except ValueError:
                continue
            proved = peer_sha == digest
        else:
            accepted = ownership.reviewed_page(ledger, identity)
            proved = accepted is not None and (accepted["id"], accepted["decoder_sha256"]) == (peer["id"], digest)
        if proved and ownership.sha(archived.read_bytes()) == digest:
            return {"matched_page": other, "matched_attempt_id": peer["id"]}


def _wrong_page_evidence(ledger, instance, province, account, spec, facts, raw, digest):
    try:
        observed = paging.get_path(json.loads(raw, object_pairs_hook=ownership._json_fields), "data.pageNum")
    except (ValueError, RecursionError):
        raise ValueError(WRONG_PAGE_UNVERIFIED) from None
    page = facts["page"]
    if type(observed) is int and observed != page and observed >= paging.first_page(spec.request["pagination"]):
        return {"reason": "response_page_mismatch", "observed_page": observed}
    match = _accepted_page_match(ledger, instance, province, account, spec, facts["period"], facts["scope"], page, digest)
    if match is None:
        raise ValueError(WRONG_PAGE_UNVERIFIED)
    return {"reason": "accepted_page_sha_match", **match}


def verify_rejected_original(ledger, instance, province, source):
    if grant := _rejected_grant(ledger, source):
        entry = attempt_entry(ledger, grant["rejected_attempt_id"])
        if entry is None:
            raise ValueError(REJECTED_UNVERIFIED)
        verify_original(ledger, instance, province, entry, json.loads(grant["receipt_json"])["rejected_sha256"])


def replacement_review_evidence(ledger, instance, province, account, spec, rule, entry, scope, page, digest):
    """Reprove the consumed grant and the exact physical replacement before reusing it."""
    grant = plans_for(ledger, entry["dataset"], entry["period"], scope).get(page)
    if (not supported(spec, rule) or page is None or page <= paging.first_page(spec.request["pagination"])
            or grant is None or grant["replacement_attempt_id"] != entry["id"]
            or (entry["kind"], entry["outcome"], entry["http_status"]) != ("collect", "failed", 200)
            or entry["finished_at"] is None):
        raise ValueError(REPLACEMENT_UNVERIFIED)
    source_id = grant["source_attempt_id"]
    source = attempt_entry(ledger, source_id)
    identity = task_identity(province, account, spec, entry["period"], scope, page=page)
    coordinates = (spec.id, entry["period"], collection_page_scope(scope, page), identity.key, canonical(identity.document()).decode())
    if (source is None or entry["id"] <= source_id or grant["identity_key"] != identity.key
            or (source["kind"], source["outcome"], source["http_status"]) != ("collect", "failed", 200)
            or source["finished_at"] is None or source["finished_at"] > entry["started_at"]
            or not source["reason"] or not grant["approval"].strip()
            or any(tuple(row[key] for key in ("dataset", "period", "scope", "identity_key", "identity_json")) != coordinates
                   for row in (source, entry))):
        raise ValueError(REPLACEMENT_UNVERIFIED)
    quarantined = decoder_original_sha(ledger, entry["id"])
    if quarantined is not None and quarantined != digest:
        raise ValueError(REPLACEMENT_UNVERIFIED)
    changes = decoder_spec_changes(spec, grant["spec_sha256"])
    method = spec.request["method"]
    if (_rejection(ledger, source, scope, grant["source_sha256"]) != grant["review_sha256"]
            or _request_receipt(ledger, source, rule.path, method, grant["source_sha256"]) !=
            (grant["request_run"], grant["request_sequence"], grant["request_sha256"])):
        raise ValueError(REPLACEMENT_UNVERIFIED)
    verify_original(ledger, instance, province, source, grant["source_sha256"])
    manual = _rejected_grant(ledger, source_id)
    rejected_id = manual["rejected_attempt_id"] if manual is not None else None
    if rejected_id is not None:
        try:
            receipt = json.loads(manual["receipt_json"], object_pairs_hook=ownership._json_fields)
            rejected_sha = receipt["rejected_sha256"]
        except (KeyError, TypeError, ValueError, RecursionError):
            raise ValueError(REJECTED_UNVERIFIED) from None
        if not ownership.is_digest(rejected_sha) or not manual["approval"].strip():
            raise ValueError(REJECTED_UNVERIFIED)
        rejected, evidence = _rejected_replacement(ledger, source, scope, rejected_id, rejected_sha, rule.path, method)
        if (not source_id < rejected_id < entry["id"] or rejected["finished_at"] > entry["started_at"]
                or receipt.get("continuation_capability") != NATIVE_CONTINUATION
                or not ownership._matches_fields(receipt, evidence)):
            raise ValueError(REPLACEMENT_UNVERIFIED)
        verify_original(ledger, instance, province, rejected, rejected_sha)
    guard = _guard_recovery(ledger, source_id)
    if guard is not None:
        guard_id = guard["guard_attempt_id"]
        if (not source_id < guard_id < entry["id"]
                or not ledger.db.execute("SELECT 1 FROM released_attempts WHERE attempt_id=?", (guard_id,)).fetchone()
                or ledger.db.execute("SELECT 1 FROM production_requests WHERE attempt_id=? LIMIT 1", (guard_id,)).fetchone()):
            raise ValueError(REPLACEMENT_UNVERIFIED)
    run, sequence, request_sha = _single_target_receipt(ledger, entry, rule.path, method, digest)
    if (not _only_consumptions(ledger, source, rejected_id, entry["id"])
            or _replacement_sends(ledger, source, rule.path) != 1 + int(rejected_id is not None)):
        raise ValueError(REPLACEMENT_UNVERIFIED)
    return {"source_attempt_id": source_id, "replacement_attempt_id": entry["id"], "page": page,
            "authorization_sha256": ownership.sha(canonical(dict(grant))), "authorization_spec_sha256": grant["spec_sha256"],
            "spec_changes": changes, "request_run": run, "request_sequence": sequence, "request_sha256": request_sha}


def accepted_replacement(ledger, grant, spec, identity, current_sha):
    """Recognize only a review bound to this occupied slot and this exact release spec."""
    attempt = grant["replacement_attempt_id"]
    if attempt is None or grant["identity_key"] != identity.key:
        return None
    row = ownership.reviewed_page(ledger, identity)
    if row is None or row["id"] != attempt:
        return None
    try:
        receipt = json.loads(row["receipt_json"], object_pairs_hook=ownership._json_fields)["result"]
        proof = receipt[REVIEW_KEY]
        expected = {"attempt": attempt, "decision": ACCEPT_RECOLLECTED, "outcome": "accepted_page", "page": grant["page"],
                    "dataset": grant["dataset"], "period": grant["period"], "scope": grant["scope"], "spec_sha256": current_sha,
                    "source_sha256": row["decoder_sha256"], "artifact_sha256": row["decoder_sha256"]}
        binding = {"source_attempt_id": grant["source_attempt_id"], "replacement_attempt_id": attempt, "page": grant["page"],
                   "authorization_spec_sha256": grant["spec_sha256"], "authorization_sha256": ownership.sha(canonical(dict(grant))),
                   "spec_changes": decoder_spec_changes(spec, grant["spec_sha256"])}
        if (row["spec_sha256"] == current_sha and row["identity_json"] == canonical(identity.document()).decode()
                and row["review_approval"].strip() and row["finished_at"] is not None
                and (row["kind"], row["outcome"], row["http_status"], row["dataset"], row["period"], row["scope"]) ==
                ("collect", "failed", 200, spec.id, grant["period"], collection_page_scope(grant["scope"], grant["page"]))
                and ownership._matches_fields(receipt, expected) and ownership._matches_fields(proof, binding)
                and all(ownership.is_digest(receipt.get(key)) for key in (
                    "source_sha256", "four_step_receipt_sha256", "continuation_snapshot_sha256"))):
            return row
    except (KeyError, TypeError, ValueError, RecursionError):
        pass
    return None


def _grant_facts(ledger, province, instance, attempt, source_sha, after_unsent, rejected, *, after_guard=None):
    from .production import pending_requests
    from .production_handoff import ensure_receipt, validate_scope
    from .production_quarantine import _task_coordinates
    from .production_review import _require_no_original
    from .province_registry import registration

    handoff = ensure_receipt(ledger, province)
    if ledger.unsettled() or pending_requests(ledger):
        raise ValueError("production_unsettled_requires_review")
    entry = attempt_entry(ledger, attempt)
    if (entry is None or (entry["kind"], entry["outcome"], entry["http_status"]) != ("collect", "failed", 200)
            or entry["finished_at"] is None or not entry["reason"]):
        raise ValueError(DENIED)
    dataset, period = entry["dataset"], entry["period"]
    if dataset not in handoff["scope"]:
        raise ValueError("dataset_outside_handoff_scope")
    specs = validate_scope(province, [dataset])
    spec = specs[dataset]
    rule = ownership.rule(registration(province.id), specs, spec)
    if not supported(spec, rule):
        raise ValueError("directory_page_recollection_requires_pinned_snapshot")
    spec, scope, page = _task_coordinates(ledger, province.id, handoff["account_alias"], spec, entry,
                                          directory_review=True)
    if page >= paging.first_page(spec.request["pagination"]) + spec.request["pagination"].get("max_pages", 500):
        raise ValueError(DENIED)
    grant = plans_for(ledger, dataset, period, scope).get(page)
    prior_rejection = _rejected_grant(ledger, attempt)
    allowed_rejected = prior_rejection["rejected_attempt_id"] if prior_rejection else None
    if rejected is not None:
        if prior_rejection is not None:
            raise ValueError(REJECTED_LIMIT)
        if grant is None or (grant["source_attempt_id"], grant["replacement_attempt_id"]) != (attempt, rejected[0]):
            raise ValueError(REJECTED_UNVERIFIED)
        _require_continuation()
        allowed_rejected = rejected[0]
    elif after_unsent is None and after_guard is None and grant is not None:
        raise ValueError(SPENT)
    prior_claim = after_guard["id"] if after_guard is not None else after_unsent
    if prior_claim is not None and (grant is None or (grant["source_attempt_id"], grant["replacement_attempt_id"])
                                    != (attempt, prior_claim)):
        raise ValueError(UNSENT_UNVERIFIED)
    review_sha = _rejection(ledger, entry, scope, source_sha)
    task = ledger.task(dataset, period, scope)
    expected_task = ("pending", AUTHORIZED) if prior_claim is not None else ("failed", ownership.REJECTED)
    if (task is None or (task["status"], task["reason"]) != expected_task or task["artifact_sha256"] is not None
            or not _only_consumptions(ledger, entry, allowed_rejected, after_guard and after_guard["id"])):
        raise ValueError(DENIED)
    run, sequence, wire_sha = _request_receipt(ledger, entry, rule.path, spec.request["method"], source_sha)
    verify_original(ledger, instance, province.id, entry, source_sha)
    facts = {"source_attempt_id": attempt, "dataset": dataset, "period": period, "scope": scope, "page": page,
             "identity_key": entry["identity_key"], "source_sha256": source_sha, "spec_sha256": spec_sha(spec),
             "review_sha256": review_sha, "request_sha256": wire_sha, "request_run": run, "request_sequence": sequence}
    if grant is None:
        return facts, None
    if any(grant[key] != value for key, value in facts.items()):
        raise ValueError("directory_page_recollection_evidence_changed")
    if after_guard is not None:
        if _guard_recovery(ledger, attempt) is not None:
            raise ValueError(GUARD_RECOVERY_LIMIT)
        if (after_guard["id"] <= attempt or any(after_guard[key] != entry[key] for key in
                ("dataset", "period", "scope", "identity_key", "identity_json"))):
            raise ValueError(UNSENT_UNVERIFIED)
        if prior_rejection is not None:
            _require_continuation()
            receipt = json.loads(prior_rejection["receipt_json"])
            _, evidence = _rejected_replacement(ledger, entry, scope, allowed_rejected, receipt["rejected_sha256"],
                                                 rule.path, spec.request["method"])
            if any(receipt.get(key) != value for key, value in evidence.items()):
                raise ValueError(REJECTED_UNVERIFIED)
            verify_rejected_original(ledger, instance, province.id, attempt)
        sends = _replacement_sends(ledger, entry, rule.path)
        if sends >= MAX_REPLACEMENT_SENDS:
            raise ValueError(REPLACEMENT_SEND_LIMIT)
        return facts, {"rule": "verified_unsent_entry_guard_once", "source_attempt_id": attempt, "page": page,
                       "replacement_target_sends": sends, "replacement_target_send_limit": MAX_REPLACEMENT_SENDS}
    if rejected is not None:
        replacement_id, digest = rejected
        replacement, evidence = _rejected_replacement(ledger, entry, scope, replacement_id, digest,
                                                       rule.path, spec.request["method"])
        raw = verify_original(ledger, instance, province.id, replacement, digest)
        wrong = _wrong_page_evidence(ledger, instance, province.id, handoff["account_alias"], spec, facts, raw, digest)
        return facts, {**evidence, **wrong, "continuation_capability": NATIVE_CONTINUATION}
    replacement, evidence = _replacement_evidence(ledger, province.id, entry, after_unsent, rule.path)
    _require_no_original(instance, replacement)
    last = _last_reauthorization(ledger, attempt)
    number = 1 if last is None else last["number"] + 1
    if number > MAX_REAUTHORIZATIONS:
        raise ValueError(REAUTHORIZATION_LIMIT)
    return facts, {"unsent_attempt_id": after_unsent, "number": number, **evidence}


def guard_recovery_facts(ledger, province, instance, entry):
    """Find the exact in-use slot after the unsent review independently proves its guard failure."""
    if not ledger._table_exists(TABLE):
        return None
    grant = ledger.db.execute(f"SELECT * FROM {TABLE} WHERE replacement_attempt_id=?", (entry["id"],)).fetchone()
    if grant is not None:
        _, recovery = _grant_facts(ledger, province, instance, grant["source_attempt_id"], grant["source_sha256"],
                                    None, None, after_guard=entry)
        return recovery


def restore_guard_claim(ledger, source, attempt):
    ledger.db.execute(GUARD_RECOVERY_SCHEMA)
    ledger.db.execute(f"INSERT INTO {GUARD_RECOVERIES} VALUES(?,?)", (source, attempt))
    updated = ledger.db.execute(f"UPDATE {TABLE} SET replacement_attempt_id=NULL WHERE source_attempt_id=? "
                                "AND replacement_attempt_id=?", (source, attempt))
    if updated.rowcount != 1:
        raise ValueError(UNSENT_UNVERIFIED)


def recollect_directory_page(province, attempt, *, approval, source_sha256, record, after_unsent=None,
                             after_rejected=None, rejected_sha256=None):
    from .browser.observation import province_owner
    from .ledger import Ledger, validate_ledger_path
    from .production_quarantine import _stopped_worker, _unchanged_ledger
    from .province_registry import registration
    from .state import StateStore

    if not registration(province.id).production_directory_ownership:
        raise ValueError(DENIED)
    if not approval.strip():
        raise ValueError("approval_required")
    invalid_args = "directory_page_recollection_arguments_invalid"
    if (type(attempt) is not int or not 0 < attempt < 2**63 or not ownership.is_digest(source_sha256)
            or after_unsent is not None and (type(after_unsent) is not int or not attempt < after_unsent < 2**63)):
        raise ValueError(invalid_args)
    rejected = None
    if after_rejected is not None:
        if (after_unsent is not None or type(after_rejected) is not int or not attempt < after_rejected < 2**63
                or not ownership.is_digest(rejected_sha256)):
            raise ValueError(invalid_args)
        rejected = (after_rejected, rejected_sha256)
    elif rejected_sha256 is not None:
        raise ValueError(invalid_args)
    instance = Path(province.instance()).resolve()
    path = instance / "ledger.sqlite3"
    if not path.is_file() or path.is_symlink():
        raise ValueError("production_handoff_required")
    validate_ledger_path(path)
    with province_owner(province.id, create=False), _stopped_worker(instance):
        state = StateStore(instance / "state")
        province = copy(province)
        province.extra_scopes = state.read("discovered_options", {}) or {}
        with _unchanged_ledger(path) as ledger:
            facts, retry = _grant_facts(ledger, province, instance, attempt, source_sha256, after_unsent, rejected)
        with closing(Ledger(path)) as ledger, ledger.db:
            ledger.db.execute("BEGIN IMMEDIATE")
            if _grant_facts(ledger, province, instance, attempt, source_sha256, after_unsent, rejected) != (facts, retry):
                raise ValueError("directory_page_recollection_evidence_changed")
            operation = record()
            if retry is None:
                ledger.db.execute(SCHEMA)
                ledger.db.execute(
                    f"INSERT INTO {TABLE}(source_attempt_id,dataset,period,scope,page,identity_key,source_sha256,spec_sha256,"
                    "review_sha256,request_sha256,request_run,request_sequence,approval,granted_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (*facts.values(), approval, ledger.clock()))
            elif rejected is not None:
                receipt = {**retry, "code_sha": operation["code_sha"], "code_sha_source": operation["code_sha_source"],
                           "granted_at": ledger.clock()}
                ledger.db.execute(REJECTED_REAUTHORIZATION_SCHEMA)
                ledger.db.execute(f"INSERT INTO {REJECTED_REAUTHORIZATIONS} VALUES(?,?,?,?,?)",
                                  (attempt, after_rejected, canonical(receipt).decode(), approval, receipt["granted_at"]))
                facts["rejected_reauthorization"] = receipt
            else:
                receipt = {**retry, "granted_at": ledger.clock()}
                ledger.db.execute(REAUTHORIZATION_SCHEMA)
                ledger.db.execute(
                    f"INSERT INTO {REAUTHORIZATIONS}(source_attempt_id,unsent_attempt_id,number,target_path,reason,"
                    "request_ledger_sha256,navigation_requests,target_aborts,approval,granted_at) "
                    "VALUES (:source_attempt_id,:unsent_attempt_id,:number,:target_path,:reason,"
                    ":request_ledger_sha256,:navigation_requests,:target_aborts,:approval,:granted_at)",
                    {**receipt, "source_attempt_id": attempt, "approval": approval})
                facts["reauthorization"] = receipt
            if retry is not None:
                # The receipt keeps the previous claim when this slot opens for one new attempt.
                ledger.db.execute(f"UPDATE {TABLE} SET replacement_attempt_id=NULL WHERE source_attempt_id=?", (attempt,))
            if after_unsent is None:
                ledger.db.execute("UPDATE tasks SET status='pending',reason=?,updated_at=? WHERE (dataset,period,scope)=(?,?,?)",
                                  (AUTHORIZED, ledger.clock(), facts["dataset"], facts["period"], facts["scope"]))
        return {**facts, "outcome": "authorized"}


def authorize_attempt(ledger, kind, dataset, period, attempt_scope, identity, source, handoff):
    """Check inside Ledger.begin, before inserting or sending the replacement attempt."""
    from .production import pending_requests

    if (kind != "collect" or handoff is None or identity is None or identity.operation != "query"
            or identity.period != {"kind": "snapshot", "label": period}
            or (identity.province, identity.account_alias, identity.dataset) !=
            (handoff["province"], handoff["account_alias"], dataset) or not ledger._table_exists(TABLE)):
        raise ValueError(DENIED)
    grant = ledger.db.execute(f"SELECT * FROM {TABLE} WHERE source_attempt_id=?", (source,)).fetchone()
    entry = attempt_entry(ledger, source)
    manual = _rejected_grant(ledger, source)
    rejected_attempt = manual["rejected_attempt_id"] if manual else None
    if (grant is None or entry is None or grant["replacement_attempt_id"] is not None
            or (grant["dataset"], grant["period"], grant["page"], grant["identity_key"]) !=
            (dataset, period, identity.page, identity.key)
            or attempt_scope != collection_page_scope(grant["scope"], grant["page"])
            or (entry["dataset"], entry["period"], entry["scope"], entry["identity_key"], entry["identity_json"]) !=
            (dataset, period, attempt_scope, identity.key, canonical(identity.document()).decode())
            or (entry["kind"], entry["outcome"], entry["http_status"]) != ("collect", "failed", 200)
            or not _only_consumptions(ledger, entry, rejected_attempt)):
        raise ValueError(DENIED)
    task = ledger.task(dataset, period, grant["scope"])
    wire = ledger.db.execute("SELECT * FROM production_requests WHERE run=? AND sequence=?",
                             (grant["request_run"], grant["request_sequence"])).fetchone()
    if (task is None or (task["status"], task["reason"], task["artifact_sha256"]) != ("pending", AUTHORIZED, None)
            or wire is None or ownership.sha(canonical(dict(wire))) != grant["request_sha256"]):
        raise ValueError(DENIED)
    if _replacement_sends(ledger, entry, wire["path"]) >= MAX_REPLACEMENT_SENDS:
        raise ValueError(REPLACEMENT_SEND_LIMIT)
    if (guard := _guard_recovery(ledger, source)) is not None:
        released = guard["guard_attempt_id"]
        if (not ledger.db.execute("SELECT 1 FROM released_attempts WHERE attempt_id=?", (released,)).fetchone()
                or ledger.db.execute("SELECT 1 FROM production_requests WHERE attempt_id=? LIMIT 1", (released,)).fetchone()):
            raise ValueError(DENIED)
    try:
        review_sha = _rejection(ledger, entry, grant["scope"], grant["source_sha256"])
    except ValueError:
        raise ValueError(DENIED) from None
    if review_sha != grant["review_sha256"]:
        raise ValueError(DENIED)
    if manual is not None:
        if ledger.unsettled() or pending_requests(ledger):
            raise ValueError(DENIED)
        try:
            _require_continuation()
            receipt = json.loads(manual["receipt_json"])
            _, evidence = _rejected_replacement(ledger, entry, grant["scope"], rejected_attempt,
                                                receipt["rejected_sha256"], wire["path"], wire["method"])
            if receipt["continuation_capability"] != NATIVE_CONTINUATION or any(
                    receipt[key] != value for key, value in evidence.items()):
                raise ValueError(DENIED)
        except (KeyError, TypeError, ValueError, RecursionError):
            raise ValueError(DENIED) from None
    if last := _last_reauthorization(ledger, source):
        if ledger.unsettled() or pending_requests(ledger):
            raise ValueError(DENIED)
        try:
            _, evidence = _replacement_evidence(ledger, handoff["province"], entry,
                                                last["unsent_attempt_id"], last["target_path"])
        except ValueError:
            raise ValueError(DENIED) from None
        if any(last[key] != value for key, value in evidence.items()):
            raise ValueError(DENIED)


def claim(ledger, source, attempt):
    ledger.db.execute(f"UPDATE {TABLE} SET replacement_attempt_id=? WHERE source_attempt_id=?", (attempt, source))


class SnapshotContinuity:
    """Compare source totals and unique record IDs in the site's page order."""

    def __init__(self, pagination):
        self.pagination = pagination
        self.total = None
        self.guids = set()
        self.pages = []

    def add(self, raw, page, count):
        pagination = self.pagination
        value = json.loads(raw, object_pairs_hook=ownership._json_fields)
        container = paging.get_path(value, pagination["records"].rpartition(".")[0])
        total = paging.get_path(value, pagination["total"])
        rows = paging.get_path(value, pagination["records"])
        size = pagination.get("page_size", 20)
        first = paging.first_page(pagination)
        if (page != first + len(self.pages)
                or not isinstance(container, dict) or type(container.get("pageNum")) is not int or container["pageNum"] != page
                or type(container.get("pageSize")) is not int or container["pageSize"] != size
                or type(total) is not int or not isinstance(rows, list) or count != len(rows)
                or not 0 <= page - first <= (total - 1) // size
                or count != min(size, total - (page - first) * size)
                or (self.total is not None and self.total != total)):
            raise ValueError("directory_snapshot_page_metadata_mismatch")
        keys = [row.get("guid") if isinstance(row, dict) else None for row in rows]
        if any(not isinstance(key, str) or not key.strip() for key in keys):
            raise ValueError("directory_snapshot_record_identity_missing")
        unique = set(keys)
        if len(unique) != len(keys) or not self.guids.isdisjoint(unique):
            raise ValueError("directory_snapshot_record_repeated")
        self.total = total
        self.guids.update(unique)
        self.pages.append({"page": page, "sha256": ownership.sha(raw), "records": count})


def review_continuity(ledger, instance, spec, rule, entry, scope, page, raw, configuration_attempt, *, replacement=False):
    """Prove the exact retained prefix for an offline review or reuse."""
    from .production_recheck import formal_page_attempt

    identity = json.loads(entry["identity_json"], object_pairs_hook=ownership._json_fields)
    province, account = identity["province"], identity["account_alias"]
    pagination = spec.request["pagination"]
    first = paging.first_page(pagination)
    if not first < page < first + pagination.get("max_pages", 500):
        raise ValueError("directory_snapshot_review_page_outside_limit")
    continuity = SnapshotContinuity(pagination)
    anchor_in_prefix = configuration_attempt == entry["id"]
    for number in range(first, page):
        peer = task_identity(province, account, spec, entry["period"], scope, page=number)
        slot = collection_page_scope(scope, number)
        if (reviewed := ownership.reviewed_page(ledger, peer)) is not None:
            prior, digest = read_attempt_original(instance, province, dict(reviewed), quarantined=True)
        else:
            prior_attempt = formal_page_attempt(ledger.db, peer.key)
            reviewed = attempt_entry(ledger, prior_attempt["id"]) if prior_attempt is not None else None
            if reviewed is None or (reviewed["outcome"], reviewed["http_status"]) != ("success", 200):
                raise ValueError("directory_snapshot_review_prefix_missing")
            prior, digest = read_attempt_original(instance, province, dict(reviewed), quarantined=False)
            anchor = ownership.wire_proof(ledger, reviewed["id"], digest) or {}
            if (anchor.get("path"), anchor.get("mode"), anchor.get("response_column_sha256"), anchor.get("query_model_sha256")) != (
                    rule.path, ownership.RESPONSE_PINNED, rule.response_sha256, rule.query_model_sha256):
                raise ValueError("directory_snapshot_review_prefix_unverified")
        if ((reviewed["dataset"], reviewed["period"], reviewed["scope"], reviewed["identity_json"]) !=
                (entry["dataset"], entry["period"], slot, canonical(peer.document()).decode()) or reviewed["id"] >= entry["id"]):
            raise ValueError("directory_snapshot_review_prefix_unverified")
        anchor_in_prefix |= reviewed["id"] == configuration_attempt
        archived = instance / "original" / spec.id / entry["period"] / slot / (digest + ".json")
        if archived.resolve() != archived or not archived.is_file() or archived.read_bytes() != prior:
            raise ValueError("directory_snapshot_review_prefix_unverified")
        envelope = json.loads(prior, object_pairs_hook=ownership._json_fields)
        rows = paging.get_path(envelope, rule.rows_path)
        if (replacement and classify_envelope(envelope, 200) or not isinstance(rows, list) or not rows
                or not all(ownership._column_matches(row, rule.row_field, rule.response_sha256) for row in rows)):
            raise ValueError("directory_snapshot_review_prefix_unverified")
        continuity.add(prior, number, len(rows))
    if not anchor_in_prefix:
        raise ValueError("directory_snapshot_review_prefix_unverified")
    rows = paging.get_path(json.loads(raw, object_pairs_hook=ownership._json_fields), rule.rows_path)
    if not isinstance(rows, list):
        raise ValueError("directory_snapshot_page_metadata_mismatch")
    continuity.add(raw, page, len(rows))
    return ownership.sha(canonical(continuity.pages))
