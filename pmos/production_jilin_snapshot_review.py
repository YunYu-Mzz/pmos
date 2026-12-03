"""Review the two approved Jilin snapshot corrections from November 23."""

from contextlib import closing
import json

from .contracts import canonical
from .engine import Engine, collection_page_scope, task_identity
from .ledger import Ledger
from .production import JILIN_MENU_COOLDOWN_SECONDS, pending_requests
from .production_handoff import ensure_receipt, validate_scope
from .production_jilin_recollect import (PUBLICATION_RESIZE_ATTEMPT, SECURITY_RESIZE_SOURCE,
                                         SECURITY_RESIZE_SIZE, request_fingerprint)
from .production_jilin_retained import _verify_original
from .production_jilin_review import REVIEW_RECEIPTS, _companion_receipt, _jsonl
from .production_quarantine import _unchanged_ledger
from .state import now_iso


PERIOD = "2026-11-23"
PUBLICATION_ATTEMPT = 36736
PUBLICATION_UNSENT = 36958
SECURITY_FIRST_ATTEMPT = 16488
SECURITY_OLD_PAGES = 75
SECURITY_OLD_TOTAL = 749


def _ready(ledger, state):
    if (state.blocked() or state.read("page_cursor") or ledger.unsettled() or pending_requests(ledger)):
        raise ValueError("snapshot_review_requires_settled_boundary")


def _records(root, dataset, scopes):
    records = {}
    for _, item in _jsonl(root / "manifest.jsonl"):
        if (item.get("dataset"), item.get("period")) != (dataset, PERIOD) or item.get("scope") not in scopes:
            continue
        scope = item["scope"]
        if scope in records:
            raise ValueError("snapshot_review_original_not_unique")
        records[scope] = item
    if records.keys() != scopes:
        raise ValueError("snapshot_review_original_missing")
    return records


def validate_security_resize(ledger, instance, province, state):
    dataset = "JL282"
    _ready(ledger, state)
    handoff = ensure_receipt(ledger, province)
    spec = validate_scope(province, [dataset])[dataset]
    if (dataset not in handoff["scope"] or spec.period["kind"] != "snapshot" or spec.scopes or spec.documents
            or spec.request["pagination"]["page_size"] != SECURITY_RESIZE_SIZE
            or (state.read("dataset_holds") or {}).get(dataset)):
        raise ValueError("snapshot_resize_scope_mismatch")
    old_spec = Engine._sized(spec, 10)
    originals = instance / "original"
    responses = instance / "responses"
    old_scopes = {collection_page_scope("", page) for page in range(1, SECURITY_OLD_PAGES + 1)}
    response_scopes = {f"attempt_{number}" for number in range(SECURITY_FIRST_ATTEMPT, SECURITY_RESIZE_SOURCE + 1)}
    old_records = _records(originals, dataset, old_scopes)
    reply_records = _records(responses, dataset, response_scopes)
    attempts = ledger.db.execute(
        "SELECT a.id,a.scope,a.outcome,a.http_status,i.identity_key,i.identity_json FROM attempts a "
        "JOIN attempt_identities i ON i.attempt_id=a.id WHERE a.dataset=? AND a.period=? AND a.kind='collect' "
        "AND a.outcome!='not_sent' AND a.finished_at>=a.started_at ORDER BY a.id", (dataset, PERIOD)).fetchall()
    if len(attempts) != SECURITY_OLD_PAGES:
        raise ValueError("snapshot_resize_attempts_mismatch")
    saved_pages = []
    for page, old in enumerate(attempts, 1):
        number = SECURITY_FIRST_ATTEMPT + page - 1
        scope = collection_page_scope("", page)
        identity = task_identity(province.id, handoff["account_alias"], old_spec, PERIOD, page=page)
        if tuple(old) != (number, scope, "success", 200, identity.key, canonical(identity.document()).decode()):
            raise ValueError("snapshot_resize_attempts_mismatch")
        reply_scope = f"attempt_{number}"
        raw = _verify_original(originals, old_records[scope], identity, scope)
        if raw != _verify_original(responses, reply_records[reply_scope], identity, reply_scope):
            raise ValueError("snapshot_resize_original_mismatch")
        data = json.loads(raw)["data"]
        count = min(10, SECURITY_OLD_TOTAL - 10 * (page - 1))
        if ((data["current"], data["size"], data["total"], data["pages"], len(data["records"]))
                != (page, 10, SECURITY_OLD_TOTAL, SECURITY_OLD_PAGES, count)
                or old_records[scope]["records"] != count):
            raise ValueError("snapshot_resize_original_mismatch")
        saved_pages.append({"page": page, "identity_key": identity.key, "sha256": old_records[scope]["sha256"],
                            "records": count})
    keys = [task_identity(province.id, handoff["account_alias"], spec, PERIOD, page=page).key for page in range(1, 5)]
    task = ledger.task(dataset, PERIOD, "")
    if (any(ledger.consumed_identity(key) for key in keys) or task is None
            or (task["status"], task["reason"], task["artifact_sha256"])
            != ("saved", "pages=75,records=749", saved_pages[-1]["sha256"])):
        raise ValueError("snapshot_resize_task_mismatch")
    return {"attempt": SECURITY_RESIZE_SOURCE, "dataset": dataset, "period": PERIOD, "scope": "",
            "attempt_scope": "p0075", "snapshot_resize": True, "decision": "recollect-day",
            "previous_status": "saved", "reason": task["reason"], "reported_total": SECURITY_OLD_TOTAL,
            "next_page": SECURITY_OLD_PAGES + 1, "page_size": SECURITY_RESIZE_SIZE, "saved_pages": saved_pages,
            "request_fingerprint": request_fingerprint(spec), "resize_identity_keys": keys}


def _publication_entry(ledger, instance, province, state, attempt):
    dataset, source = "JL450", PUBLICATION_RESIZE_ATTEMPT
    _ready(ledger, state)
    handoff = ensure_receipt(ledger, province)
    spec = validate_scope(province, [dataset])[dataset]
    plan = ledger.db.execute("SELECT * FROM jilin_day_recollections WHERE source_attempt_id=?", (source,)).fetchone()
    receipt = _companion_receipt(ledger, PUBLICATION_ATTEMPT)
    task = ledger.task(dataset, PERIOD, "")
    reason = "jilin_category_missing"
    hold = (state.read("dataset_holds") or {}).get(dataset) or {}
    attempts = ledger.db.execute(
        "SELECT a.id,a.scope,a.outcome,a.http_status,a.reason,r.page,r.records,r.reported_total,r.received_sha256,a.finished_at "
        "FROM attempts a JOIN jilin_day_recollection_attempts r ON r.attempt_id=a.id WHERE r.source_attempt_id=? "
        "AND a.dataset=? AND a.period=? AND a.finished_at>=a.started_at AND a.id>=? ORDER BY a.id",
        (source, dataset, PERIOD, PUBLICATION_ATTEMPT)).fetchall()
    if (attempt != PUBLICATION_UNSENT or plan is None or task is None or receipt is None or len(attempts) != 2
            or tuple(attempts[1])[:9] != (attempt, "p0001", "not_sent", None, reason, 1, None, None, None)
            or tuple(attempts[0])[:8] != (PUBLICATION_ATTEMPT, "p0001", "success", 200, None, 1, 14, 14)
            or (plan["dataset"], plan["period"], plan["scope"], plan["status"]) != (dataset, PERIOD, "", "isolated")
            or (task["status"], task["reason"], task["artifact_sha256"]) != ("failed", "isolated:" + reason, None)
            or (hold.get("reason"), hold.get("status")) != (reason, "paused")
            or ledger.db.execute("SELECT 1 FROM production_requests WHERE attempt_id=? AND charged=1", (attempt,)).fetchone()):
        raise ValueError("snapshot_restore_not_eligible")
    prior = json.loads(receipt["entry_json"])
    digest = attempts[0]["received_sha256"]
    if (prior["previous_artifact_sha256"] != digest or prior["plan"] != json.loads(plan["entry_json"])
            or prior["decision"] != "recollect-day" or prior["previous_authorization"]["entry"]["native_page_size"] != 50):
        raise ValueError("snapshot_restore_receipt_mismatch")
    identity = task_identity(province.id, handoff["account_alias"], Engine._sized(spec, 50), PERIOD, page=1)
    originals, responses = instance / "original", instance / "responses"
    original, = (item for _, item in _jsonl(originals / "manifest.jsonl")
                 if item.get("recollection_attempt_id") == PUBLICATION_ATTEMPT)
    response_scope = f"attempt_{PUBLICATION_ATTEMPT}"
    response = _records(responses, dataset, {response_scope})[response_scope]
    raw = _verify_original(originals, original, identity, "p0001", digest=digest)
    proof = response.get("jilin_snapshot_page", {})
    if (raw != _verify_original(responses, response, identity, response_scope, digest=digest)
            or tuple(proof.get(key) for key in ("identity_key", "attempt_id", "page_number", "page_size",
                                                "records", "reported_total", "sha256"))
            != (identity.key, PUBLICATION_ATTEMPT, 1, 50, 14, 14, digest)):
        raise ValueError("snapshot_restore_original_mismatch")
    return {"attempt": attempt, "dataset": dataset, "period": PERIOD, "scope": "", "decision": "restore-recollection",
            "source_attempt_id": source, "restored_attempt": PUBLICATION_ATTEMPT, "sha256": digest,
            "previous_status": "failed", "superseded_plan": json.loads(plan["entry_json"]),
            "restored_authorization": prior["previous_authorization"], "previous_hold": hold,
            "cooldown_until": attempts[1]["finished_at"] + JILIN_MENU_COOLDOWN_SECONDS}


def restore_publication(path, province, state, attempt, approval, record):
    with _unchanged_ledger(path) as ledger:
        entry = _publication_entry(ledger, path.parent, province, state, attempt)
    with closing(Ledger(path)) as ledger, ledger.db:
        ledger.db.execute("BEGIN IMMEDIATE")
        if _companion_receipt(ledger, attempt) or _publication_entry(ledger, path.parent, province, state, attempt) != entry:
            raise ValueError("snapshot_restore_changed")
        record()
        entry["at"] = now_iso()
        ledger.db.execute(REVIEW_RECEIPTS)
        ledger.db.execute("INSERT INTO jilin_attempt_reviews VALUES (?,?,?)", (attempt, canonical(entry).decode(), approval))
        original = entry["restored_authorization"]
        ledger.db.execute("UPDATE jilin_day_recollections SET status='completed',entry_json=?,approval=?,finished_at=? "
                          "WHERE source_attempt_id=?", (canonical(original["entry"]).decode(), original["approval"],
                                                        original["finished_at"], entry["source_attempt_id"]))
        ledger.settle_task(entry["dataset"], PERIOD, "saved", sha256=entry["sha256"], reason="pages=1,records=14")
        with state.edit_dataset_holds() as holds:
            if holds.get(entry["dataset"]) != entry["previous_hold"]:
                raise ValueError("snapshot_restore_hold_changed")
            holds[entry["dataset"]] = {**entry["previous_hold"], "attempt_id": attempt, "until": entry["cooldown_until"]}
    state.event("period_recollection_restored", approval=approval, **entry)
    return {"reviewed": entry, "task_status": "saved"}
