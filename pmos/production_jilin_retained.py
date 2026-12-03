"""Verify and archive complete Jilin periods from responses already on disk."""
import hashlib
import json
from pathlib import Path
import re

from . import paging, production_recheck as rechecks
from .archive import Archive
from .contracts import canonical, period_matches
from .engine import (Result, collection_page_scope, settle_collection_task, store_collection_result,
                     task_identity)
from .faults import Fault
from .production import _decode, collection_page_result
from .production_handoff import SOURCE
from .spec import scope_key
from .validate import Response, evaluate


def _supported(spec):
    return bool(spec.request.get("pagination", {}).get("total") and spec.documents is None
                and spec.response.get("kind", "json") == "json" and not spec.period.get("daily"))


def _manifest_records(root):
    manifest = root / "manifest.jsonl"
    try:
        if manifest.resolve() != manifest or not manifest.is_file():
            raise ValueError
        with manifest.open(encoding="utf-8") as stream:
            for line in stream:
                if not line.strip():
                    continue
                record = json.loads(line)
                if not isinstance(record, dict):
                    raise ValueError
                yield record
    except (OSError, ValueError):
        raise ValueError("jilin_retained_manifest_invalid") from None


def _manifest_entry(root, matches):
    records = [record for record in _manifest_records(root) if matches(record)]
    if len(records) != 1:
        raise ValueError("jilin_retained_manifest_entry_not_unique")
    return records[0]


def _response_manifest_entries(instance, attempts):
    expected = {f"attempt_{attempt['id']}" for attempt in attempts if attempt is not None}
    if not expected:
        return {}
    entries = {}
    for record in _manifest_records(instance / "responses"):
        scope = record.get("scope")
        if isinstance(scope, str) and scope in expected:
            if scope in entries:
                raise ValueError("jilin_retained_manifest_entry_not_unique")
            entries[scope] = record
    if entries.keys() != expected:
        raise ValueError("jilin_retained_manifest_entry_not_unique")
    return entries


def _verify_original(root, record, identity, scope, *, digest=None, relative=None):
    sha256, size, label = (record.get(key) for key in ("sha256", "size", "period"))
    if (record.get("province") != identity.province or record.get("dataset") != identity.dataset
            or not period_matches(label, identity.period["kind"], identity.document()["period"])
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", label) or ".." in label
            or record.get("scope", "") != scope or not isinstance(sha256, str)
            or not re.fullmatch(r"[a-f0-9]{64}", sha256) or type(size) is not int or size < 1):
        raise ValueError("jilin_retained_manifest_entry_mismatch")
    expected = Path(identity.dataset) / label / scope / (sha256 + ".json")
    if (record.get("path") != expected.as_posix() or (digest is not None and digest != sha256)
            or (relative is not None and relative != expected.as_posix())):
        raise ValueError("jilin_retained_manifest_entry_mismatch")
    path = root / expected
    try:
        if path.resolve() != path or not path.is_file() or path.stat().st_size != size:
            raise ValueError("jilin_retained_original_missing_or_invalid")
        raw = path.read_bytes()
    except OSError:
        raise ValueError("jilin_retained_original_missing_or_invalid") from None
    if len(raw) != size or hashlib.sha256(raw).hexdigest() != sha256:
        raise ValueError("jilin_retained_original_hash_mismatch")
    return raw


def _sample_page(ledger, instance, identity, scope, sample):
    rows = ledger.db.execute(
        "SELECT legacy_key,source_id,snapshot_sha256,identity_json,state FROM legacy_records "
        "WHERE identity_key=? AND consumed=1", (identity.key,)).fetchall()
    receipt = ledger.handoff() or {}
    if (len(rows) != 1 or sample["state"] not in ("saved", "empty")
            or (receipt.get("province"), receipt.get("account_alias")) != (identity.province, identity.account_alias)):
        raise ValueError("jilin_retained_sampling_identity_mismatch")
    row = rows[0]
    attempt = rechecks._source_attempt(row["legacy_key"])
    if (attempt is None or row["source_id"] != SOURCE or row["state"] != sample["state"]
            or row["identity_json"] != canonical(identity.document()).decode()
            or not any((item["source_id"], item["snapshot_sha256"]) == (SOURCE, row["snapshot_sha256"])
                       for item in receipt["snapshots"])):
        raise ValueError("jilin_retained_sampling_identity_mismatch")
    root = instance / "samples"
    receipt_scope = f"{scope}.p{identity.page}" if scope else f"p{identity.page}"
    record = _manifest_entry(root, lambda item: item.get("source_attempt_id") == attempt
                             or item.get("identity_key") == identity.key)
    if (record.get("acquisition") != "sampling_handoff" or record.get("identity_key") != identity.key
            or type(record.get("source_attempt_id")) is not int or record["source_attempt_id"] != attempt
            or ("page" in record and (type(record["page"]) is not int or record["page"] != identity.page))):
        raise ValueError("jilin_retained_sampling_identity_mismatch")
    raw = _verify_original(root, record, identity, receipt_scope, digest=sample["sha256"], relative=sample["path"])
    if (rechecks.needs_period_recheck(identity.period["kind"], identity.operation, sample["state"])
            and not rechecks.has_sampling_period_proof(identity.key, attempt, sample["sha256"])):
        return None
    return raw, sample["state"], record, 200


def _formal_page(ledger, instance, identity, period, scope, *, response_entries=None, attempt=None):
    if response_entries is None:
        attempt = rechecks.formal_page_attempt(ledger.db, identity.key)
    if attempt is None:
        return None
    row = ledger.db.execute(
        "SELECT a.*,i.identity_json FROM attempts a JOIN attempt_identities i ON i.attempt_id=a.id WHERE a.id=?",
        (attempt["id"],)).fetchone()
    if (not row or row["finished_at"] is None or type(row["http_status"]) is not int
            or not 200 <= row["http_status"] < 300 or row["identity_json"] != canonical(identity.document()).decode()
            or (row["dataset"], row["period"], row["scope"]) !=
               (identity.dataset, period, collection_page_scope(scope, identity.page))):
        raise ValueError("jilin_retained_formal_identity_mismatch")
    root = instance / "responses"
    attempt_scope = f"attempt_{attempt['id']}"
    record = (_manifest_entry(root, lambda item: item.get("scope") == attempt_scope)
              if response_entries is None else response_entries[attempt_scope])
    state = "saved" if attempt["outcome"] == "success" else "empty"
    if record.get("period") != period or record.get("outcome") != state:
        raise ValueError("jilin_retained_formal_identity_mismatch")
    raw = _verify_original(root, record, identity, attempt_scope)
    return (raw, state, {**record, "source_attempt_id": attempt["id"],
                         "period_rechecked": attempt["reason"] in (rechecks.PURPOSE, rechecks.EMPTY)}, row["http_status"])


def retained_page(ledger, instance, identity, spec, period, decoder):
    """Return a verified page, or None when it is missing or needs the live empty-page recheck."""
    if not _supported(spec) or identity.operation != "query" or identity.page is None:
        return None
    scope = scope_key({key: value for key, value in identity.dimensions.items() if key != "_page_size"})
    if identity.province != "jilin" or identity.key != task_identity(
            identity.province, identity.account_alias, spec, period, scope, page=identity.page).key:
        raise ValueError("jilin_retained_identity_mismatch")
    instance = Path(instance).resolve()
    sample = ledger.db.execute("SELECT path,sha256,state FROM production_sample_pages WHERE identity_key=?",
                               (identity.key,)).fetchone()
    source = None
    if sample is None or rechecks.needs_period_recheck(identity.period["kind"], identity.operation, sample["state"]):
        source = _formal_page(ledger, instance, identity, period, scope)
    if source is None and sample is not None:
        source = _sample_page(ledger, instance, identity, scope, sample)
    if source is None:
        return None
    raw, state, record, http_status = source
    response = Response(http_status, "application/json", raw)
    try:
        outcome = evaluate(spec.response, response)
        parsed = _decode(decoder, spec, period, identity.page, raw)
        result = Result(outcome, response, record=record, parsed=parsed)
        count, _ = collection_page_result(result, spec.request["pagination"], {"page": identity.page})
    except Fault as error:
        raise ValueError(error.code) from None
    if outcome.result != state or parsed.empty is not (not count) or len(parsed.rows) != count:
        raise ValueError("jilin_retained_page_outcome_mismatch")
    return result


def retained_period(ledger, instance, province_id, account, spec, period, scope, decoder):
    """Plan a complete, consecutive period without mutating the archive or ledger."""
    if province_id != "jilin" or not _supported(spec):
        return None
    pagination = spec.request["pagination"]
    cursor = {"page": paging.first_page(pagination)}
    pages = []
    while True:
        page = cursor["page"]
        identity = task_identity(province_id, account, spec, period, scope, page=page)
        result = retained_page(ledger, instance, identity, spec, period, decoder)
        if result is None:
            return None
        count, done = collection_page_result(result, pagination, cursor)
        pages.append({"page": page, "records": count, "result": result, "source": result.record})
        if done:
            break
        cursor["page"] += 1
    total = sum(page["records"] for page in pages)
    if total != cursor["reported_total"]:
        raise ValueError("jilin_retained_period_total_mismatch")
    empty_reason = None
    if not total:
        empty_reason = rechecks.EMPTY if pages[-1]["source"].get("period_rechecked") else "verified_empty_listing"
    return {"pages": pages, "records": total, "values": spec.scope_values(scope), "empty_reason": empty_reason}


def save_retained_period(ledger, instance, province_id, spec, period, scope, plan):
    """Use the collection archive path and settle alongside the caller's review receipt."""
    task = ledger.task(spec.id, period, scope)
    if (province_id != "jilin" or not ledger.db.in_transaction or not task
            or task["status"] != "pending" or task["artifact_sha256"] is not None):
        raise ValueError("jilin_retained_task_not_open")
    cursor = {"records": plan["records"], "pages": []}
    archive = Archive(Path(instance) / "original", province_id) if plan["records"] else None
    for page in plan["pages"]:
        source = page["source"]
        receipt = {"page": page["page"], "records": page["records"], "sha256": source["sha256"],
                   "source_attempt_id": source["source_attempt_id"]}
        if page["records"]:
            store_collection_result(archive, spec, period, scope, plan["values"], page["result"],
                                    page=page["page"], count=page["records"], acquisition="jilin_retained_period",
                                    source_attempt_id=source["source_attempt_id"], source_sha256=source["sha256"],
                                    source_acquisition=source["acquisition"])
        cursor["pages"].append(receipt)
    settle_collection_task(ledger, spec, period, scope, plan["pages"][-1]["result"], cursor=cursor,
                           empty_reason=plan["empty_reason"])
    return {"outcome": "saved" if cursor["records"] else "empty", **cursor,
            "artifact_sha256": cursor["pages"][-1]["sha256"] if cursor["records"] else None}
