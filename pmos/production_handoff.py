"""First handoff from the stopped sampling owner, using the common receipt."""
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile

from . import periods, production_ownership, queue_compat
from .archive import Archive
from .browser.observation import ensure_unblocked
from .contracts import TaskIdentity, canonical, period_matches
from .engine import task_identity
from .faults import Fault
from .ledger import Ledger
from .province_registry import registration
from .production_accounting import initialize_accounting
from .spec import reviewed_component_timeout, scope_key
from .state import StateStore

SOURCE = queue_compat.SAMPLING_LEDGER_SOURCE
OBSERVATION_SOURCE = queue_compat.OBSERVATION_LEDGER_SOURCE


def validate_scope(province, names):
    gate_registration = registration(province.id)
    specs = province.datasets()
    if not isinstance(names, list) or not names or any(not isinstance(name, str) for name in names):
        raise ValueError("production_scope_invalid")
    if len(names) != len(set(names)):
        raise ValueError("production_scope_invalid")
    pins = production_ownership.validate_pins(gate_registration, specs)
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
        plan = production_ownership.navigation_plan(gate_registration, spec, pins.get(name))
        if plan is None and gate_registration.sampling_navigation:
            raise ValueError("province_navigation_plan_required:" + province.id)
        if name in pins and not (plan and plan.get("query_hook") is True and production_ownership.is_digest(plan.get("menu_sha256"))):
            raise ValueError("production_directory_response_pinned_navigation_invalid:" + name)
        if name in gate_registration.production_directory_files and spec.directory_file is not None:
            from . import directory_file, platform
            from .browser.sampling import SampleGate
            from .recon import _background_paths, _telemetry_paths

            directory_file.check(spec)
            data_paths = {item.request.get("path") for item in specs.values()}
            auxiliary_paths = (platform.NATIVE_BACKGROUND_PATHS | platform.GATE_AUTH_PATHS | SampleGate.TELEMETRY_PATHS
                               | set(_background_paths(province)) | set(_telemetry_paths(province)))
            if not gate_registration.directory_file or spec.directory_file["route"]["path"] in data_paths | auxiliary_paths:
                raise ValueError("directory_file_route_outside_scope")
    return specs


@contextmanager
def stopped_sampling(instance, *, allow_observation_only=False):
    with ExitStack() as stack:
        for path in (instance / "observation.lock", instance / "state" / ".worker.lock"):
            try:
                flags = os.O_RDONLY | os.O_NOFOLLOW
                if (allow_observation_only and path.name == ".worker.lock"
                        and not os.path.lexists(instance / "ledger.sqlite3")
                        and (instance / "evidence" / "observe.jsonl").is_file()):
                    ensure_unblocked(instance)
                    path.parent.mkdir(mode=0o700, exist_ok=True)
                    if path.parent.resolve() != path.parent:
                        raise ValueError("sampling_owner_stop_evidence_missing")
                    # Reconnaissance does not create the worker lock. Establish
                    # it while holding the observation lock and keep its inode.
                    flags |= os.O_CREAT
                descriptor = os.open(path, flags, 0o600)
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


def _observation_journal(instance, province):
    evidence = instance / "evidence"
    tree, journal = evidence / "menu_tree.json", evidence / "observe.jsonl"
    if tree.resolve() != tree or journal.resolve() != journal or not tree.is_file() or not journal.is_file():
        raise ValueError("observation_handoff_evidence_missing")
    meta = json.loads(tree.read_bytes())
    if not isinstance(meta, dict) or (meta.get("schema"), meta.get("province")) != ("pmos-menu-tree/1", province):
        raise ValueError("observation_handoff_province_mismatch")
    digest, pending, settled, unknown = hashlib.sha256(), set(), 0, 0
    with journal.open("rb") as stream:
        for line in stream:
            digest.update(line)
            event = json.loads(line)
            if not isinstance(event, dict):
                raise ValueError("observation_handoff_evidence_invalid")
            kind, seq = event.get("event"), event.get("sequence")
            if kind == "business_request":
                if type(seq) is not int or seq < 1 or seq in pending:
                    raise ValueError("observation_handoff_evidence_invalid")
                pending.add(seq)
            elif kind == "business_response":
                outcome = event.get("outcome")
                if type(seq) is not int or seq not in pending or outcome not in ("finished", "stopped", "unavailable", "unknown"):
                    raise ValueError("observation_handoff_evidence_invalid")
                pending.remove(seq)
                if outcome == "unknown":
                    unknown += 1
                else:
                    settled += 1
            elif kind == "untracked_business_response":
                unknown += 1
            elif kind == "business_aborted" and type(seq) is int:
                pending.discard(seq)
    if pending:
        raise ValueError("sampling_handoff_unsettled")
    return digest.hexdigest(), settled, unknown


def _observation_snapshot(instance, province, account_alias, backup):
    if any(os.path.lexists(instance / name) for name in ("ledger.sqlite3-wal", "ledger.sqlite3-shm",
                                                         "evidence/sample_requests.jsonl", "samples")):
        raise ValueError("observation_handoff_evidence_missing")
    digest, settled, unknown = _observation_journal(instance, province)
    # Preserve the journal hash and terminal outcomes without inventing task
    # identities. Any current observation block was checked under both locks.
    with closing(sqlite3.connect(backup)) as db, db:
        db.execute("CREATE TABLE observation_source(province TEXT, account_alias TEXT, journal_sha256 TEXT, "
                   "settled_business_requests INTEGER, unknown_business_outcomes INTEGER, sampling_sessions INTEGER)")
        db.execute("INSERT INTO observation_source VALUES (?,?,?,?,?,0)", (province, account_alias, digest, settled, unknown))


@dataclass(frozen=True)
class FrozenSource:
    rows: list[queue_compat.LegacyTask]
    digest: str
    path: Path
    source_id: str
    sessions: int

    @property
    def sha_key(self):
        return "sampling_ledger_sha256" if self.source_id == SOURCE else "observation_ledger_sha256"


def frozen_sampling(source_instance, province, account_alias, directory):
    """Freeze the SQLite ledger (including WAL), or document an observation-only source."""
    source_path = source_instance / "ledger.sqlite3"
    if os.path.lexists(source_path):
        source_id = SOURCE
        backup = directory / "sampling-ledger.sqlite3"
        with closing(_read_only(source_path)) as source, closing(sqlite3.connect(backup)) as target:
            source.backup(target)
            rows = _sampling_rows(target, province, account_alias)
            sessions = target.execute("SELECT COUNT(*) FROM sampling_sessions").fetchone()[0]
        if not sessions and not rows and os.path.lexists(source_instance / "evidence/observe.jsonl"):
            _observation_journal(source_instance, province)
    else:
        source_id = OBSERVATION_SOURCE
        backup = directory / "observation-ledger.sqlite3"
        _observation_snapshot(source_instance, province, account_alias, backup)
        rows, sessions = [], 0
    with backup.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    return FrozenSource(rows, digest, backup, source_id, sessions)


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


def sampling_period_proved(db, attempt, identity_key, sha256):
    """An older ledger or an archived original alone cannot prove a matched send."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='sampling_events'").fetchone():
        return False
    proof = db.execute("SELECT event_json FROM sampling_events WHERE official_attempt_id=? "
                       "AND json_extract(event_json,'$.event')='component_period_matched'", (attempt,)).fetchall()
    if len(proof) != 1:
        return False
    row = json.loads(proof[0][0])
    return (row.get("source_sha256") == sha256 and row.get("menu_id") == identity_key
            and db.execute("SELECT 1 FROM sampling_requests WHERE official_attempt_id=? AND session_id=? "
                           "AND sequence=? AND charged=1 AND outcome='finished' AND http_status=200",
                           (attempt, row.get("session_id"), row.get("sequence"))).fetchone() is not None)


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
            entry["source_id"] in (SOURCE, OBSERVATION_SOURCE) for entry in receipt["snapshots"]):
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
    with (stopped_sampling(source, allow_observation_only=True),
          tempfile.TemporaryDirectory(prefix="pmos-sampling-ledger-") as directory):
        snapshot = frozen_sampling(source, province.id, args.account_alias, Path(directory))
        rows = snapshot.rows
        originals = verified_manifest(source, rows, specs)
        proofs = set()
        if registration(province.id).bind_empty_period and rows:
            with closing(_read_only(snapshot.path)) as db:
                for row in rows:
                    attempt = int(row.legacy_key.split(":")[1])
                    if (row.state == "empty" and row.identity.page is not None and attempt in originals
                            and sampling_period_proved(db, attempt, row.identity.key, originals[attempt][0]["sha256"])):
                        proofs.add(attempt)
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
            record(instance=staged)
            receipt = _stage_handoff(staged, province, args, names, specs, planned, session,
                                     snapshot, originals, code_sha, proofs)
            os.rename(staged, target)
    return {"province": province.id, "receipt_sha256": receipt["receipt_sha256"],
            "source_id": snapshot.source_id, "sampling_sessions": snapshot.sessions, snapshot.sha_key: snapshot.digest,
            "tombstones": len(rows), "trial_periods": planned, "budget": args.budget}


def _stage_handoff(target, province, args, names, specs, planned, session, snapshot, originals, code_sha, proofs):
    from .browser.observation import save_bytes
    from .production_recheck import PERIOD_PROOFS

    with closing(Ledger(target / "ledger.sqlite3")) as ledger:
        initialize_accounting(ledger)
        if proofs:
            ledger.db.executescript(PERIOD_PROOFS)
        queue_compat.import_sampling_shadow(ledger, snapshot.rows, province.id, args.account_alias,
                                           snapshot_sha256=snapshot.digest, source_id=snapshot.source_id)
        archive = Archive(target / "samples", province.id)
        for row in snapshot.rows:
            attempt = int(row.legacy_key.split(":")[1])
            if row.identity.page is None or attempt not in originals:
                continue
            sample, path = originals[attempt]
            raw = path.read_bytes()
            if hashlib.sha256(raw).hexdigest() != sample["sha256"]:
                raise ValueError("sampling_handoff_archive_mismatch")
            copied = archive.store(row.dataset, sample["period"], raw, path.suffix, scope=sample["scope"],
                                   acquisition="sampling_handoff", identity_key=row.identity.key, source_attempt_id=attempt)
            ledger._write("INSERT OR REPLACE INTO production_sample_pages VALUES(?,?,?,?)",
                          (row.identity.key, copied["path"], copied["sha256"], row.state))
            if attempt in proofs:
                ledger._write("INSERT INTO production_sample_period_proofs VALUES(?,?,?)",
                              (row.identity.key, attempt, copied["sha256"]))
        save_bytes(target / "evidence" / snapshot.path.name, snapshot.path.read_bytes())
        receipt = ledger.grant_handoff({
            "version": 1, "province": province.id, "account_alias": args.account_alias,
            "legacy_owner": {"stopped_evidence": {
                "source": snapshot.source_id, "observation_and_worker_locks_held": True, "unfinished_requests": 0,
                snapshot.sha_key: snapshot.digest, **({"sampling_sessions": 0} if not snapshot.sessions else {})}},
            "snapshots": [{"source_id": snapshot.source_id, "snapshot_sha256": snapshot.digest}],
            "scope": names, "request_budget": args.budget, "code_sha": code_sha,
            "approval": args.approval, "session": session, "seeding": "legacy_pending_only",
        })
        for name, period in planned.items():
            for scope, _ in specs[name].scope_items():
                ledger.seed(name, [period], scope)
        StateStore(target / "state").set_control(collect=True, stop_all=False)
    return receipt
