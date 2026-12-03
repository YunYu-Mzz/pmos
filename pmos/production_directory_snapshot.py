"""Start a dated formal directory snapshot while preserving the old evidence."""
from contextlib import closing
from datetime import datetime
from pathlib import Path

from . import periods, platform, production_directory_recollect as recollect, production_ownership as ownership
from .contracts import canonical
from .engine import Engine, collection_page_scope, task_identity
from .ledger import CONSUMED_IDENTITY, CONSUMED_REFUSAL, Ledger, validate_ledger_path
from .production_handoff import ensure_receipt, validate_scope
from .production_originals import decoder_original_sha, read_attempt_original
from .province_registry import registration
from .state import StateStore
from .validate import classify_envelope

TABLE = "production_directory_snapshot_recoveries"
AUTHORIZED = "directory_snapshot_recovery_authorized"
UNVERIFIED = "directory_snapshot_source_unverified"
EXPIRED = "directory_snapshot_recovery_date_expired"
REQUEST_DAY = "_production_directory_snapshot_day"
REVIEW_KEY = "directory_snapshot_recovery"
SCHEMA = f"""
CREATE TABLE IF NOT EXISTS {TABLE}(
    source_attempt_id INTEGER PRIMARY KEY REFERENCES attempts(id),
    dataset TEXT NOT NULL UNIQUE, source_period TEXT NOT NULL, period TEXT NOT NULL,
    spec_sha256 TEXT NOT NULL, receipt_json TEXT NOT NULL)
"""


def registered(rules):
    return rules.production_directory_ownership and rules.production_directory_evidence


def plan_for(ledger, dataset, period, scope):
    if scope == "" and (plan := dataset_plan(ledger, dataset)) is not None:
        if plan["period"] == period:
            return plan


def is_source_task(ledger, dataset, period, scope):
    return scope == "" and (plan := dataset_plan(ledger, dataset)) is not None and plan["source_period"] == period


def dataset_plan(ledger, dataset):
    if ledger._table_exists(TABLE):
        return ledger.db.execute(f"SELECT * FROM {TABLE} WHERE dataset=?", (dataset,)).fetchone()


def supported(spec, rule):
    return (recollect.supported(spec, rule) and not spec.period.get("daily")
            and (rule.row_field, rule.rows_path) == ("informationId", "data.list"))


def continuation_review(ledger, spec, rule, entry, scope, page):
    plan = plan_for(ledger, spec.id, entry["period"], scope)
    if plan is None:
        return None
    task = ledger.task(spec.id, entry["period"], scope)
    if (not supported(spec, rule) or type(page) is not int or page < 1 or task is None
            or (task["status"], task["reason"], task["artifact_sha256"]) != ("pending", AUTHORIZED, None)):
        raise ValueError(UNVERIFIED)
    changes = recollect.decoder_spec_changes(spec, plan["spec_sha256"])
    if changes and (page != 2 or len(changes) != 1
            or changes[0]["path"] != "source.decoder_contract.reviewed_page_two_placeholders"
            or changes[0]["before"] not in (None, False) or changes[0]["after"] is not True):
        raise ValueError(recollect.SPEC_CHANGED)
    return {"source_attempt_id": plan["source_attempt_id"], "spec_changes": changes}


def _source(ledger, instance, province, rules, handoff, spec, rule, entry, source_sha):
    from .production_directory_evidence import _strict_json

    dataset, period = entry["dataset"], entry["period"]
    sizes = ledger.page_sizes(dataset, period)
    if len(sizes) != 1:
        raise ValueError(UNVERIFIED)
    identity = task_identity(province.id, handoff["account_alias"], Engine._sized(spec, sizes[0]), period, "", page=1)
    if ((entry["kind"], entry["scope"], entry["identity_key"], entry["identity_json"], entry["http_status"]) !=
            ("collect", collection_page_scope("", 1), identity.key, canonical(identity.document()).decode(), 200)
            or entry["finished_at"] is None or entry["business_status"] not in platform.SUCCESS_STATUS
            or not recollect._only_consumptions(ledger, entry)):
        raise ValueError(UNVERIFIED)
    for table in ("production_directory_ownership_reviews", "production_quarantine_acceptances"):
        if ledger._table_exists(table) and ledger.db.execute(f"SELECT 1 FROM {table} WHERE attempt_id=?", (entry["id"],)).fetchone():
            raise ValueError(UNVERIFIED)
    task = ledger.task(dataset, period)
    if task is None:
        raise ValueError(UNVERIFIED)
    quarantined = entry["outcome"] == "failed"
    if quarantined:
        if (entry["reason"] not in (ownership.LEGACY_FIELDS_CHANGED, ownership.PENDING) or task["artifact_sha256"] is not None
                or (task["status"], task["reason"]) not in (("pending", None), ("pending", entry["reason"]),
                    ("failed", entry["reason"]), ("failed", CONSUMED_IDENTITY), ("failed", CONSUMED_REFUSAL))):
            raise ValueError(UNVERIFIED)
        basis = "isolated_page_without_independent_column_evidence"
    elif (entry["outcome"] in ("empty", "success") and (task["status"], task["reason"]) == ("empty", "verified_empty_listing")
          and task["artifact_sha256"] in (None, source_sha)):
        basis = "empty_listing_without_column_evidence"
    else:
        raise ValueError(UNVERIFIED)
    wire_run, sequence, wire_sha = recollect._single_target_receipt(ledger, entry, rule.path, spec.request["method"], source_sha)
    raw, digest = read_attempt_original(instance, province.id, {
        **entry, "decoder_sha256": decoder_original_sha(ledger, entry["id"]),
    }, quarantined=quarantined)
    if digest != source_sha:
        raise ValueError(UNVERIFIED)
    body = _strict_json(raw)
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, dict) or classify_envelope(body, 200) or platform.business_status(body) != entry["business_status"]:
        raise ValueError(UNVERIFIED)
    total, rows = data.get("total"), data.get("list")
    if type(total) is not int or "list" not in data:
        raise ValueError(UNVERIFIED)
    expected_rows = isinstance(rows, list) and 0 < len(rows) <= total if quarantined else total == 0 and rows in (None, [])
    if not expected_rows:
        raise ValueError(UNVERIFIED)
    try:
        ownership.review_evidence(ledger, instance, rules, spec, rule, entry, digest, page=1, raw=raw)
    except ValueError as error:
        if str(error) != "directory_ownership_column_source_required":
            raise ValueError(UNVERIFIED) from None
    else:
        raise ValueError("directory_snapshot_source_evidence_available")
    return {"attempt": entry["id"], "period": period, "page": 1, "identity_key": identity.key,
            "source_sha256": digest, "outcome": entry["outcome"], "reason": entry["reason"],
            "task_status": task["status"], "task_reason": task["reason"], "task_sha256": task["artifact_sha256"],
            "disposition": "evidence_insufficient", "basis": basis,
            "request_run": wire_run, "request_sequence": sequence, "request_row_sha256": wire_sha}


def _preview(ledger, state, instance, province, attempt, day, source_sha, run, result_sha):
    from .production import pending_requests
    from .production_directory_evidence import plan_directory_evidence, retained_rows_bound
    from .production_reopen import plan_for as settled_recollection

    if day != periods.today().isoformat():
        raise ValueError(EXPIRED)
    if ledger.unsettled() or pending_requests(ledger):
        raise ValueError("production_unsettled_requires_review")
    if blocker := ledger.dispatch_blocker():
        raise ValueError(blocker)
    handoff = ensure_receipt(ledger, province)
    rules = registration(province.id)
    entry = recollect.attempt_entry(ledger, attempt)
    if entry is None or entry["dataset"] not in handoff["scope"]:
        raise ValueError(UNVERIFIED)
    dataset, old_day = entry["dataset"], entry["period"]
    if periods.parse("snapshot", old_day) >= periods.parse("snapshot", day):
        raise ValueError("directory_snapshot_recovery_requires_new_date")
    if ledger._table_exists(TABLE) and ledger.db.execute(f"SELECT 1 FROM {TABLE} WHERE dataset=?", (dataset,)).fetchone():
        raise ValueError("directory_snapshot_recovery_already_authorized")
    specs = validate_scope(province, [dataset])
    spec = specs[dataset]
    rule = ownership.rule(rules, specs, spec)
    if not supported(spec, rule):
        raise ValueError("directory_snapshot_recovery_requires_registered_column")
    if (settled_recollection(ledger, dataset, old_day, "") or recollect.plans_for(ledger, dataset, old_day, "")
            or ledger.db.execute("SELECT 1 FROM tasks WHERE dataset=? AND (period>=? OR (status='pending' AND (period,scope)!=(?,'')))",
                          (dataset, day, old_day)).fetchone()
            or ledger.db.execute("SELECT 1 FROM attempts WHERE (dataset,period)=(?,?)", (dataset, day)).fetchone()
            or ledger.db.execute("SELECT 1 FROM legacy_records WHERE json_extract(identity_json,'$.dataset')=? "
                                 "AND json_extract(identity_json,'$.period.label')=?", (dataset, day)).fetchone()):
        raise ValueError("directory_snapshot_recovery_task_conflict")
    old = _source(ledger, instance, province, rules, handoff, spec, rule, entry, source_sha)
    plan = plan_directory_evidence(rules, specs, dataset, handoff, ledger, state)
    candidate = retained_rows_bound(instance, plan, handoff, run, result_sha)
    # Run intent is rounded down to seconds; compare the actual candidate
    # target time with the old attempt's full-precision end.
    target_at = datetime.fromisoformat(candidate["target_at"]).timestamp()
    if not entry["finished_at"] < target_at <= ledger.clock():
        raise ValueError(UNVERIFIED)
    return {"dataset": dataset, "period": day, "scope": "", "spec_sha256": plan.spec_sha256,
            "handoff_receipt_sha256": handoff["receipt_sha256"], "source": old, "candidate": candidate,
            "first_page_identity_key": task_identity(province.id, handoff["account_alias"], spec, day, "", page=1).key}


def authorize(province, attempt, *, day, source_sha256, run, result_sha256, approval, record):
    from .browser.observation import ensure_unblocked, province_owner
    from .production_directory_evidence import MOUNT
    from .production_quarantine import _stopped_worker, _unchanged_ledger

    if not registered(registration(province.id)):
        raise ValueError("directory_snapshot_recovery_not_registered")
    if not approval.strip():
        raise ValueError("approval_required")
    if (type(attempt) is not int or not 0 < attempt < 2**63 or not MOUNT.fullmatch(run)
            or not ownership.is_digest(source_sha256) or not ownership.is_digest(result_sha256)):
        raise ValueError("directory_snapshot_recovery_arguments_invalid")
    instance = Path(province.instance()).resolve()
    path = instance / "ledger.sqlite3"
    if not path.is_file() or path.is_symlink():
        raise ValueError("production_handoff_required")
    validate_ledger_path(path)
    with province_owner(province.id, create=False), _stopped_worker(instance):
        ensure_unblocked(instance)
        state = StateStore(instance / "state")
        args = state, instance, province, attempt, day, source_sha256, run, result_sha256
        with _unchanged_ledger(path) as ledger:
            facts = _checked_preview(ledger, *args)
        with closing(Ledger(path)) as ledger, ledger.db:
            ledger.db.execute("BEGIN IMMEDIATE")
            if _checked_preview(ledger, *args) != facts:
                raise ValueError(UNVERIFIED)
            operation = record()
            now = ledger.clock()
            if day != periods.today().isoformat():
                raise ValueError(EXPIRED)
            receipt = {**facts, "approval": approval, "outcome": "authorized", "granted_at": now,
                       "code_sha": operation["code_sha"], "code_sha_source": operation["code_sha_source"]}
            dataset, old_day = facts["dataset"], facts["source"]["period"]
            ledger.db.execute(SCHEMA)
            ledger.db.execute(f"INSERT INTO {TABLE} VALUES(?,?,?,?,?,?)",
                              (attempt, dataset, old_day, day, facts["spec_sha256"], canonical(receipt).decode()))
            ledger.db.execute("INSERT INTO tasks(dataset,period,scope,status,reason,created_at,updated_at) "
                              "VALUES(?,?,'','pending',?,?,?)", (dataset, day, AUTHORIZED, now, now))
        return receipt


def _checked_preview(ledger, *args):
    try:
        return _preview(ledger, *args)
    except (KeyError, TypeError, RecursionError, OverflowError):
        raise ValueError(UNVERIFIED) from None


def page_attempt(ledger, identity, slot, path, *, allow_empty=False, review=None):
    """A sent or uncertain page cannot be retried, including after a release."""
    legacy = ledger.legacy_states(identity.key)
    rows = ledger.db.execute(
        "SELECT a.id,a.kind,a.outcome,i.identity_key,EXISTS(SELECT 1 FROM released_attempts WHERE attempt_id=a.id) AS released "
        "FROM attempts a LEFT JOIN attempt_identities i ON i.attempt_id=a.id WHERE a.kind IN ('collect','sample') AND a.id IN ("
        "SELECT id FROM attempts WHERE (dataset,period,scope)=(?,?,?) UNION "
        "SELECT attempt_id FROM attempt_identities WHERE identity_key=?) "
        "AND (a.outcome!='not_sent' OR EXISTS(SELECT 1 FROM production_requests r WHERE r.attempt_id=a.id AND r.path=? "
        "AND (r.charged!=0 OR r.outcome!='not_sent' OR r.http_status IS NOT NULL OR r.ended_at IS NULL)))",
        (identity.dataset, identity.period["label"], slot, identity.key, path)).fetchall()
    if not rows and not legacy:
        return None
    if (len(rows) != 1 or (rows[0]["kind"], rows[0]["identity_key"], rows[0]["released"]) != ("collect", identity.key, 0)
            or legacy):
        raise ValueError("directory_snapshot_sent_page_requires_review")
    if not (rows[0]["outcome"] == "success" or allow_empty and rows[0]["outcome"] == "empty"
            or review is not None and (rows[0]["id"], rows[0]["outcome"]) == (review["id"], "failed")):
        raise ValueError("directory_snapshot_sent_page_requires_review")
    return rows[0]["id"]
