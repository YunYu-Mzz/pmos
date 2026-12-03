"""Offline review of pending Jilin tasks against consumed sampling and formal identities."""
from collections import defaultdict
from contextlib import closing
from copy import copy
import hashlib
import json
import re

from . import paging, production_recheck as rechecks
from .browser.observation import province_owner
from .contracts import canonical, normalized_period
from .engine import Engine, collection_page_scope, document_identity, task_identity
from .ledger import Ledger, validate_ledger_path
from .production import legacy_conflict, pending_requests
from .production_handoff import ensure_receipt, validate_scope
from .production_jilin_retained import retained_page, retained_period, save_retained_period
from .production_quarantine import _stopped_worker, _unchanged_ledger
from .sampling_decoders import load_decoder
from .state import StateStore, now_iso

IDENTITY = "consumed_identity_requires_review"
FILE = "consumed_file_requires_review"
CONSUMED = {IDENTITY, FILE}
FORMAL = "a.kind IN ('collect','sample') AND a.outcome!='not_sent' AND a.id NOT IN (SELECT attempt_id FROM released_attempts)"
RECEIPTS = """
CREATE TABLE IF NOT EXISTS production_consumed_reviews(
    block_sha256 TEXT PRIMARY KEY, approval TEXT NOT NULL, receipt_json TEXT NOT NULL)
"""


def _indexes(db):
    pages, legacy, formal, coordinates = defaultdict(set), defaultdict(list), defaultdict(list), defaultdict(list)
    for row in db.execute("SELECT identity_key,identity_json,legacy_key,state FROM legacy_records WHERE consumed=1"):
        legacy[row["identity_key"]].append(row)
        if row["identity_key"] is not None:
            value = json.loads(row["identity_json"])
            pages[value["dataset"], canonical(value["period"])].add(value["page"])
    for row in db.execute("SELECT a.id,a.dataset,a.period,a.scope,a.outcome,i.identity_key,i.identity_json FROM attempts a "
                          "LEFT JOIN attempt_identities i ON i.attempt_id=a.id WHERE " + FORMAL):
        coordinates[row["dataset"], row["period"], row["scope"]].append(row)
        if row["identity_key"] is not None:
            formal[row["identity_key"]].append(row)
            value = json.loads(row["identity_json"])
            pages[value["dataset"], canonical(value["period"])].add(value["page"])
    return pages, legacy, formal, coordinates


def _empty_recheck(ledger, instance, identity, spec):
    row, _ = rechecks.source_page(ledger, identity)
    path = instance / "samples" / row["path"]
    if (not path.is_relative_to(instance / "samples") or path.resolve() != path or not path.is_file()
            or hashlib.sha256(path.read_bytes()).hexdigest() != row["sha256"]):
        raise ValueError("production_sample_recheck_original_mismatch")
    if rechecks.recorded_attempt(ledger.db, identity.key):
        return "review_spent_recheck"
    return "period_recheck" if rechecks.has_period_matcher(spec) else "held_missing_matcher"


def _matches(ledger, instance, province, account, spec, task, decoder, indexes, cursor):
    pages, legacy, formal, coordinates, coordinate_pages, files = indexes
    dataset, period, scope = task["dataset"], task["period"], task["scope"]
    document = spec.documents and scope
    pagination = spec.request.get("pagination") if not document else None
    if pagination:
        normalized = canonical(normalized_period({"kind": spec.period["kind"], "label": period}))
        first = paging.first_page(pagination)
        possible = pages.get((dataset, normalized), set()) | coordinate_pages.get((dataset, period, scope), set())
        selected = sorted(page for page in possible if page is not None and first <= page < first + pagination.get("max_pages", 500))
        if not selected:
            return spec, [], None
        sizes = ledger.page_sizes(dataset, period)
        if len(sizes) > 1:
            raise ValueError("consumed_review_mixed_page_sizes")
        size = sizes[0] if sizes else None
        if cursor and (cursor["dataset"], cursor["period"], cursor["scope"]) == (dataset, period, scope):
            size = cursor.get("page_size") or size
        spec = Engine._sized(spec, size)
    else:
        selected = [None]
    result = []
    for page in selected:
        if document:
            item = ledger.item(dataset, period, scope)
            if item is None:
                continue
            identity = document_identity(province.id, account, spec, item)
        else:
            identity = task_identity(province.id, account, spec, period, scope, page=page)
        old = legacy.get(identity.key, ())
        attempt_scope = collection_page_scope(scope, page) if page is not None else scope
        official = {row["id"]: row for row in (*formal.get(identity.key, ()), *coordinates.get((dataset, period, attempt_scope), ()))}
        file = files.get(identity.file_key)
        if not (old or official or file):
            continue
        row = {"page": page, "sampling": [{"ref": r["legacy_key"], "status": r["state"]} for r in old],
               "formal": [{"attempt": r["id"], "status": r["outcome"]} for r in official.values()]}
        if file:
            row["file_tombstone"] = file["source_ref"]
        row["code"] = IDENTITY if old or official else FILE
        match = None
        if page is not None:
            try:
                # A different current identity with the same historical coordinates
                # cannot be repaired by interpreting it as the current request.
                if any(attempt["identity_key"] != identity.key for attempt in official.values()):
                    raise ValueError("formal_collection_coordinates_consumed")
                kept = retained_page(ledger, instance, identity, spec, period, decoder)
                if kept is not None:
                    match = "retained"
                elif old and not official and rechecks.needs_period_recheck(spec.period["kind"], identity.operation, old[0]["state"]):
                    # Some old empty attempts had no bound original at handoff.
                    if ledger.db.execute("SELECT 1 FROM production_sample_pages WHERE identity_key=?", (identity.key,)).fetchone():
                        match = _empty_recheck(ledger, instance, identity, spec)
            except (OSError, ValueError) as error:
                row["evidence_error"] = str(error) if re.fullmatch(r"[a-z][a-z0-9_]*", str(error)) else "retained_evidence_error"
        if match is None:
            source = legacy_conflict(ledger, identity, period=period, scope=scope, code=row["code"])
            if source is not None and not row.get("evidence_error"):
                match = "isolate"
            elif page is None and not official and (old or file and ledger.legacy_file_tombstone(identity.file_key)):
                # This is the standard nonpaginated migration skip path.
                match = "legacy_skip"
            else:
                match = "review"
        row["action"] = match
        result.append(row)
    if not result or not pagination or not any(row["action"] == "retained" for row in result):
        return spec, result, None
    if any(row["action"].startswith("review") for row in result):
        return spec, result, None
    try:
        complete = retained_period(ledger, instance, province.id, account, spec, period, scope, decoder)
    except (OSError, ValueError):
        # A partial or inconsistent page set never becomes a completed task.
        complete = None
    return spec, result, complete


def scan_pending(ledger, province, instance, cursor=None):
    handoff = ensure_receipt(ledger, province)
    specs = validate_scope(province, handoff["scope"])
    decoder = load_decoder(province.id)
    db = ledger.db
    pages, legacy, formal, coordinates = _indexes(db)
    coordinate_pages = defaultdict(set)
    for dataset, period, attempt_scope in coordinates:
        scope, _, suffix = attempt_scope.rpartition(".")
        if re.fullmatch(r"p[0-9]{4,}", suffix):
            coordinate_pages[dataset, period, scope].add(int(suffix[1:]))
    files = {row["file_key"]: row for row in db.execute("SELECT * FROM file_tombstones")}
    indexes = pages, legacy, formal, coordinates, coordinate_pages, files
    tasks = db.execute("SELECT dataset,period,scope FROM tasks WHERE status='pending' ORDER BY dataset,period,scope").fetchall()
    records, work = [], []
    for task in tasks:
        if task["dataset"] not in handoff["scope"]:
            continue
        spec, matches, complete = _matches(ledger, instance, province, handoff["account_alias"], specs[task["dataset"]],
                                           task, decoder, indexes, cursor)
        if not matches:
            continue
        action = "reuse_during_collection"
        if any(row["action"].startswith("review") for row in matches):
            action = "review"
        elif complete is not None:
            action = "assemble"
        elif any(row["action"] == "isolate" for row in matches):
            action = "isolate"
        entry = {**dict(task), "action": action, "matches": matches}
        if action == "assemble":
            entry.update(pages=len(complete["pages"]), records=complete["records"])
            work.append((entry, spec, complete))
        elif action == "isolate":
            entry["reason"] = "isolated:" + next(row["code"] for row in matches if row["action"] == "isolate")
            work.append((entry, spec, None))
        records.append(entry)
    overview = {"pending_scanned": len(tasks), "approved_datasets": len(handoff["scope"]),
                "legacy_consumed": sum(map(len, legacy.values())), "formal_consumed": sum(map(len, coordinates.values())),
                "file_tombstones": len(files), "tasks": records}
    return overview, work


def _reviewable_block(block, cursor, overview):
    if block is None:
        return False
    reason, dataset = block.get("reason"), block.get("dataset")
    if (reason not in CONSUMED or block.get("category") != "unknown"
            or not dataset or block.get("http_status") is not None or block.get("business_status") is not None):
        return False
    matching = [task for task in overview["tasks"] if task["dataset"] == dataset and task["action"] in ("isolate", "assemble")
                and any(row["code"] == reason and row["action"] == "isolate" for row in task["matches"])]
    if cursor and cursor["dataset"] == dataset:
        matching = [task for task in matching if (cursor["period"], cursor["scope"]) == (task["period"], task["scope"])
                    and any(row["page"] == cursor["page"] and row["action"] == "isolate" and row["code"] == reason
                            for row in task["matches"])]
    return len(matching) == 1


def reconcile_consumed(province, *, dry_run, approval=None, record=None):
    if province.id != "jilin" or (not dry_run and (not isinstance(approval, str) or not approval.strip())):
        raise ValueError("production_consumed_review_approval_required")
    instance = province.instance().resolve()
    path = instance / "ledger.sqlite3"
    if path.is_symlink() or not path.is_file():
        raise ValueError("production_handoff_required")
    validate_ledger_path(path)
    with province_owner(province.id, create=False), _stopped_worker(instance):
        state = StateStore(instance / "state")
        province = copy(province)
        province.extra_scopes = state.read("discovered_options", {}) or {}
        block = state.blocked()
        cursor = state.read("page_cursor")
        with _unchanged_ledger(path) as ledger:
            if ledger.unsettled() or pending_requests(ledger):
                raise ValueError("production_unsettled_requires_review")
            overview, work = scan_pending(ledger, province, instance, cursor)
        can_clear = _reviewable_block(block, cursor, overview)
        if dry_run:
            return {**overview, "dry_run": True, "can_clear_block": can_clear}
        if any(task["action"] == "review" for task in overview["tasks"]):
            raise ValueError("production_consumed_requires_separate_review")
        block_sha = hashlib.sha256(canonical(block)).hexdigest() if block else None
        with closing(Ledger(path)) as ledger, ledger.db:
            ledger.db.execute("BEGIN IMMEDIATE")
            if state.blocked() != block or state.read("page_cursor") != cursor or ledger.unsettled() or pending_requests(ledger):
                raise ValueError("production_consumed_review_changed")
            ledger.db.execute(RECEIPTS)
            prior = (ledger.db.execute("SELECT approval,receipt_json FROM production_consumed_reviews WHERE block_sha256=?",
                                       (block_sha,)).fetchone() if block_sha else None)
            if prior is not None:
                if prior["approval"] != approval:
                    raise ValueError("production_consumed_review_approval_changed")
                receipts = json.loads(prior["receipt_json"])
            else:
                if block and not can_clear:
                    raise ValueError("production_consumed_block_not_matched")
                if record is not None:
                    record(instance=instance)
                receipts = []
                for entry, spec, complete in work:
                    dataset, period, scope = (entry[key] for key in ("dataset", "period", "scope"))
                    task = ledger.task(dataset, period, scope)
                    if task is None or task["status"] != "pending" or task["artifact_sha256"] is not None:
                        raise ValueError("production_consumed_task_changed")
                    if complete is not None:
                        result = save_retained_period(ledger, instance, province.id, spec, period, scope, complete)
                    else:
                        ledger.settle_task(dataset, period, "failed", scope=scope, reason=entry["reason"])
                        result = {"outcome": "failed"}
                    receipts.append({**entry, **result})
                if block_sha:
                    ledger.db.execute("INSERT INTO production_consumed_reviews VALUES(?,?,?)",
                                      (block_sha, approval, canonical(receipts).decode()))
        if cursor and any(tuple(cursor[key] for key in ("dataset", "period", "scope")) ==
                          tuple(item[key] for key in ("dataset", "period", "scope")) for item in receipts):
            state.remove("page_cursor")
        state.event("production_consumed_reviewed", approval=approval, block_sha256=block_sha, tasks=receipts)
        if block:
            state.clear_block(block["reason"])
        return {"reviewed_at": now_iso(), "pending_scanned": overview["pending_scanned"], "reviewed": receipts,
                "block_cleared": block["reason"] if block else None}
