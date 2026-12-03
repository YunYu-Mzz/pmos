"""Approve and seed explicit option keys for datasets already in a production handoff."""
from contextlib import closing
import hashlib

from .browser.observation import province_owner
from .contracts import canonical
from .ledger import Ledger, validate_ledger_path
from .production_accounting import dated_option_list, scoped_option_binding
from .production_handoff import ensure_receipt, validate_scope
from .production_option_lists import dated_option_lists
from .production_recheck import has_period_matcher
from .province_registry import registration
from .state import now_iso


def approved_scopes(ledger):
    approved = {}
    if ledger._table_exists("production_scope_backfills"):
        for dataset, scope in ledger.db.execute(
            "SELECT DISTINCT item.key, scope.value FROM production_scope_backfills, "
            "json_each(receipt_json,'$.datasets') item, json_each(item.value,'$.scope_keys') scope"
        ):
            approved.setdefault(dataset, set()).add(scope)
    return approved


def _plan(ledger, province, specs, names, day):
    from .production import annual_periods, pending_requests

    handoff = ensure_receipt(ledger, province)
    if ledger.unsettled() or pending_requests(ledger):
        raise ValueError("production_unsettled_requires_review")
    approved = approved_scopes(ledger)
    multi = registration(province.id).production_multi_field_options
    datasets, missing = {}, []
    for name in names:
        if name not in handoff["scope"]:
            raise ValueError("dataset_outside_handoff_scope:" + name)
        spec = specs[name]
        if (not spec.keep_unscoped_legacy or not spec.scoped_request or spec.period["kind"] != "day"
                or "pagination" in spec.request):
            raise ValueError("scope_backfill_requires_legacy_and_scoped_requests:" + name)
        if any(session.get("keepalive_dataset") == name for session in (handoff["session"], province.session)):
            raise ValueError("scope_backfill_keepalive_dataset:" + name)
        due = annual_periods(spec, day)
        options = spec.scope_items()
        for _, values in options:
            period = day.isoformat()
            request = spec.build(period, values)
            binding = scoped_option_binding(request, period, values, multi=multi, template=spec.request_for_scope(values))
            if (not has_period_matcher(spec, values) or binding is None or binding.get("dateOptionListPath")
                    and (len(values) != 1 or dated_option_list(binding, request["path"], period) is None
                         or "dateOptionLists" in binding)):
                raise ValueError("scope_backfill_option_binding_required:" + name)
            dated_option_lists(binding, request["path"], period, values)
        keys = sorted(key for key, _ in options)
        existing = set(map(tuple, ledger.db.execute("SELECT period,scope FROM tasks WHERE dataset=? AND scope<>''", (name,))))
        new = [(name, period, key) for period in due for key in keys if (period, key) not in existing]
        missing.extend(new)
        datasets[name] = {"scope_keys": keys, "first_period": min(due, default=None), "last_period": max(due, default=None),
                          "periods": len(due), "new_tasks": len(new), "new_scopes": len(set(keys) - approved.get(name, set())),
                          "spec_sha256": hashlib.sha256(canonical(spec.to_json())).hexdigest()}
    return {"province": province.id, "handoff_receipt_sha256": handoff["receipt_sha256"], "datasets": datasets,
            "new_tasks": len(missing)}, missing


def backfill_scopes(province, names, *, approval=None, dry_run=False):
    from . import periods
    from .production_quarantine import _stopped_worker, _unchanged_ledger

    if not registration(province.id).production_scoped_options:
        raise ValueError("production_scope_backfill_not_registered")
    if not dry_run and (not isinstance(approval, str) or not approval.strip()):
        raise ValueError("approval_required")
    instance = province.instance().resolve()
    path = instance / "ledger.sqlite3"
    if not path.is_file() or path.is_symlink():
        raise ValueError("production_handoff_required")
    path = validate_ledger_path(path)
    with province_owner(province.id, create=False), _stopped_worker(instance):
        specs, day = validate_scope(province, names), periods.today()
        with _unchanged_ledger(path) as ledger:
            result, missing = _plan(ledger, province, specs, names, day)
        if dry_run:
            return {**result, "dry_run": True}
        if not missing and not any(item["new_scopes"] for item in result["datasets"].values()):
            return {**result, "receipt_sha256": None}
        with closing(Ledger(path)) as ledger, ledger.db as db:
            db.execute("BEGIN IMMEDIATE")
            if _plan(ledger, province, specs, names, day) != (result, missing):
                raise ValueError("scope_backfill_plan_changed")
            at = ledger.clock()
            db.executemany("INSERT INTO tasks(dataset,period,scope,status,created_at,updated_at) VALUES(?,?,?,'pending',?,?)",
                           ((*key, at, at) for key in missing))
            receipt = canonical({**result, "approval": approval, "at": now_iso()})
            digest = hashlib.sha256(receipt).hexdigest()
            db.execute("CREATE TABLE IF NOT EXISTS production_scope_backfills("
                       "id INTEGER PRIMARY KEY,receipt_json TEXT NOT NULL,receipt_sha256 TEXT NOT NULL)")
            db.execute("INSERT INTO production_scope_backfills(receipt_json,receipt_sha256) VALUES (?,?)", (receipt.decode(), digest))
    return {**result, "receipt_sha256": digest}
