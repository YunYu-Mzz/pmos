"""Run a bounded coverage trial in the existing Jilin production owner."""
from contextlib import closing, nullcontext
import fcntl
import hashlib
import json
import os

from . import paging, periods
from .browser.observation import save_bytes
from .contracts import TaskIdentity, canonical
from .engine import collection_page_scope
from .faults import Fault
from .production_jilin_filter_coverage import (
    APPROVAL, CROSS_PAGE_DUPLICATE, EMPTY_WITNESS_MODE, PAGED_OPTION_DATASETS, PAGED_OPTION_SCHEMA, RECEIPT_SCHEMA,
    REQUEST_FIELD, RESUME_REFUNDED_PROOF, RESUME_ZERO_TOTAL_PROOF, SELECTOR, SHA256, _artifact, _binding, _scope_paths, archived_responses,
    bind_native_option, check_inventory_refresh, default_filter_request, default_filter_wire_mode, empty_view_context,
    empty_witness_rule, evidence_directory, fixed_member_filter, inventory_attempt, ledger_query, member_filter_page_size,
    proof_retry_attempts, proof_scope, replay_empty_witnesses, replay_witness, status_snapshot_filter, tree_from_survey,
)
from .spec import scope_key
from .state import StateStore


TRIALS = "jilin_filter_trials"
MEMBER_PREFLIGHT_REASONS = frozenset({"jilin_category_tree_not_loaded", "jilin_menu_leaf_not_loaded"})
MEMBER_OPTION_PREFLIGHT_REASONS = MEMBER_PREFLIGHT_REASONS | {"jilin_filter_option_not_committed"}
NONEMPTY_WITNESS_REQUIRED = "jilin_filter_coverage_nonempty_witness_required"
PUBLISHED_JL254_WITNESS = ("JL254", "2026-11-26")
JL577_OPTIONAL_ENTRY = "/px-settlement-infpubquery/ipDisclosureApply/getHot"


def started(plan):
    return plan.get("status") == "pending" and any(
        plan.get(field) for field in ("native", "queries", "dirty", "refresh_inventory")
    )


def cutover_waiting(instance):
    try:
        descriptor = os.open(instance / ".jilin-planned-cutover.lock", os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return False
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False
    finally:
        os.close(descriptor)


def _save_plan(state, dataset, previous, **changes):
    with state._edit_state_map(TRIALS) as plans:
        if plans.get(dataset) != previous:
            raise ValueError("jilin_filter_trial_plan_changed")
        plans[dataset] = {**previous, **changes}


def _review_site_failure(engine, spec, attempt, reason):
    from types import SimpleNamespace

    from .cli import _record_adapting_operation
    from .production_jilin_review import _resume_refunded_filter_page
    from .production_jilin_recollect import ZERO_TOTAL_FAILURE

    if cutover_waiting(engine.instance) or engine.state.control().get("stop_all"):
        return
    zero_total = reason == ZERO_TOTAL_FAILURE
    decision = RESUME_ZERO_TOTAL_PROOF if zero_total else RESUME_REFUNDED_PROOF
    try:
        _resume_refunded_filter_page(
            engine.ledger.path, engine.instance.resolve(), engine.province, engine.state, attempt, APPROVAL,
            lambda: _record_adapting_operation(
                engine.province, SimpleNamespace(command="review-attempt", approval=APPROVAL),
                arguments={"attempt": attempt, "decision": decision, "automatic": True}),
            zero_total=zero_total,
        )
    except (ValueError, KeyError, TypeError, OSError):
        engine.state.event("jilin_filter_recovery_refused", dataset=spec.id, attempt=attempt, reason=reason)


def _trial_id(spec, period, *, inventory_only=False, member_preflight=None, restarted_unknown=None,
              restarted_unsent=None):
    purpose = ["inventory"] if inventory_only else []
    if member_preflight is not None:
        purpose.append({"member_preflight_attempt": member_preflight})
    if restarted_unknown is not None:
        purpose.append({"restarted_unknown_attempt": restarted_unknown})
    if restarted_unsent is not None:
        purpose.append({"restarted_unsent_attempt": restarted_unsent})
    return hashlib.sha256(canonical([spec.id, period, _binding(spec), *purpose])).hexdigest()


def _reviewed_unsent_proof_restart(ledger, spec, previous, period, max_queries, account_alias, attempt):
    from .production import _jilin_page_requests_unsent, pending_requests
    from .production_jilin_review import PAGE_PERIOD_REASON, _companion_receipt, _jsonl, _period_requests, _proof_attempt_no_original

    error = "jilin_filter_trial_unsent_restart_unverified"
    if (spec.id not in PAGED_OPTION_DATASETS or not previous or previous.get("inventory_only")
            or previous.get("restarted_unsent") is not None or ledger.unsettled() or pending_requests(ledger)
            or (previous.get("status"), previous.get("reason"), previous.get("period"), previous.get("max_queries"),
                previous.get("approval")) != ("review", PAGE_PERIOD_REASON, period, max_queries, APPROVAL)):
        raise ValueError(error)
    instance = ledger.path.parent
    proof_id = _trial_id(spec, period, restarted_unknown=previous.get("restarted_unknown"))
    if previous.get("proof_id") != proof_id:
        raise ValueError(error)
    pending = _next_query(spec, previous, evidence_directory(instance))
    if pending is None or pending[1] <= 1:
        raise ValueError(error)
    selection, page, _ = pending
    scope = collection_page_scope(proof_scope(proof_id, selection), page)
    retries = proof_retry_attempts(ledger, spec.id, period, scope, proof_id)
    if len(retries) != 1:
        raise ValueError(error)
    source_attempt, = retries
    receipt = _companion_receipt(ledger, source_attempt)
    entry = json.loads(receipt["entry_json"])
    prefix = [ref for query in previous["queries"].values() for ref in query["pages"]]
    prefix_sha = hashlib.sha256(canonical(prefix)).hexdigest()
    if ((entry.get("decision"), entry.get("next_page"), entry.get("max_queries"), entry.get("verified_prefix_pages"),
         entry.get("verified_prefix_sha256"), entry.get("recovery")) != (
             RESUME_REFUNDED_PROOF, page, max_queries, len(prefix), prefix_sha, previous.get("last_recovery"))):
        raise ValueError(error)
    rows = ledger.db.execute(
        "SELECT a.*,i.identity_key,i.identity_json FROM attempts a JOIN attempt_identities i ON i.attempt_id=a.id "
        "WHERE (a.dataset,a.period,a.scope)=(?,?,?) ORDER BY a.id", (spec.id, period, scope),
    ).fetchall()
    if [row["id"] for row in rows] != [source_attempt, attempt]:
        raise ValueError(error)
    row = rows[-1]
    identity = TaskIdentity("jilin", account_alias, spec.id, {"kind": "day", "label": period}, {
        **selection, "_jilin_filter_proof": proof_id, "_page_size": spec.request["pagination"]["page_size"],
        "_jilin_filter_retry_after": source_attempt,
    }, page)
    if ((row["kind"], row["outcome"], row["reason"], row["http_status"], row["business_status"]) !=
            ("collect", "not_sent", PAGE_PERIOD_REASON, None, None) or row["finished_at"] is None
            or (row["identity_key"], row["identity_json"]) != (identity.key, canonical(identity.document()).decode())
            or not _jilin_page_requests_unsent(ledger, attempt, spec.request["path"])
            or ledger.db.execute("SELECT 1 FROM released_attempts WHERE attempt_id=?", (attempt,)).fetchone()):
        raise ValueError(error)
    runs = {item["run"] for item in ledger.db.execute("SELECT run FROM production_requests WHERE attempt_id=?", (attempt,))}
    guard_events = [event for _, event in _jsonl(instance / "evidence/production_requests.jsonl")
                    if event.get("run") in runs and event.get("official_attempt_id") == attempt
                    and event.get("event") == PAGE_PERIOD_REASON]
    if len(guard_events) != 1 or any(guard_events[0].get(key) != value for key, value in {
        "dataset": spec.id, "page_number": page, "observed_period": period, "wanted_period": period,
        "refusal_reason": "jilin_native_page_target_unavailable",
    }.items()):
        raise ValueError(error)
    _period_requests(ledger, instance, {attempt: row}, attempt)
    _proof_attempt_no_original(ledger, instance, row)
    return {"attempt": attempt, "refund_attempt": source_attempt, "proof_id": proof_id, "period": period,
            "verified_prefix_pages": len(prefix), "verified_prefix_sha256": prefix_sha}


def _reviewed_unsent_trial(ledger, spec, previous, period, max_queries, account_alias):
    from .production import _jilin_page_requests_unsent

    old_period = previous.get("period")
    proof_id = previous.get("proof_id")
    reason = previous.get("reason")
    known_readiness = spec.id == "JL272" and reason == "jilin_report_view_not_ready"
    if (previous.get("status") != "review" or not (reason == "production_target_not_sent" or known_readiness)
            or previous.get("approval") != APPROVAL or previous.get("max_queries") != max_queries
            or previous.get("native") or previous.get("queries") or previous.get("inventory_only")
            or previous.get("replacement_for") or not isinstance(old_period, str) or old_period == period
            or proof_id != _trial_id(spec, old_period)):
        return None
    proof = proof_scope(proof_id, {})
    inventory = len(spec.source["native_filter_request_binding"]) > 1
    scope = proof + ".inventory" if inventory else collection_page_scope(proof, 1)
    proof_dimension = "_jilin_filter_inventory" if inventory else "_jilin_filter_proof"
    identity = TaskIdentity("jilin", account_alias, spec.id, {"kind": spec.period["kind"], "label": old_period},
                            {"_page_size": spec.request["pagination"]["page_size"], proof_dimension: proof_id}, 1)
    attempts = ledger.db.execute(
        "SELECT a.*,i.identity_key,i.identity_json FROM attempts a LEFT JOIN attempt_identities i ON i.attempt_id=a.id "
        "WHERE a.dataset=? AND a.period=? AND (a.scope=? OR a.scope GLOB ?)",
        (spec.id, old_period, proof, proof + ".*"),
    ).fetchall()
    if len(attempts) != 1:
        return None
    attempt = attempts[0]
    if (tuple(attempt[key] for key in ("kind", "scope", "outcome", "reason")) !=
            ("collect", scope, "not_sent", reason)
            or attempt["finished_at"] is None or attempt["http_status"] is not None
            or attempt["business_status"] is not None or attempt["identity_key"] != identity.key
            or attempt["identity_json"] != canonical(identity.document()).decode()
            or ledger.db.execute("SELECT 1 FROM released_attempts WHERE attempt_id=?", (attempt["id"],)).fetchone()
            or ledger.db.execute(
                "SELECT 1 FROM production_requests WHERE attempt_id=? AND "
                "(outcome NOT IN ('not_sent','finished') OR (charged=1 AND path=?))",
                (attempt["id"], spec.request["path"]),
            ).fetchone()
            or known_readiness and not _jilin_page_requests_unsent(ledger, attempt["id"], spec.request["path"])
            or attempt["id"] in archived_responses(ledger.path.parent)):
        return None
    return {"attempt": attempt["id"], "period": old_period, "proof_id": proof_id}


def _reviewed_spot_empty_trial(ledger, spec, previous, period, max_queries):
    old_period = previous.get("period")
    proof_id = previous.get("proof_id")
    if ((spec.id, old_period, period) != ("JL284", "2026-11-24", "2026-11-20")
            or (previous.get("status"), previous.get("reason")) != ("review", NONEMPTY_WITNESS_REQUIRED)
            or previous.get("approval") != APPROVAL or (previous.get("max_queries"), max_queries) != (30, 30)
            or previous.get("inventory_only") or previous.get("replacement_for")
            or proof_id != _trial_id(spec, old_period) or not previous.get("native")):
        return None
    pages = {scope: query["pages"] for scope, query in previous.get("queries", {}).items()}
    if len(pages) != 25 or any(len(references) != 1 for references in pages.values()):
        return None
    witness = {"proof_id": proof_id, "period": old_period, "native": previous["native"], "queries": pages}
    try:
        replay_witness(spec, evidence_directory(ledger.path.parent), witness, ledger=ledger,
                       response_refs=archived_responses(ledger.path.parent))
    except ValueError as error:
        if str(error) == NONEMPTY_WITNESS_REQUIRED:
            return {"period": old_period, "proof_id": proof_id, "witness": witness, "reason": NONEMPTY_WITNESS_REQUIRED}
        raise
    return None


def _reviewed_empty_witness_round(ledger, spec, previous, period, max_queries):
    rule = empty_witness_rule(spec)
    if rule is None or spec.period["kind"] == "snapshot":
        return None
    periods, options = rule
    expected = options + 1
    retained = periods | {"2026-11-24"} if spec.period["kind"] == "day" else periods
    old_period = previous.get("period")
    history = previous.get("empty_witness_history", {})
    if (period not in periods or old_period not in retained or old_period == period
            or max_queries != expected or previous.get("max_queries") != expected
            or previous.get("approval") != APPROVAL or previous.get("status") != "review"
            or previous.get("reason") != NONEMPTY_WITNESS_REQUIRED or previous.get("inventory_only")
            or previous.get("previous_native") or not previous.get("native")
            or previous.get("proof_id") != _trial_id(spec, old_period) or not isinstance(history, dict)
            or not history.keys() <= retained - {old_period, period}):
        return None
    replacement = previous.get("replacement_for")
    if replacement is not None:
        original_period = "2026-11-24"
        original_id = _trial_id(spec, original_period)
        if ((spec.id, old_period) != ("JL272", "2026-11-23") or not isinstance(replacement, dict)
                or type(replacement.get("attempt")) is not int
                or (replacement.get("period"), replacement.get("proof_id")) != (original_period, original_id)):
            return None
        original = ledger.db.execute(
            "SELECT 1 FROM attempts WHERE (id,dataset,period,scope,kind,outcome,reason)=(?,?,?,?,?,?,?) "
            "AND finished_at IS NOT NULL AND NOT EXISTS "
            "(SELECT 1 FROM released_attempts WHERE attempt_id=attempts.id)",
            (replacement["attempt"], spec.id, original_period, collection_page_scope(proof_scope(original_id, {}), 1),
             "collect", "not_sent", "jilin_report_view_not_ready"),
        ).fetchone()
        if original is None:
            return None
    queries = previous.get("queries", {})
    if (len(queries) != expected or any(entry["total"] != 0 or entry["expected"] != 1 or len(entry["pages"]) != 1
                                       for entry in queries.values())):
        return None
    witness = {"period": old_period, "proof_id": previous["proof_id"], "native": previous["native"],
               "queries": {key: entry["pages"] for key, entry in queries.items()}}
    response_refs = archived_responses(ledger.path.parent)
    if replacement is not None:
        from .production import _jilin_page_requests_unsent

        if (replacement["attempt"] in response_refs
                or not _jilin_page_requests_unsent(ledger, replacement["attempt"], spec.request["path"])):
            return None
        witness["replacement_for"] = replacement
    try:
        replay_witness(spec, evidence_directory(ledger.path.parent), witness, ledger=ledger,
                       response_refs=response_refs)
    except ValueError as error:
        if str(error) == NONEMPTY_WITNESS_REQUIRED:
            return {**history, old_period: witness}
        raise
    return None


def _reviewed_member_preflight(ledger, spec, previous, period, max_queries, account_alias, attempt_id):
    from .browser.jilin_navigation import MEMBER_LISTS, navigation_plan
    from .production import _has_snapshot_leaf, _jilin_page_requests_unsent

    inventory_only = max_queries == 0
    proof_id = _trial_id(spec, period, inventory_only=inventory_only)
    reasons = MEMBER_PREFLIGHT_REASONS if spec.id in MEMBER_LISTS else ()
    if (not reasons and inventory_only and _has_snapshot_leaf(spec)
            and navigation_plan(spec)["binding"].get("component") == "operationOrganizationQuery"):
        reasons = ("jilin_report_view_not_ready", "sampling_data_before_call")
    if (spec.period["kind"] != "snapshot" or not previous
            or type(attempt_id) is not int or attempt_id < 1
            or previous.get("proof_id") != proof_id or previous.get("period") != period
            or previous.get("max_queries") != max_queries or previous.get("approval") != APPROVAL
            or previous.get("status") != "review" or previous.get("reason") not in reasons
            or bool(previous.get("inventory_only")) != inventory_only or previous.get("native")
            or previous.get("queries") or previous.get("dirty") or previous.get("replaces_member_preflight")):
        raise ValueError("jilin_member_preflight_not_reviewable")
    scope = proof_scope(proof_id, {})
    dimension = "_jilin_filter_inventory" if inventory_only else "_jilin_filter_proof"
    size = spec.request["pagination"]["page_size"] if inventory_only else member_filter_page_size(spec)
    identity = TaskIdentity("jilin", account_alias, spec.id, {"kind": "snapshot", "label": period},
                            {"_page_size": size, dimension: proof_id}, 1)
    target_scope = scope + ".inventory" if inventory_only else collection_page_scope(scope, 1)
    attempts = ledger.db.execute(
        "SELECT a.*,i.identity_key,i.identity_json FROM attempts a LEFT JOIN attempt_identities i ON i.attempt_id=a.id "
        "WHERE a.dataset=? AND a.period=? AND (a.scope=? OR a.scope GLOB ?)",
        (spec.id, period, scope, scope + ".*"),
    ).fetchall()
    if len(attempts) != 1:
        raise ValueError("jilin_member_preflight_attempt_unverified")
    attempt = attempts[0]
    if (tuple(attempt[key] for key in ("id", "kind", "scope", "outcome", "reason")) !=
            (attempt_id, "collect", target_scope, "not_sent", previous["reason"])
            or attempt["finished_at"] is None or attempt["http_status"] is not None
            or attempt["business_status"] is not None or attempt["identity_key"] != identity.key
            or attempt["identity_json"] != canonical(identity.document()).decode()
            or ledger.db.execute("SELECT 1 FROM released_attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
            or not _jilin_page_requests_unsent(ledger, attempt_id, spec.request["path"])
            or attempt_id in archived_responses(ledger.path.parent)):
        raise ValueError("jilin_member_preflight_attempt_unverified")
    if previous["reason"] == "sampling_data_before_call" and not ledger.db.execute(
            "SELECT 1 FROM production_requests WHERE attempt_id=? AND path=? AND reason=? AND outcome='not_sent'",
            (attempt_id, spec.request["path"], previous["reason"])).fetchone():
        raise ValueError("jilin_member_preflight_attempt_unverified")
    survey_dir = ledger.path.parent / "state" / "jilin_filter_surveys" / spec.id
    if any(os.path.lexists(survey_dir / name) for name in (proof_id + ".json", proof_id + "-inventory.json")):
        raise ValueError("jilin_member_preflight_attempt_unverified")
    return _trial_id(spec, period, inventory_only=inventory_only, member_preflight=attempt_id)


def _reviewed_member_option(ledger, spec, previous, period, max_queries, account_alias, attempt_id):
    from .production import _jilin_page_requests_unsent

    default = previous.get("queries", {}).get("")
    proof_id = previous["proof_id"]
    size = member_filter_page_size(spec)
    if (size is None or previous.get("period") != period or previous.get("status") != "review"
            or previous.get("approval") != APPROVAL or previous.get("max_queries") != max_queries
            or not previous.get("native") or not default or previous.get("reason") not in MEMBER_OPTION_PREFLIGHT_REASONS
            or default["expected"] != 1 or len(default["pages"]) != 1
            or proof_id != _trial_id(spec, period, member_preflight=previous.get("replaces_member_preflight"))):
        raise ValueError("jilin_member_option_preflight_not_reviewable")
    directory = evidence_directory(ledger.path.parent)
    selection, page, _ = _next_query(spec, previous, directory) or ({}, 0, None)
    if not selection or page != 1:
        raise ValueError("jilin_member_option_preflight_not_reviewable")
    reference, = default["pages"]
    if (ledger_query(ledger, spec, period, {}, 1, reference["attempt"], proof_id) != size
            or archived_responses(ledger.path.parent).get(reference["attempt"]) != reference["sha256"]):
        raise ValueError("jilin_member_option_preflight_default_unverified")
    _artifact(directory, reference["sha256"])
    scope = collection_page_scope(proof_scope(proof_id, selection), page)
    if previous.get("member_option_preflight", {}).get("scope") == scope:
        raise ValueError("jilin_member_option_preflight_not_reviewable")
    identity = TaskIdentity("jilin", account_alias, spec.id, {"kind": "snapshot", "label": period},
                            {**selection, "_page_size": size, "_jilin_filter_proof": proof_id}, page)
    rows = ledger.db.execute(
        "SELECT a.*,i.identity_key,i.identity_json FROM attempts a LEFT JOIN attempt_identities i ON i.attempt_id=a.id "
        "WHERE a.dataset=? AND a.period=? AND a.scope=?", (spec.id, period, scope),
    ).fetchall()
    if (len(rows) != 1 or rows[0]["id"] != attempt_id or rows[0]["kind"] != "collect"
            or rows[0]["outcome"] != "not_sent" or rows[0]["reason"] != previous["reason"]
            or rows[0]["finished_at"] is None or rows[0]["http_status"] is not None
            or rows[0]["business_status"] is not None or rows[0]["identity_key"] != identity.key
            or rows[0]["identity_json"] != canonical(identity.document()).decode()
            or ledger.db.execute("SELECT 1 FROM released_attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
            or not _jilin_page_requests_unsent(ledger, attempt_id, spec.request["path"])
            or attempt_id in archived_responses(ledger.path.parent)):
        raise ValueError("jilin_member_option_preflight_attempt_unverified")
    if previous["reason"] in MEMBER_PREFLIGHT_REASONS and ledger.clock() < rows[0]["finished_at"] + 1800:
        raise ValueError("jilin_member_option_preflight_cooling_down")
    return {"attempt": attempt_id, "scope": scope}


def schedule_trial(province, dataset, period, max_queries, approval, *, record, replace_unsent_attempt=None):
    from .browser.jilin_navigation import MEMBER_LISTS, navigation_plan
    from .ledger import Ledger
    from .production import _has_snapshot_leaf, annual_periods
    from .production_handoff import ensure_receipt, validate_scope

    if province.id != "jilin" or approval != APPROVAL:
        raise ValueError("jilin_filter_trial_approval_required")
    if type(max_queries) is not int or not 2 <= max_queries <= 1000:
        raise ValueError("jilin_filter_trial_budget_invalid")
    spec = validate_scope(province, [dataset])[dataset]
    pagination = spec.request.get("pagination")
    mapping = spec.source.get("native_filter_request_binding")
    kind = spec.period["kind"]
    member = member_filter_page_size(spec) is not None
    today = periods.today()
    current_day = kind == "day" and period == today.isoformat()
    dated = (kind in ("day", "month") and dataset not in MEMBER_LISTS and spec.request.get("match_request_body")
             and period in annual_periods(spec, today) and (current_day or periods.last_day(kind, period) < today))
    current_snapshot = (member or status_snapshot_filter(spec)) and period == today.isoformat()
    if (not (dated or current_snapshot) or spec.scopes or not pagination or paging.first_page(pagination) != 1
            or navigation_plan(spec) is None or _has_snapshot_leaf(spec)
            or not isinstance(mapping, dict) or not 1 <= len(mapping) <= 3 or not all(
                isinstance(selector, str) and SELECTOR.fullmatch(selector) and isinstance(path, str)
                and REQUEST_FIELD.fullmatch(path) for selector, path in mapping.items())
            or len(set(mapping.values())) != len(mapping)
            or default_filter_wire_mode(spec) is None):
        raise ValueError("jilin_filter_trial_requires_reviewed_native_binding")
    default_filter_request(spec, spec.build(period, {}))
    instance = province.instance().resolve()
    ledger_path = instance / "ledger.sqlite3"
    if not ledger_path.is_file() or ledger_path.resolve() != ledger_path:
        raise ValueError("jilin_filter_trial_ledger_missing")
    with closing(Ledger(ledger_path, read_only=True)) as ledger:
        handoff = ensure_receipt(ledger, province)
        if current_snapshot:
            settled = ledger.db.execute("SELECT 1 FROM tasks WHERE dataset=? AND scope='' "
                                        "AND period<=? AND status IN ('saved','empty') LIMIT 1", (dataset, period)).fetchone()
        else:
            task = ledger.task(dataset, period, "")
            settled = task is not None and task["status"] in ("saved", "empty")
        deferred = dated and current_day
        if deferred and (dataset, period) == PUBLISHED_JL254_WITNESS:
            earlier = ledger.task(dataset, "2026-11-24", "")
            expected = ("saved", "pages=147,records=29376")
            deferred = any(item is None or (item["status"], item["reason"]) != expected for item in (task, earlier))
        if deferred and (dataset, period) == ("JL291", "2026-11-26"):
            deferred = task is None or (task["status"], task["reason"]) != ("saved", "pages=282,records=56256")
        if dataset not in handoff["scope"] or not settled:
            raise ValueError("jilin_filter_trial_requires_settled_default")
    proof_id = _trial_id(spec, period)
    state = StateStore(instance / "state")
    with state._edit_state_map(TRIALS) as plans:
        previous = plans.get(dataset)
        if replace_unsent_attempt is not None:
            with closing(Ledger(ledger_path, read_only=True)) as ledger:
                if previous and previous.get("reason") == "jilin_page_period_requires_review" and dataset in PAGED_OPTION_DATASETS:
                    if state.blocked() or state.read("page_cursor"):
                        raise ValueError("production_unsettled_requires_review")
                    replacement = _reviewed_unsent_proof_restart(ledger, spec, previous, period, max_queries,
                                                                 handoff["account_alias"], replace_unsent_attempt)
                    replacement_id = _trial_id(spec, period, restarted_unsent=replace_unsent_attempt)
                    record()
                    plans[dataset] = {"proof_id": replacement_id, "status": "pending", "period": period,
                                      "approval": approval, "max_queries": max_queries, "queries": {}, "native": None,
                                      "dirty": False, "restarted_unsent": replace_unsent_attempt,
                                      "replacement_for": replacement, **({"wait_for_period_close": True} if deferred else {})}
                    return {"dataset": dataset, "period": period, "proof_id": replacement_id, "max_queries": max_queries,
                            "replacement_for": replacement}
                if (previous and previous.get("reason") in MEMBER_OPTION_PREFLIGHT_REASONS
                        and previous.get("queries", {}).get("")):
                    retry = _reviewed_member_option(ledger, spec, previous, period, max_queries,
                                                     handoff["account_alias"], replace_unsent_attempt)
                    record()
                    plans[dataset] = {**previous, "status": "pending", "reason": None, "member_option_preflight": retry}
                    return {"dataset": dataset, "period": period, "proof_id": previous["proof_id"],
                            "max_queries": max_queries, "replaces_member_option_preflight": replace_unsent_attempt}
                proof_id = _reviewed_member_preflight(ledger, spec, previous, period, max_queries,
                                                      handoff["account_alias"], replace_unsent_attempt)
            record()
            plans[dataset] = {**previous, "proof_id": proof_id, "status": "pending", "reason": None,
                              "replaces_member_preflight": replace_unsent_attempt}
            return {"dataset": dataset, "period": period, "proof_id": proof_id, "max_queries": max_queries,
                    "replaces_member_preflight": replace_unsent_attempt}
        inventory = None
        if (previous and previous.get("inventory_only") is True and previous.get("status") == "review"
                and previous.get("reason") == "jilin_filter_inventory_requires_option_proof"
                and not previous.get("queries") and previous.get("native")):
            inventory, previous = previous["native"], None
        replacement = None
        empty_witness_history = None
        if previous is not None and previous.get("period") != period:
            with closing(Ledger(ledger_path, read_only=True)) as ledger:
                replacement = _reviewed_unsent_trial(ledger, spec, previous, period, max_queries, handoff["account_alias"])
                if replacement is None:
                    replacement = _reviewed_spot_empty_trial(ledger, spec, previous, period, max_queries)
                if replacement is None:
                    empty_witness_history = _reviewed_empty_witness_round(ledger, spec, previous, period, max_queries)
        if previous is not None and replacement is None and empty_witness_history is None:
            default = previous.get("queries", {}).get("")
            if (previous.get("status") != "review" or previous.get("proof_id") != proof_id
                    or previous.get("reason") != "jilin_filter_coverage_native_filter_model_not_bound"
                    or previous.get("max_queries") != max_queries or not previous.get("native")
                    or previous.get("dirty") or not default or len(previous["queries"]) != 1
                    or len(default["pages"]) != default["expected"] or previous.get("refresh_inventory")):
                raise ValueError("jilin_filter_trial_already_reserved")
            record()
            plans[dataset] = {**previous, "status": "pending", "refresh_inventory": True, "reason": None}
            return {"dataset": dataset, "period": period, "proof_id": proof_id, "max_queries": max_queries,
                    "retained_default_pages": default["expected"]}
        record()
        plans[dataset] = {"proof_id": proof_id, "status": "pending", "period": period, "approval": approval,
                          "max_queries": max_queries, "queries": {}, "native": None,
                          "dirty": (replacement is not None or empty_witness_history is not None)
                                   and previous.get("dirty") is True}
        if deferred:
            plans[dataset]["wait_for_period_close"] = True
        if inventory is not None:
            plans[dataset]["preliminary_inventory"] = inventory
        if replacement is not None:
            plans[dataset]["replacement_for"] = replacement
        if empty_witness_history is not None:
            plans[dataset]["empty_witness_history"] = empty_witness_history
    receipt = {"dataset": dataset, "period": period, "proof_id": proof_id, "max_queries": max_queries}
    if deferred:
        receipt["wait_for_period_close"] = True
    if replacement is not None:
        receipt["replacement_for"] = replacement
    if empty_witness_history is not None:
        receipt["retained_empty_periods"] = sorted(empty_witness_history)
    return receipt


def _reviewed_fixed_member_inventory(ledger, spec, previous, period, attempt_id):
    from .production import _jilin_page_requests_unsent

    if (spec.id not in {"JL595", "JL596", "JL597"} or previous.get("inventory_only") is not True
            or previous.get("approval") != APPROVAL or previous.get("period") != period
            or previous.get("status") != "review" or previous.get("preliminary_inventory")
            or previous.get("max_queries") != 0 or previous.get("queries") or not previous.get("native")
            or previous.get("reason") != "jilin_filter_inventory_requires_option_proof"
            or previous["proof_id"] != _trial_id(spec, period, inventory_only=True,
                                                 member_preflight=previous.get("replaces_member_preflight"))):
        raise ValueError("jilin_fixed_member_inventory_not_reviewable")
    survey = json.loads(_artifact(evidence_directory(ledger.path.parent), previous["native"]))
    selectors = [field for field in survey["controls"] if field.get("pagination") is False]
    if (len(selectors) != 1 or survey.get("control_count") != 1 or survey.get("complete") is not False
            or survey.get("dataset") != spec.id or survey.get("period") != period or survey.get("attempt") != attempt_id
            or survey.get("menu_path") != spec.source.get("menu_path") or survey.get("opened") != []
            or "fixed_member_type" in survey or survey.get("branches") is not None
            or fixed_member_filter(spec.id, selectors, str(selectors[0].get("nativeValue"))) is None
            or not _jilin_page_requests_unsent(ledger, attempt_id, spec.request["path"])
            or attempt_id in archived_responses(ledger.path.parent)):
        raise ValueError("jilin_fixed_member_inventory_not_reviewable")
    inventory_attempt(ledger, spec, period, previous["proof_id"], attempt_id)
    return _trial_id(spec, period, inventory_only=True, member_preflight=attempt_id)


def _reviewed_weather_inventory(ledger, spec, previous, period, attempt_id):
    from .production import _jilin_page_requests_unsent

    error = "jilin_weather_inventory_not_reviewable"
    previous_period = previous.get("period")
    predecessor = previous.get("replaces_member_preflight")
    followup = (predecessor, attempt_id) in {(40939, 43712), (43712, 51961)}
    if (spec.id != "JL300" or previous.get("inventory_only") is not True
            or previous.get("approval") != APPROVAL or not isinstance(previous_period, str)
            or previous_period > period or predecessor is not None and not followup
            or previous.get("status") != "review" or bool(previous.get("preliminary_inventory")) != followup
            or previous.get("max_queries") != 0 or previous.get("queries") or previous.get("dirty")
            or not previous.get("native")
            or previous.get("reason") != "jilin_filter_inventory_requires_option_proof"
            or previous["proof_id"] != _trial_id(spec, previous_period, inventory_only=True, member_preflight=predecessor)):
        raise ValueError(error)
    survey = json.loads(_artifact(evidence_directory(ledger.path.parent), previous["native"]))
    selectors = [field for field in survey["controls"] if field.get("pagination") is False]
    keys = ("position", "label", "kind", "nativeValue", "modelBound", "disabled", "multiple")
    weather_fields = [(position, label, "element", "", True, False, False)
                      for position, label in enumerate(("省份", "城市", "区县"), 1)]
    if (survey.get("control_count") != 3 or survey.get("complete") is not False
            or survey.get("dataset") != spec.id or survey.get("period") != previous_period
            or survey.get("attempt") != attempt_id or survey.get("menu_path") != spec.source.get("menu_path")
            or "fixed_member_type" in survey or survey.get("branches") is not None
            or [tuple(field.get(key) for key in keys) for field in selectors] != weather_fields
            or survey.get("opened") != [{"position": position, "options": None} for position in range(1, 4)]
            or not _jilin_page_requests_unsent(ledger, attempt_id, spec.request["path"])
            or attempt_id in archived_responses(ledger.path.parent)):
        raise ValueError(error)
    inventory_attempt(ledger, spec, previous_period, previous["proof_id"], attempt_id)
    return _trial_id(spec, period, inventory_only=True, member_preflight=attempt_id)


def _reviewed_jl577_inventory(ledger, spec, previous, period, account_alias, attempt_id):
    from .production_jilin_review import _jsonl

    prior_period = "2026-11-25"
    reason = "observation_unexpected_business_status"
    error = "jilin_market_inventory_not_reviewable"
    proof_id = _trial_id(spec, prior_period, inventory_only=True)
    if ((spec.id, attempt_id) != ("JL577", 43118) or spec.period["kind"] != "snapshot" or period < prior_period
            or previous.get("period") != prior_period or previous.get("proof_id") != proof_id
            or (previous.get("status"), previous.get("reason"), previous.get("approval"), previous.get("max_queries"))
            != ("review", reason, APPROVAL, 0) or previous.get("inventory_only") is not True
            or any(previous.get(key) for key in ("native", "queries", "dirty", "replaces_member_preflight"))):
        raise ValueError(error)
    scope = proof_scope(proof_id, {}) + ".inventory"
    identity = TaskIdentity("jilin", account_alias, spec.id, {"kind": "snapshot", "label": prior_period},
                            {"_page_size": spec.request["pagination"]["page_size"], "_jilin_filter_inventory": proof_id}, 1)
    row = ledger.db.execute("SELECT a.id,a.kind,a.scope,a.outcome,a.reason,i.identity_key,i.identity_json FROM attempts a "
                            "JOIN attempt_identities i ON a.id=i.attempt_id WHERE a.dataset=? AND a.finished_at IS NOT NULL "
                            "AND a.id NOT IN (SELECT attempt_id FROM released_attempts) ORDER BY a.id DESC LIMIT 1",
                            (spec.id,)).fetchone()
    if row is None or tuple(row) != (attempt_id, "collect", scope, "not_sent", reason,
                                     identity.key, canonical(identity.document()).decode()):
        raise ValueError(error)
    wire = ledger.db.execute("SELECT run,sequence,path,charged,outcome,http_status,reason FROM production_requests "
                             "WHERE attempt_id=? ORDER BY sequence", (attempt_id,)).fetchall()
    stopped = [item for item in wire if item["outcome"] == "stopped"]
    if (len(stopped) != 1 or tuple(stopped[0])[2:] != (JL577_OPTIONAL_ENTRY, 1, "stopped", 200, reason)
            or any(item["charged"] and item["path"] == spec.request["path"]
                   or item["outcome"] not in {"not_sent", "finished", "stopped"} for item in wire)
            or attempt_id in archived_responses(ledger.path.parent)):
        raise ValueError(error)
    run, sequence = tuple(stopped[0])[:2]
    events = [event for _, event in _jsonl(ledger.path.parent / "evidence/production_requests.jsonl")
              if (event.get("official_attempt_id"), event.get("run"), event.get("sequence"), event.get("event"))
              == (attempt_id, run, sequence, "business_response")]
    if (len(events) != 1 or (events[0].get("navigation_stage"), events[0].get("business_status")) != ("section", "5000")
            or any(events[0].get(key) is not True for key in ("headers_received", "finish_confirmed", "response_complete"))):
        raise ValueError(error)
    return _trial_id(spec, period, inventory_only=True, member_preflight=attempt_id)


def _reviewed_jl306_inventory(ledger, state, spec, period, attempt_id):
    from .production_jilin_review import TICKET_FAILURE, _companion_receipt, _proof, _require_no_original

    prior_period = "2026-11-23"
    error = "jilin_regular_report_inventory_not_reviewable"
    if ((spec.id, attempt_id) != ("JL306", 16589) or spec.period["kind"] != "snapshot"
            or period < prior_period):
        raise ValueError(error)
    task = ledger.task(spec.id, prior_period, "")
    receipt = _companion_receipt(ledger, attempt_id)
    rows = ledger.db.execute(
        "SELECT a.*,i.identity_key,r.attempt_id AS released FROM attempts a "
        "LEFT JOIN attempt_identities i ON i.attempt_id=a.id LEFT JOIN released_attempts r ON r.attempt_id=a.id "
        "WHERE a.dataset=? ORDER BY a.id", (spec.id,),
    ).fetchall()
    if (task is None or (task["status"], task["reason"], task["artifact_sha256"])
            != ("failed", "isolated:" + TICKET_FAILURE, None)
            or receipt is None or receipt["approval"] != APPROVAL or not rows):
        raise ValueError(error)
    attempt = rows[-1]
    expected = {"attempt": attempt_id, "dataset": spec.id, "period": prior_period, "scope": "",
                "attempt_scope": "p0001", "identity_key": attempt["identity_key"], "decision": "isolated",
                "reason": "isolated:" + TICKET_FAILURE, "target_not_sent": True}
    entry = json.loads(receipt["entry_json"])
    if ((attempt["id"], attempt["scope"], attempt["reason"]) != (attempt_id, "p0001", TICKET_FAILURE)
            or any(tuple(row[key] for key in ("kind", "period", "outcome", "http_status", "business_status", "released"))
                   != ("collect", prior_period, "not_sent", None, None, None) or row["finished_at"] is None
                   or not row["identity_key"]
                   for row in rows)
            or any(entry.get(key) != value for key, value in expected.items())):
        raise ValueError(error)
    _require_no_original(ledger, ledger.path.parent, state, attempt, "")
    proof = _proof(ledger, ledger.path.parent, attempt, rows[:-1], spec, "isolated")
    if any(entry.get(key) != value for key, value in proof.items()):
        raise ValueError(error)
    return _trial_id(spec, period, inventory_only=True, member_preflight=attempt_id)


def schedule_inventory(province, dataset, period, approval, *, record, replace_unsent_attempt=None):
    from .browser.jilin_navigation import navigation_plan
    from .ledger import Ledger
    from .production import annual_periods
    from .production_handoff import ensure_receipt, validate_scope

    if province.id != "jilin" or approval != APPROVAL:
        raise ValueError("jilin_filter_inventory_approval_required")
    spec = validate_scope(province, [dataset])[dataset]
    kind, pagination = spec.period["kind"], spec.request.get("pagination")
    snapshot = kind == "snapshot"
    if (kind not in ("day", "month", "snapshot") or spec.scopes or not pagination or paging.first_page(pagination) != 1
            or navigation_plan(spec) is None):
        raise ValueError("jilin_filter_inventory_task_unsupported")
    today = periods.today()
    current_day = kind == "day" and period == today.isoformat()
    if snapshot and period != today.isoformat() or not snapshot and (
            period not in annual_periods(spec, today) or not current_day and periods.last_day(kind, period) >= today):
        raise ValueError("jilin_filter_inventory_period_unsupported")
    instance = province.instance().resolve()
    ledger_path = instance / "ledger.sqlite3"
    if not ledger_path.is_file() or ledger_path.resolve() != ledger_path:
        raise ValueError("jilin_filter_inventory_ledger_missing")
    regular_report_review = (spec.id, replace_unsent_attempt) == ("JL306", 16589)
    with closing(Ledger(ledger_path, read_only=True)) as ledger:
        handoff = ensure_receipt(ledger, province)
        if snapshot:
            settled = ledger.db.execute("SELECT 1 FROM tasks WHERE dataset=? AND scope='' "
                                        "AND period<=? AND status IN ('saved','empty') LIMIT 1", (dataset, period)).fetchone()
        else:
            task = ledger.task(dataset, period, "")
            settled = task and task["status"] in ("saved", "empty")
        if dataset not in handoff["scope"] or (not settled and not regular_report_review):
            raise ValueError("jilin_filter_inventory_settled_task_required")
    proof_id = _trial_id(spec, period, inventory_only=True)
    state = StateStore(instance / "state")
    reservation = {"proof_id": proof_id, "status": "pending", "period": period, "approval": approval,
                   "inventory_only": True, "max_queries": 0, "queries": {}, "native": None, "dirty": False}
    receipt = {"dataset": dataset, "period": period, "proof_id": proof_id, "max_queries": 0}
    with state._edit_state_map(TRIALS) as plans:
        previous = plans.get(dataset)
        if replace_unsent_attempt is not None:
            with closing(Ledger(ledger_path, read_only=True)) as ledger:
                if regular_report_review:
                    if previous is not None:
                        raise ValueError("jilin_filter_trial_already_reserved")
                    proof_id = _reviewed_jl306_inventory(ledger, state, spec, period, replace_unsent_attempt)
                elif dataset == "JL577" and previous:
                    proof_id = _reviewed_jl577_inventory(ledger, spec, previous, period, handoff["account_alias"],
                                                         replace_unsent_attempt)
                elif previous and previous.get("reason") == "jilin_filter_inventory_requires_option_proof":
                    review = _reviewed_weather_inventory if dataset == "JL300" else _reviewed_fixed_member_inventory
                    proof_id = review(ledger, spec, previous, period, replace_unsent_attempt)
                    reservation["preliminary_inventory"] = previous["native"]
                else:
                    proof_id = _reviewed_member_preflight(ledger, spec, previous, period, 0,
                                                          handoff["account_alias"], replace_unsent_attempt)
            changes = {"proof_id": proof_id, "replaces_member_preflight": replace_unsent_attempt}
            reservation.update(changes)
            receipt.update(changes)
        elif previous is not None:
            previous_id = previous.get("proof_id")
            if (not isinstance(previous_id, str) or not SHA256.fullmatch(previous_id) or previous_id == proof_id
                    or previous != {**reservation, "proof_id": previous_id}):
                raise ValueError("jilin_filter_trial_already_reserved")
            previous_scope = proof_scope(previous_id, {})
            with closing(Ledger(ledger_path, read_only=True)) as ledger:
                observed = ledger.db.execute("SELECT 1 FROM attempts WHERE dataset=? AND (scope=? OR scope GLOB ?)",
                                             (dataset, previous_scope, previous_scope + ".*")).fetchone()
            survey_dir = instance / "state" / "jilin_filter_surveys" / dataset
            if observed or any(os.path.lexists(survey_dir / name) for name in (
                    previous_id + ".json", previous_id + "-inventory.json")):
                raise ValueError("jilin_filter_inventory_previous_attempt_recorded")
            reservation["replaces_unsent_inventory"] = previous_id
            receipt["replaces_unsent_inventory"] = previous_id
        record()
        plans[dataset] = reservation
    return receipt


def pending_task(engine, enabled, *, started_only=False):
    plans = engine.state.read(TRIALS, {})
    for spec in enabled:
        if (plan := plans.get(spec.id)) and started(plan):
            return {"dataset": spec.id, "period": plan["period"], "scope": proof_scope(plan["proof_id"], {})}
    if started_only:
        return None
    for spec in enabled:
        if (plan := plans.get(spec.id)) and plan.get("status") == "pending":
            if plan.get("wait_for_period_close") and plan["period"] >= periods.today().isoformat():
                continue
            return {"dataset": spec.id, "period": plan["period"], "scope": proof_scope(plan["proof_id"], {})}
    return None


def needs_default_reset(engine, dataset):
    plan = engine.state.read(TRIALS, {}).get(dataset, {})
    return plan if plan.get("dirty") else None


def reset_default(engine, dataset, plan):
    _save_plan(engine.state, dataset, plan, dirty=False)


def _survey(instance, dataset, proof_id, directory):
    surveys = instance / "state" / "jilin_filter_surveys" / dataset
    marker = surveys / (proof_id + ".json")
    if marker.resolve() != marker or not marker.is_file():
        raise ValueError("jilin_filter_trial_survey_missing")
    digest = json.loads(marker.read_bytes())["sha256"]
    if not isinstance(digest, str) or not SHA256.fullmatch(digest):
        raise ValueError("jilin_filter_trial_survey_invalid")
    source = surveys / (digest + ".json")
    if source.resolve() != source or not source.is_file():
        raise ValueError("jilin_filter_trial_survey_missing")
    raw = source.read_bytes()
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("jilin_filter_trial_survey_invalid")
    save_bytes(directory / "originals" / digest, raw)
    return digest, raw


def _next_query(spec, plan, directory):
    if plan["native"] is None:
        return {}, 1, None
    raw = _artifact(directory, plan["native"])
    tree = tree_from_survey(json.loads(raw))
    if tree is None:
        raise ValueError("jilin_filter_trial_required_control_missing")
    scopes = [{}, *_scope_paths(tree)]
    used = _used_queries(plan)
    if used + sum(1 for view in scopes if scope_key(view) not in plan["queries"]) > plan["max_queries"]:
        raise ValueError("jilin_filter_trial_budget_exhausted")
    for view in scopes:
        query = plan["queries"].get(scope_key(view))
        if query is None or len(query["pages"]) < query["expected"]:
            return view, len(query["pages"]) + 1 if query else 1, raw
    return None


def _used_queries(plan):
    return sum(len(entry["pages"]) for entry in plan["queries"].values()) + plan.get("last_recovery", {}).get("charged_retries", 0)


def stage_empty_trial(province, dataset, approval, *, record):
    from .ledger import Ledger
    from .production_handoff import ensure_receipt, validate_scope

    if province.id != "jilin" or approval != APPROVAL:
        raise ValueError("jilin_empty_trial_approval_required")
    spec = validate_scope(province, [dataset])[dataset]
    rule = empty_witness_rule(spec)
    if rule is None or spec.scopes or spec.source.get("filter_coverage_sha256"):
        raise ValueError("jilin_empty_trial_dataset_unreviewed")
    instance = province.instance().resolve()
    directory = evidence_directory(instance)
    state = StateStore(instance / "state")
    with state._edit_state_map(TRIALS) as plans, closing(Ledger(instance / "ledger.sqlite3", read_only=True)) as ledger:
        plan = plans.get(dataset, {})
        period = plan.get("period")
        if (dataset not in ensure_receipt(ledger, province)["scope"] or period not in rule[0]
                or (plan.get("status"), plan.get("reason"), plan.get("approval")) !=
                ("review", NONEMPTY_WITNESS_REQUIRED, APPROVAL) or plan.get("proof_id") != _trial_id(spec, period)):
            raise ValueError("jilin_empty_trial_unreviewable")
        current = {"proof_id": plan["proof_id"], "period": period, "native": plan["native"],
                   "queries": {key: entry["pages"] for key, entry in plan["queries"].items()}}
        history = plan.get("empty_witness_history", {})
        if period in history:
            raise ValueError("jilin_empty_trial_period_reused")
        rounds = {label: witness for label, witness in history.items() if label in rule[0]}
        rounds[period] = current
        receipt = replay_empty_witnesses(spec, directory, rounds, ledger=ledger, response_refs=archived_responses(instance))
        payload = canonical({**receipt, "witness": rounds})
        digest = hashlib.sha256(payload).hexdigest()
        record()
        save_bytes(directory / (dataset + ".candidate.json"), payload)
        plans[dataset] = {**plan, "status": "completed", "reason": None, "result": EMPTY_WITNESS_MODE,
                          "receipt_sha256": digest}
    state.event("jilin_filter_trial_completed", dataset=dataset, period=period, mode=EMPTY_WITNESS_MODE, sha256=digest)
    return {"dataset": dataset, "periods": receipt["periods"], "mode": EMPTY_WITNESS_MODE, "sha256": digest}


def queue_nonempty_recheck(engine, spec, period, page_count):
    digest = spec.source.get("filter_coverage_sha256")
    if not digest or spec.scopes:
        return
    rule = empty_witness_rule(spec)
    if rule is None or period <= max(rule[0]):
        return
    if spec.period["kind"] == "snapshot" and period != periods.today().isoformat():
        return
    admission = engine.state.read("jilin_filter_admissions", {}).get(spec.id, {})
    if (admission.get("mode"), admission.get("sha256")) != (EMPTY_WITNESS_MODE, digest):
        return
    proof_id = _trial_id(spec, period)
    scope = collection_page_scope(proof_scope(proof_id, {}), 1)
    with engine.state._edit_state_map(TRIALS) as plans:
        previous = plans.get(spec.id, {})
        if ((previous.get("status"), previous.get("result"), previous.get("receipt_sha256")) !=
                ("completed", EMPTY_WITNESS_MODE, digest) or previous.get("empty_recheck")
                or engine.ledger.db.execute("SELECT 1 FROM attempts WHERE dataset=? AND period=? AND scope=?",
                                            (spec.id, period, scope)).fetchone()):
            return
        budget = min(1000, (rule[1] + 1) * page_count)
        engine.state.event("jilin_empty_filter_first_nonempty", dataset=spec.id, period=period, max_queries=budget,
                           supersedes=digest, approval=APPROVAL)
        plans[spec.id] = {"proof_id": proof_id, "status": "pending", "period": period, "approval": APPROVAL,
                          "max_queries": budget, "queries": {}, "native": None, "dirty": previous.get("dirty", False),
                          "empty_recheck": {"sha256": digest, "anchor": previous["period"]}}


def _trial_receipt(spec, plan, directory, ledger, response_refs):
    raw = _artifact(directory, plan["native"])
    survey = json.loads(raw)
    queries = {key: entry["pages"] for key, entry in plan["queries"].items()} if survey["control_count"] else {}
    witness = {"proof_id": plan["proof_id"], "native": plan["native"], "period": plan["period"], "queries": queries}
    if plan.get("inventory_only"):
        witness["inventory_only"] = True
    if plan.get("previous_native") is not None:
        witness["previous_native"] = plan["previous_native"]
    schema = PAGED_OPTION_SCHEMA if spec.id in PAGED_OPTION_DATASETS and survey["control_count"] else RECEIPT_SCHEMA
    receipt = replay_witness(spec, directory, witness, ledger=ledger, response_refs=response_refs, schema=schema)
    payload = canonical({**receipt, "witness": witness})
    digest = hashlib.sha256(payload).hexdigest()
    return receipt, payload, digest


def stage_paged_option_trial(province, dataset, approval, *, dry_run, record):
    from .ledger import Ledger
    from .production_handoff import ensure_receipt, validate_scope

    error = "jilin_paged_option_trial_unreviewable"
    if province.id != "jilin" or approval != APPROVAL or dataset not in PAGED_OPTION_DATASETS:
        raise ValueError(error)
    spec = validate_scope(province, [dataset])[dataset]
    instance = province.instance().resolve()
    directory = evidence_directory(instance)
    state = StateStore(instance / "state")
    plans_context = nullcontext(state.read(TRIALS, {})) if dry_run else state._edit_state_map(TRIALS)
    with plans_context as plans, closing(Ledger(instance / "ledger.sqlite3", read_only=True)) as ledger:
        plan = plans.get(dataset, {})
        used = sum(len(query["pages"]) for query in plan.get("queries", {}).values())
        if (dataset not in ensure_receipt(ledger, province)["scope"] or spec.scopes
                or (plan.get("status"), plan.get("reason"), plan.get("approval"))
                != ("review", CROSS_PAGE_DUPLICATE, APPROVAL) or plan.get("inventory_only")
                or not plan.get("native") or not 0 < used <= plan.get("max_queries", 0)):
            raise ValueError(error)
        receipt, payload, digest = _trial_receipt(spec, plan, directory, ledger, archived_responses(instance))
        if (receipt["schema"] != PAGED_OPTION_SCHEMA
                or spec.source.get("filter_coverage_sha256", digest) != digest):
            raise ValueError(error)
        if not dry_run:
            record()
            save_bytes(directory / (dataset + ".candidate.json"), payload)
            plans[dataset] = {**plan, "status": "completed", "reason": None, "result": receipt["mode"],
                              "receipt_sha256": digest}
    if not dry_run:
        state.event("jilin_filter_trial_completed", dataset=dataset, period=plan["period"],
                    mode=receipt["mode"], sha256=digest)
    duplicates = receipt["option_cross_page_duplicates"]
    return {"dataset": dataset, "period": plan["period"], "mode": receipt["mode"], "sha256": digest,
            "default_rows": receipt["default_rows"], "option_union_rows": receipt["option_union_rows"],
            "missing_from_default": receipt["missing_from_default"], "options_with_cross_page_duplicates": len(duplicates),
            "cross_page_duplicate_rows": sum(duplicates.values()), "option_totals_matched": receipt.get("option_totals_matched")}


def _finish(engine, spec, plan, directory):
    receipt, payload, digest = _trial_receipt(spec, plan, directory, engine.ledger,
                                              archived_responses(engine.instance.resolve()))
    save_bytes(directory / (spec.id + ".candidate.json"), payload)
    _save_plan(engine.state, spec.id, plan, status="completed", result=receipt["mode"], receipt_sha256=digest)
    engine.state.event("jilin_filter_trial_completed", dataset=spec.id, period=plan["period"],
                       mode=receipt["mode"], sha256=digest)


async def _capture_inventory(engine, spec, period, plan, directory):
    if spec.period["kind"] == "snapshot" and period != periods.today().isoformat():
        raise ValueError("jilin_filter_inventory_snapshot_anchor_expired")
    proof_id = plan["proof_id"]
    scope = proof_scope(proof_id, {}) + ".inventory"
    if engine.ledger.db.execute("SELECT 1 FROM attempts WHERE dataset=? AND period=? AND scope=?",
                                (spec.id, period, scope)).fetchone():
        raise ValueError("jilin_filter_inventory_attempt_already_recorded")
    pagination = spec.request["pagination"]
    identity = TaskIdentity("jilin", engine.account_alias, spec.id, {"kind": spec.period["kind"], "label": period},
                            {"_page_size": pagination["page_size"], "_jilin_filter_inventory": proof_id}, 1)
    request = paging.apply(spec.build(period, {}), pagination, 1)
    request.update(_jilin_filter_proof=proof_id, _jilin_filter_survey=True, _jilin_filter_inventory=True,
                   _jilin_cold_menu_retry=True)
    if (spec.id, plan.get("replaces_member_preflight")) == ("JL577", 43118):
        request["_jilin_market_inventory_companion_review"] = 43118
    if not plan.get("inventory_only") and not plan.get("refresh_inventory"):
        mapping = spec.source["native_filter_request_binding"]
        request["_jilin_filter_branch_plan"] = {"selectors": sorted(mapping, key=lambda key: int(key.removeprefix("filter_"))),
                                                "max_paths": plan["max_queries"] - 1}
    try:
        await engine.request("collect", request, spec.response, dataset=spec.id, period=period,
                             scope=scope, identity=identity, lane=spec.source.get("lane"))
    except Fault as fault:
        if not (fault.code == "jilin_filter_inventory_finished" and fault.unsent):
            raise
    else:
        raise Fault("jilin_filter_inventory_target_sent", "unknown")
    finally:
        engine.transport.forget_page()
    digest, raw = _survey(engine.instance.resolve(), spec.id, proof_id + "-inventory", directory)
    snapshot = json.loads(raw)
    inventory_attempt(engine.ledger, spec, period, proof_id, snapshot["attempt"])
    return digest, snapshot


async def _refresh_inventory(engine, spec, period, plan, directory):
    digest, snapshot = await _capture_inventory(engine, spec, period, plan, directory)
    previous = json.loads(_artifact(directory, plan["native"]))
    check_inventory_refresh(spec, period, previous, snapshot)
    _save_plan(engine.state, spec.id, plan, native=digest, previous_native=plan["native"], refresh_inventory=False)
    engine.state.event("jilin_filter_inventory_refreshed", dataset=spec.id, period=period, sha256=digest)


async def collect_trial(engine, spec, period, scope):
    from .production import DEFERRED, ProductionTransport, collection_page_result
    from .production_jilin_service_unavailable import RELEASED, PAGE_VIEW_APPROVAL, SITE_SERVICE_UNAVAILABLE
    from .production_jilin_recollect import ZERO_TOTAL_FAILURE

    plan = engine.state.read(TRIALS, {}).get(spec.id)
    if (not plan or plan["status"] != "pending" or plan.get("approval") != APPROVAL or plan["period"] != period
            or plan.get("wait_for_period_close") and (spec.period["kind"] != "day" or period >= periods.today().isoformat())
            or plan["proof_id"] != _trial_id(spec, period, inventory_only=plan.get("inventory_only") is True,
                                              member_preflight=plan.get("replaces_member_preflight"),
                                              restarted_unknown=plan.get("restarted_unknown"),
                                              restarted_unsent=plan.get("restarted_unsent"))
            or scope != proof_scope(plan["proof_id"], {})
            or not isinstance(engine.transport, ProductionTransport) or engine.transport.navigation is None):
        raise Fault("jilin_filter_trial_unreviewed", "local", unsent=True)
    instance = engine.instance.resolve()
    directory = evidence_directory(instance)
    try:
        member_size = member_filter_page_size(spec) if not plan.get("inventory_only") else None
        if (member_size or status_snapshot_filter(spec)) and period != periods.today().isoformat():
            raise ValueError("jilin_filter_trial_snapshot_day_changed")
        if plan.get("inventory_only"):
            if plan["native"] is None:
                digest, survey = await _capture_inventory(engine, spec, period, plan, directory)
                changes = {"native": digest, "controls": survey["control_count"]}
                if survey["control_count"] != 0 or survey["complete"] is not True:
                    changes.update(status="review", reason="jilin_filter_inventory_requires_option_proof")
                _save_plan(engine.state, spec.id, plan, **changes)
                engine.state.event("jilin_filter_inventory_captured", dataset=spec.id, period=period,
                                   sha256=digest, controls=survey["control_count"])
            else:
                _finish(engine, spec, plan, directory)
            return None
        if plan.get("refresh_inventory"):
            await _refresh_inventory(engine, spec, period, plan, directory)
            return None
        if plan["native"] is None and len(spec.source["native_filter_request_binding"]) > 1:
            if not plan["dirty"]:
                _save_plan(engine.state, spec.id, plan, dirty=True)
                plan = {**plan, "dirty": True}
            digest, survey = await _capture_inventory(engine, spec, period, plan, directory)
            if survey.get("branches") is None or survey.get("complete") is not True:
                raise ValueError("jilin_filter_trial_survey_invalid")
            tree_from_survey(survey)
            _save_plan(engine.state, spec.id, plan, native=digest)
            return None
        pending = _next_query(spec, plan, directory)
        if pending is None:
            _finish(engine, spec, plan, directory)
            return None
        selection, page, survey = pending
        used = _used_queries(plan)
        if used >= plan["max_queries"]:
            raise ValueError("jilin_filter_trial_budget_exhausted")
        proof_id = plan["proof_id"]
        attempt_scope = collection_page_scope(proof_scope(proof_id, selection), page)
        retry = plan.get("member_option_preflight", {})
        previous_unsent = retry.get("attempt") if retry.get("scope") == attempt_scope else None
        previous_reviewed = proof_retry_attempts(engine.ledger, spec.id, period, attempt_scope, proof_id)
        known_attempts = set(previous_reviewed)
        if previous_unsent is not None:
            known_attempts.add(previous_unsent)

        def matching_attempts():
            return {row["id"] for row in engine.ledger.db.execute(
                "SELECT id FROM attempts WHERE dataset=? AND period=? AND scope=? "
                f"AND id NOT IN ({RELEASED}) AND NOT (outcome='not_sent' AND reason IS ?)",
                (spec.id, period, attempt_scope, PAGE_VIEW_APPROVAL, SITE_SERVICE_UNAVAILABLE))}

        if matching_attempts() != known_attempts:
            raise ValueError("jilin_filter_trial_attempt_already_recorded")
        pagination = spec.request["pagination"] if member_size is None else {**spec.request["pagination"], "page_size": member_size}
        size = pagination["page_size"]
        identity_retry = {"_jilin_filter_retry_after": previous_reviewed[-1]} if previous_reviewed else {}
        identity = TaskIdentity("jilin", engine.account_alias, spec.id, {"kind": spec.period["kind"], "label": period},
                                {**selection, **identity_retry, "_page_size": size, "_jilin_filter_proof": proof_id}, page)
        request = paging.apply(spec.build(period, {}), pagination, page)
        if member_size:
            if page != 1:
                raise ValueError("jilin_filter_trial_member_requires_one_page")
            step, = request["prepare"]
            request["prepare"] = [{**step, "args": {**step["args"], "memberProofPageSize": member_size,
                                                       "maxPageSize": member_size}}]
            request["args"][2] = member_size
            request["match_request_body"] = {"pageInfo.pageNum": 1, "pageInfo.pageSize": member_size}
        if selection:
            request = bind_native_option(spec, selection, request, survey)
            if not plan["dirty"]:
                _save_plan(engine.state, spec.id, plan, dirty=True)
                plan = {**plan, "dirty": True}
        else:
            request = default_filter_request(spec, request)
        request.update(_jilin_filter_proof=proof_id, _jilin_filter_survey=plan["native"] is None,
                       _jilin_cold_menu_retry=page == 1 and (not selection or member_size is not None))
        empty_table = None
        try:
            result = await engine.request("collect", request, spec.response, dataset=spec.id, period=period,
                                          scope=attempt_scope, identity=identity, lane=spec.source.get("lane"))
            if (selection and plan["queries"][""]["total"] > 0
                    and all(not key or entry["total"] == 0 for key, entry in plan["queries"].items())
                    and paging.get_path(json.loads(result.response.body), pagination["total"]) == 0):
                empty_table = await engine.transport.navigation.filter_empty_view(spec, request)
        finally:
            engine.transport.forget_page()
        attempt, = matching_attempts() - known_attempts
        ledger_query(engine.ledger, spec, period, selection, page, attempt, proof_id)
        digest = hashlib.sha256(result.response.body).hexdigest()
        latest = engine.responses.latest
        if (latest is None or latest[0] != digest or latest[1].parent !=
                engine.responses.directory(spec.id, period, f"attempt_{attempt}")):
            raise ValueError("jilin_filter_trial_original_mismatch")
        save_bytes(directory / "originals" / digest, result.response.body)
        key = scope_key(selection)
        query = plan["queries"].get(key)
        cursor = {"page": page, **({"reported_total": query["total"]} if query is not None else {})}
        _, done = collection_page_result(result, pagination, cursor)
        total = cursor["reported_total"]
        expected = max(1, (total + size - 1) // size)
        if member_size and expected != 1:
            raise ValueError("jilin_filter_trial_member_requires_one_page")
        if used + expected - page + 1 > plan["max_queries"] or done != (page == expected):
            raise ValueError("jilin_filter_trial_budget_exhausted")
        reference = {"dataset": spec.id, "period": period, "scope": key, "page": page,
                     "http_status": 200, "attempt": attempt, "sha256": digest}
        if empty_table is not None:
            view = canonical({**empty_view_context(spec, reference, selection, survey), "table": empty_table})
            reference["empty_view"] = hashlib.sha256(view).hexdigest()
            save_bytes(directory / "originals" / reference["empty_view"], view)
        pages = [*query["pages"], reference] if query is not None else [reference]
        queries = {**plan["queries"], key: {"total": total, "expected": expected, "pages": pages}}
        native = plan["native"]
        if native is None:
            native, raw = _survey(instance, spec.id, proof_id, directory)
            snapshot = json.loads(raw)
            if snapshot.get("attempt") != attempt or snapshot.get("complete") is not True:
                raise ValueError("jilin_filter_trial_survey_invalid")
        _save_plan(engine.state, spec.id, plan, native=native, queries=queries)
        return result
    except Fault as fault:
        if fault.code == "spacing_not_elapsed" or (fault.code in DEFERRED and (
                "attempt_scope" not in locals() or not matching_attempts() - known_attempts)):
            raise
        _save_plan(engine.state, spec.id, plan, status="review", reason=fault.code)
        engine.state.event("jilin_filter_trial_review", dataset=spec.id, period=period, reason=fault.code)
        if (spec.id in PAGED_OPTION_DATASETS and fault.code in ("production_site_unavailable", ZERO_TOTAL_FAILURE)
                and "attempt_scope" in locals()):
            fresh = matching_attempts() - known_attempts
            if len(fresh) == 1:
                _review_site_failure(engine, spec, fresh.pop(), fault.code)
        if fault.unsent and fault.category == "local" or fault.category == "site_data" and fault.http_status == 200:
            return None
        raise
    except (ValueError, KeyError, TypeError, OSError) as error:
        reason = str(error) if isinstance(error, ValueError) and str(error).startswith("jilin_filter_") else "jilin_filter_trial_evidence_invalid"
        _save_plan(engine.state, spec.id, plan, status="review", reason=reason)
        engine.state.event("jilin_filter_trial_review", dataset=spec.id, period=period, reason=reason)
        return None
