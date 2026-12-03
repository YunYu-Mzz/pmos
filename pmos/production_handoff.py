"""First handoff from the stopped sampling owner, using the common receipt."""
from contextlib import ExitStack, closing, contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile

from . import periods, queue_compat
from .archive import Archive
from .browser.jilin_navigation import navigation_plan
from .browser.observation import ensure_unblocked
from .contracts import TaskIdentity, canonical, period_matches
from .engine import task_identity
from .faults import Fault
from .ledger import Ledger
from .production_accounting import initialize_accounting
from .spec import reviewed_component_timeout, scope_key
from .state import StateStore

SOURCE = "new-province-sampling-ledger"


def validate_scope(province, names, *, specs=None):
    if specs is None:
        specs = province.datasets()
    if not isinstance(names, list) or not names or any(not isinstance(name, str) for name in names):
        raise ValueError("production_scope_invalid")
    if len(names) != len(set(names)):
        raise ValueError("production_scope_invalid")
    for name in names:
        spec = specs.get(name)
        if (spec is None or spec.status != "enabled" or spec.request.get("transport") != "component"
                or spec.documents or spec.request.get("action") is not None
                or spec.request.get("capture", "response") != "response"
                or any(step.get("args", {}).get("pending") is True for step in spec.request.get("prepare", [])
                       if isinstance(step.get("args"), dict))):
            raise ValueError("production_scope_requires_enabled_component")
        contract = spec.source.get("decoder_contract")
        pagination = spec.request.get("pagination")
        if not isinstance(contract, dict) or not contract or contract.get("shape") == "unreviewed":
            raise ValueError("production_decoder_contract_required")
        if pagination and not pagination.get("total"):
            raise ValueError("production_pagination_total_required")
        reviewed_component_timeout(spec.request)
        navigation_plan(spec)
    return specs


@contextmanager
def stopped_sampling(instance):
    with ExitStack() as stack:
        for path in (instance / "observation.lock", instance / "state" / ".worker.lock"):
            try:
                descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            except OSError:
                raise ValueError("sampling_owner_stop_evidence_missing") from None
            stack.callback(os.close, descriptor)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError("sampling_owner_still_active") from None
        ensure_unblocked(instance)
        yield


def _read_only(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError("sampling_ledger_missing")
    return sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)


def frozen_sampling(source_instance, province, account_alias, directory):
    """A SQLite backup includes committed WAL pages and can be hashed as one file."""
    backup = directory / "sampling-ledger.sqlite3"
    with closing(_read_only(source_instance / "ledger.sqlite3")) as source:
        with closing(sqlite3.connect(backup)) as target:
            source.backup(target)
            rows = _sampling_rows(target, province, account_alias)
    with backup.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    return rows, digest, backup


def _sampling_rows(db, province, account_alias):
    db.row_factory = sqlite3.Row
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"sampling_sessions", "sampling_requests", "attempt_identities", "attempts", "migration_owner"} <= tables:
        raise ValueError("sampling_ledger_contract_missing")
    if (db.execute("SELECT 1 FROM attempts WHERE outcome='pending'").fetchone()
            or db.execute("SELECT 1 FROM sampling_requests WHERE outcome='pending'").fetchone()
            or db.execute("SELECT 1 FROM sampling_sessions WHERE outcome='running'").fetchone()):
        raise ValueError("sampling_handoff_unsettled")
    owners = [tuple(row) for row in db.execute("SELECT province,account_alias FROM migration_owner")]
    if owners != [(province, account_alias)]:
        raise ValueError("sampling_handoff_account_mismatch")
    rows = []
    for row in db.execute("SELECT a.id,a.kind,a.dataset,a.outcome,i.identity_key,i.identity_json "
                          "FROM attempts a LEFT JOIN attempt_identities i ON i.attempt_id=a.id "
                          "WHERE a.outcome!='not_sent' ORDER BY a.id"):
        if row["kind"] != "sample" or not row["identity_json"]:
            raise ValueError("sampling_handoff_identity_missing")
        try:
            value = json.loads(row["identity_json"])
            if not isinstance(value, dict) or "version" not in value:
                raise ValueError()
            identity = TaskIdentity(**{name: field for name, field in value.items() if name != "version"})
            matches = (identity.document() == value and identity.key == row["identity_key"]
                       and identity.dataset == row["dataset"]
                       and (identity.province, identity.account_alias) == (province, account_alias))
        except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
            matches = False
        if not matches:
            raise ValueError("sampling_handoff_identity_mismatch")
        state = {"success": "saved", "empty": "empty", "failed": "failed", "unknown": "unknown"}.get(row["outcome"])
        if state is None:
            raise ValueError("sampling_handoff_outcome_invalid")
        rows.append(queue_compat.LegacyTask(f"sample-attempt:{row['id']}", identity.dataset, row["outcome"],
                                           state, True, identity, facts_sha256=hashlib.sha256(canonical(dict(row))).hexdigest()))
    return rows


def verified_manifest(instance, rows, specs):
    """Return verified sample originals indexed by the official attempt."""
    root = instance / "samples"
    manifest = root / "manifest.jsonl"
    if not manifest.is_file():
        return {}
    if manifest.resolve() != manifest:
        raise ValueError("sampling_handoff_archive_mismatch")
    expected = {int(row.legacy_key.split(":")[1]): row for row in rows if row.state in ("saved", "empty")}
    verified = {}
    with manifest.open(encoding="utf-8") as stream:
        for line in stream:
            try:
                record = json.loads(line)
            except ValueError:
                raise ValueError("sampling_handoff_archive_mismatch") from None
            if not isinstance(record, dict):
                raise ValueError("sampling_handoff_archive_mismatch")
            attempt = record.get("official_attempt_id")
            if "official_attempt_id" in record and (type(attempt) is not int or attempt < 1):
                raise ValueError("sampling_handoff_archive_mismatch")
            row = expected.get(attempt)
            if row is None:
                continue
            identity, spec = row.identity, specs.get(row.dataset)
            kind = spec.period["kind"] if spec is not None else identity.period["kind"]
            period, page = record.get("period"), record.get("page")
            scope = scope_key({key: value for key, value in identity.dimensions.items() if key != "_page_size"})
            expected_scope = ".".join(part for part in (scope, f"p{identity.page}"
                                      if identity.page is not None else "") if part)
            if (attempt in verified or record.get("identity_key") != identity.key
                    or record.get("dataset") != row.dataset or not period_matches(period, kind, identity.period)
                    or record.get("scope", "") != expected_scope or "page" not in record
                    or type(page) is not type(identity.page) or page != identity.page
                    or not isinstance(record.get("path"), str)):
                raise ValueError("sampling_handoff_archive_mismatch")
            if spec is not None:
                try:
                    rebuilt = task_identity(identity.province, identity.account_alias, spec, period, scope, page=page)
                    matches = rebuilt.key == identity.key
                except (KeyError, TypeError, ValueError, Fault):
                    matches = False
                if not matches:
                    raise ValueError("sampling_handoff_archive_mismatch")
            path = root / record["path"]
            if not path.is_relative_to(root) or path.resolve() != path or not path.is_file():
                raise ValueError("sampling_handoff_archive_mismatch")
            with path.open("rb") as file:
                if hashlib.file_digest(file, "sha256").hexdigest() != record.get("sha256"):
                    raise ValueError("sampling_handoff_archive_mismatch")
            verified[attempt] = (record, path)
    return verified


def ensure_receipt(ledger, province):
    receipt = ledger.handoff()
    if not receipt or receipt["province"] != province.id or not any(
            entry["source_id"] == SOURCE for entry in receipt["snapshots"]):
        raise ValueError("production_sampling_handoff_required")
    return receipt


def first_handoff(province, args, *, code_revision, record):
    target = province.instance().resolve()
    source = args.sample_instance.resolve()
    if target == source or target.is_relative_to(source) or source.is_relative_to(target):
        raise ValueError("production_fresh_instance_required")
    profiles = province.directory.parent.resolve()
    release = profiles.parent
    packaged = any((release / name).exists() for name in ("RELEASE.json", "SHA256SUMS"))
    if target.is_relative_to(profiles) or (packaged and target.is_relative_to(release)):
        raise ValueError("production_instance_inside_release")
    if target.exists() and any(target.iterdir()):
        raise ValueError("production_fresh_instance_required")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", args.account_alias):
        raise ValueError("sampling_account_alias_invalid")
    if not 1 <= args.budget <= 1000:
        raise ValueError("handoff_request_budget_invalid")
    names = args.datasets.split(",")
    specs = validate_scope(province, names)
    day = periods.parse("day", args.trial_date)
    if day > periods.today():
        raise ValueError("production_trial_date_in_future")
    planned = {}
    for name in names:
        spec = specs[name]
        period = periods.value_of(spec.period["kind"], day)
        if period not in spec.periods_to_collect(on=day):
            raise ValueError("production_trial_period_outside_spec")
        planned[name] = period
    session = {"keepalive_dataset": args.keepalive_dataset, "keepalive_period": args.keepalive_period, "probe": None}
    if bool(args.keepalive_dataset) != bool(args.keepalive_period):
        raise ValueError("production_keepalive_needs_dataset_and_period")
    if args.keepalive_dataset:
        spec = specs.get(args.keepalive_dataset)
        if args.keepalive_dataset not in names or spec.scopes or spec.period["kind"] == "snapshot":
            raise ValueError("production_keepalive_spec_invalid")
        periods.validate(spec.period["kind"], args.keepalive_period)
    with stopped_sampling(source), tempfile.TemporaryDirectory(prefix="pmos-sampling-ledger-") as directory:
        from .production_jilin_filter_coverage import require_coverage
        coverage_specs = {name: specs[name] for name in names}
        require_coverage(province, coverage_specs, instance=source, transferred=True)
        rows, digest, backup = frozen_sampling(source, province.id, args.account_alias, Path(directory))
        originals = verified_manifest(source, rows, specs)
        if args.keepalive_dataset and not any(row.state == "saved" and row.dataset == args.keepalive_dataset
                and period_matches(args.keepalive_period, spec.period["kind"], row.identity.period)
                and row.identity.page in (None, 1)
                and int(row.legacy_key.split(":")[1]) in originals for row in rows):
            raise ValueError("production_keepalive_evidence_missing")
        code_sha, _ = code_revision()
        from .ledger import validate_ledger_path
        validate_ledger_path(target / "ledger.sqlite3")
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.TemporaryDirectory(dir=target.parent, prefix=".pmos-handoff-") as temporary:
            staged = Path(temporary)
            if province.id == "jilin":
                from .production_jilin_filter_coverage import evidence_directory, stage_coverage

                stage_coverage(evidence_directory(source), evidence_directory(staged), names)
                require_coverage(province, coverage_specs, instance=staged, transferred=True)
            record(instance=staged)
            receipt = _stage_handoff(staged, province, args, names, specs, planned, session,
                                     rows, digest, backup, originals, code_sha)
            os.rename(staged, target)
    return {"province": province.id, "receipt_sha256": receipt["receipt_sha256"],
            "sampling_ledger_sha256": digest, "tombstones": len(rows), "trial_periods": planned, "budget": args.budget}


def _stage_handoff(target, province, args, names, specs, planned, session, rows, digest, backup, originals, code_sha):
    from .browser.observation import save_bytes

    with closing(Ledger(target / "ledger.sqlite3")) as ledger:
        initialize_accounting(ledger)
        queue_compat.import_sampling_shadow(ledger, rows, province.id, args.account_alias, snapshot_sha256=digest)
        archive = Archive(target / "samples", province.id)
        for row in rows:
            attempt = int(row.legacy_key.split(":")[1])
            if row.identity.page is None or attempt not in originals:
                continue
            sample, path = originals[attempt]
            copied = archive.store(row.dataset, sample["period"], path.read_bytes(), path.suffix, scope=sample["scope"],
                                   acquisition="sampling_handoff", identity_key=row.identity.key, source_attempt_id=attempt)
            ledger._write("INSERT OR REPLACE INTO production_sample_pages VALUES(?,?,?,?)",
                          (row.identity.key, copied["path"], copied["sha256"], row.state))
        # Retain the exact WAL-inclusive snapshot named in the receipt.
        save_bytes(target / "evidence" / "sampling-ledger.sqlite3", backup.read_bytes())
        receipt = ledger.grant_handoff({
            "version": 1, "province": province.id, "account_alias": args.account_alias,
            "legacy_owner": {"stopped_evidence": {
                "source": SOURCE, "observation_and_worker_locks_held": True, "unfinished_requests": 0,
                "sampling_ledger_sha256": digest}},
            "snapshots": [{"source_id": SOURCE, "snapshot_sha256": digest}],
            "scope": names, "request_budget": args.budget, "code_sha": code_sha,
            "approval": args.approval, "session": session, "seeding": "legacy_pending_only",
        })
        for name, period in planned.items():
            for scope, _ in specs[name].scope_items():
                ledger.seed(name, [period], scope)
        StateStore(target / "state").set_control(collect=True, stop_all=False)
    return receipt
