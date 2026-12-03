"""Command line: ``python -m pmos <province> <command>`` (see README.md)."""
from __future__ import annotations

import argparse
import asyncio
import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

from . import adapt
from .engine import Engine, enqueue
from .faults import Fault
from .ledger import Ledger
from .province import Province, province_ids
from .province import PROVINCES, REPO
from .province_registry import PRODUCTION_PROVINCES, SAMPLING_PROVINCES, registration
from .spec import SpecError
from .state import StateStore, code as state_code, now_iso


ADAPTING_PROVINCES = frozenset({"heilongjiang", "tianjin"})
_ADAPTING_READ_ONLY = frozenset({"check", "datasets", "status", "health"})
_ADAPTING_ARGUMENTS = {
    "capture": ("minutes",),
    "candidate": ("index", "id", "name", "period", "start", "date_field", "transport", "file"),
    "menu-tree": (),
    "menu-observe": ("menus", "max_business_requests"),
    "sample-session": ("tasks_sha256", "account_alias", "max_business_requests"),
}
_PRODUCTION_ARGUMENTS = {
    "first-handoff": ("account_alias", "datasets", "budget", "trial_date", "keepalive_dataset", "keepalive_period"),
    "accept": ("preserve_existing_page",),
    "candidate-run": ("datasets", "max_requests"),
    "pause": (), "resume": (), "stop-all": (),
    "extend-budget": ("add",), "unlimit-budget": ("phase",),
    "backfill": ("datasets", "dry_run"), "extend-scope": (),
    "ack": ("reason",), "release-hold": ("dataset", "all", "reason"),
    "hold-dataset": ("datasets", "reason"),
    "settle-unknown": ("attempt",),
    "accept-quarantined": ("attempt",),
    "review-directory-ownership": ("attempt", "decision", "source_sha256"),
    "recollect-directory-page": ("attempt", "source_sha256"),
    "recover-directory-snapshot": ("attempt", "date", "source_sha256", "evidence_run", "result_sha256"),
    "reopen-settled": ("dataset", "periods", "scope", "reason"),
    "review-attempt": ("attempt", "decision"),
    "review-unsent-attempt": ("attempt",),
}
_PRODUCTION_EXTRA_COMMANDS = frozenset({"retire-scope", "backfill-scopes", "backfill-early-rechecks", "observe-menus"})


def _adapting_code_revision() -> tuple[str, str]:
    """Prefer the checkout's HEAD; archived deployments carry RELEASE.json instead."""
    try:
        result = subprocess.run(["git", "-C", str(REPO), "rev-parse", "--is-inside-work-tree"],
                                check=True, capture_output=True, text=True, timeout=5)
        if result.stdout.strip() not in ("true", "false"):
            raise ValueError("git_repository_status_invalid")
        in_repository = result.stdout.strip() == "true"
    except (FileNotFoundError, subprocess.CalledProcessError):
        in_repository = False
    if in_repository:
        result = subprocess.run(["git", "-C", str(REPO), "rev-parse", "HEAD"],
                                check=True, capture_output=True, text=True, timeout=5)
        code_sha, source = result.stdout.strip(), "git"
    else:
        metadata = json.loads((REPO / "RELEASE.json").read_text(encoding="utf-8"))
        if not isinstance(metadata, dict):
            raise ValueError("release_metadata_invalid")
        code_sha, source = metadata.get("commit"), "release"
    # Keep the exact commit spelling accepted by fleet.release_package.
    if not isinstance(code_sha, str) or re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", code_sha) is None:
        raise ValueError("code_sha_invalid")
    return code_sha, source


def _record_adapting_operation(province: Province, args, *, arguments=None, instance=None) -> dict:
    """Durably record intent before dispatch; project only non-credential CLI fields."""
    try:
        code_sha, source = _adapting_code_revision()
        record = {
            "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "province": province.id,
            "command": args.command,
            "arguments": arguments if arguments is not None else {
                key: getattr(args, key) for key in _ADAPTING_ARGUMENTS[args.command]},
            "approval": getattr(args, "approval", None),
            "code_sha": code_sha,
            "code_sha_source": source,
        }
        instance = province.instance() if instance is None else instance
        instance.mkdir(parents=True, exist_ok=True)
        with (instance / "operations.jsonl").open("a", encoding="utf-8") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            stream.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        return record
    except (OSError, ValueError, subprocess.SubprocessError):
        raise ValueError("adapting_operation_log_failed") from None


def _adapting_province(args) -> Province | None:
    """Two independent locks; old profiles keep the original dispatch path."""
    if getattr(args, "command", None) is None:
        return None
    try:
        profile = json.loads((PROVINCES / args.target / "province.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        # Preserve the old release's error/validation order for non-adapting profiles.
        profile = {}
    release = profile.get("release") if isinstance(profile, dict) else None
    mode = release.get("mode") if isinstance(release, dict) else None
    if not isinstance(mode, str):
        mode = None
    sampling = args.target in SAMPLING_PROVINCES
    production = args.target in PRODUCTION_PROVINCES
    listed = args.target in ADAPTING_PROVINCES or sampling or production
    stages = {"adapting": args.target in ADAPTING_PROVINCES, "sampling": sampling, "production": production}
    if not listed or stages.get(mode) is True:
        stage = mode
    else:
        stage = next(name for name, allowed in stages.items() if allowed)
    if not listed and mode not in ("adapting", "sampling", "production"):
        return None
    if not listed:
        raise ValueError(stage + "_province_not_allowed")
    if mode != stage:
        raise ValueError(stage + "_release_mode_required")
    if stage == "production":
        if (args.command not in _ADAPTING_READ_ONLY and args.command not in _PRODUCTION_ARGUMENTS
                and args.command not in _PRODUCTION_EXTRA_COMMANDS):
            raise ValueError("production_command_disabled:" + args.command)
        if args.command == "accept" and args.preserve_existing_page:
            raise ValueError("production_accept_preserve_flag_unsupported")
        if ((args.command in _PRODUCTION_ARGUMENTS or args.command in _PRODUCTION_EXTRA_COMMANDS)
                and not _production_dry_run(args)
                and not (getattr(args, "approval", None) or "").strip()):
            raise ValueError("approval_required")
        province = Province.load(args.target)
        province.production_release = True
        return province
    allowed = ({"capture", "menu-tree", "menu-observe", "sample-session"} if stage == "sampling" else
               {"capture", "menu-tree", "menu-observe", "candidate"})
    if args.command not in _ADAPTING_READ_ONLY and args.command not in allowed:
        raise ValueError(stage + "_command_disabled:" + args.command)
    if args.command in ("capture", "menu-tree", "menu-observe", "sample-session") and not args.approval.strip():
        raise ValueError("approval_required")
    province = Province.load(args.target)
    province.sampling_release = stage == "sampling"
    if args.command in _ADAPTING_ARGUMENTS and args.command != "sample-session":
        _record_adapting_operation(province, args)
    return province


def _production_dry_run(args):
    return args.command in ("backfill", "backfill-scopes", "backfill-early-rechecks") and args.dry_run


def _record_production_operation(province, args, *, instance=None):
    keys = _PRODUCTION_ARGUMENTS.get(args.command, ("plan",))
    if args.command == "candidate-run" and args.inspect_navigation:
        keys = (*keys, "inspect_navigation")
        if args.require_ready_portal:
            keys = (*keys, "require_ready_portal")
        if args.inspect_attachment_controls is not None:
            keys = (*keys, "inspect_attachment_controls")
        if args.inspect_attachment_click is not None:
            keys = (*keys, "inspect_attachment_click")
    if args.command == "observe-menus":
        keys = ("menus", "date", "sentinels", "max_menu_business", "max_entry_business",
                "max_business_requests", "max_requests", "menu_tree")
        if args.default_conditions:
            keys = (*keys, "default_conditions")
    if args.command == "recollect-directory-page":
        keys = (*keys, *(key for key in ("after_unsent", "after_rejected", "rejected_sha256")
                         if getattr(args, key) is not None))
    return _record_adapting_operation(province, args, arguments={
        key: getattr(args, key) for key in keys}, instance=instance)


def _production_command(province, args):
    from contextlib import closing
    from functools import partial
    from . import production
    from .browser.observation import province_owner
    from .production_accounting import AUTH_RECOLLECT_CATEGORIES, NAVIGATION_AUTH_RECOLLECT_REASON, reset_exhausted_retry
    from .production_handoff import first_handoff
    from .province_registry import registration

    registration(province.id)

    command = args.command
    record = partial(_record_production_operation, province, args)
    if command == "observe-menus":
        from .production_menu_observation import Limits, run_menu_observation

        async def observe():
            return await run_menu_observation(
                province, args.menus, args.date, args.sentinels,
                Limits(args.max_menu_business, args.max_entry_business, args.max_business_requests, args.max_requests),
                args.approval, menu_tree=args.menu_tree, attach=_production_page, stopped=_stop_event(), record=record)

        result = asyncio.run(observe())
        _print(result)
        if not result["ok"]:
            raise ValueError("native_menu_batch_stopped:" + result["reason"])
        return
    if command == "candidate-run":
        from .production_candidates import run_candidates

        async def run():
            return await run_candidates(province, args.datasets.split(","), args.max_requests, args.approval,
                                        attach=_production_page, stopped=_stop_event(), record=record,
                                        inspect_navigation=args.inspect_navigation,
                                        require_ready_portal=args.require_ready_portal,
                                        attachment_rows=args.inspect_attachment_controls,
                                        attachment_click=args.inspect_attachment_click,
                                        **({"directory_evidence": True} if getattr(args, "directory_evidence", False) else {}))

        _print(asyncio.run(run()))
        return
    if command in ("first-handoff", "accept"):
        with province_owner(province.id):
            if command == "first-handoff":
                _print(first_handoff(province, args, code_revision=_adapting_code_revision, record=record))
            else:
                handoff = acceptance_gate(province)
                if StateStore(province.instance() / "state").control().get("stop_all"):
                    raise ValueError("stop_all_requested")
                record()

                async def run_accept():
                    return await production.accept(province, handoff, attach=_production_page, stopped=_stop_event())

                _print(asyncio.run(run_accept()))
        return
    if command == "settle-unknown":
        with province_owner(province.id):
            _print(production.settle_unknown(province, args.attempt, record=record))
        return
    if command == "accept-quarantined":
        from .production_quarantine import accept_quarantined
        _print(accept_quarantined(province, args.attempt, approval=args.approval))
        return
    if command == "review-directory-ownership":
        from .production_quarantine import review_directory_ownership
        _print(review_directory_ownership(province, args.attempt, decision=args.decision, source_sha256=args.source_sha256,
                                          approval=args.approval, record=record))
        return
    if command == "recollect-directory-page":
        from .production_directory_recollect import recollect_directory_page
        _print(recollect_directory_page(province, args.attempt, source_sha256=args.source_sha256,
                                        approval=args.approval, record=record, after_unsent=args.after_unsent,
                                        after_rejected=args.after_rejected, rejected_sha256=args.rejected_sha256))
        return
    if command == "recover-directory-snapshot":
        from .production_directory_snapshot import authorize
        _print(authorize(province, args.attempt, day=args.date, source_sha256=args.source_sha256,
                         run=args.evidence_run, result_sha256=args.result_sha256, approval=args.approval, record=record))
        return
    if command == "reopen-settled":
        from .production_reopen import reopen_settled
        _print(reopen_settled(province, args.dataset, args.periods, scope=args.scope, reason=args.reason,
                              approval=args.approval))
        return
    if command == "review-attempt":
        from .production_review import review_attempt
        _print(review_attempt(province, args.attempt, decision=args.decision, approval=args.approval))
        return
    if command == "review-unsent-attempt":
        from .production_review import review_unsent_attempt
        _print(review_unsent_attempt(province, args.attempt, approval=args.approval))
        return
    if command == "backfill-scopes":
        from .production_scopes import backfill_scopes
        _print(backfill_scopes(province, args.datasets.split(","), approval=args.approval, dry_run=args.dry_run))
        return
    if command == "backfill-early-rechecks":
        from .production_early_recheck import backfill
        _print(backfill(province, approval=args.approval, dry_run=args.dry_run))
        return
    if command == "ack" and (args.reason in AUTH_RECOLLECT_CATEGORIES
                              or province.id == "heilongjiang" and args.reason == NAVIGATION_AUTH_RECOLLECT_REASON):
        from .production_review import acknowledge_auth_block
        _print(acknowledge_auth_block(province, args.reason, approval=args.approval, record=record))
        return
    if command == "retire-scope":
        with province_owner(province.id):
            cmd_retire_scope(province, args)
        return
    if not (province.instance() / "ledger.sqlite3").is_file():
        raise ValueError("production_handoff_required")
    if command == "hold-dataset":
        with closing(Ledger(province.instance() / "ledger.sqlite3", read_only=True)) as ledger:
            handoff = production.ensure_receipt(ledger, province)
        _print(_hold_datasets(province, args, handoff["scope"], record))
        return
    with closing(Ledger(province.instance() / "ledger.sqlite3", read_only=_production_dry_run(args))) as ledger:
        production.ensure_receipt(ledger, province)
        if not _production_dry_run(args):
            record()
        if command in ("extend-budget", "unlimit-budget"):
            result = (ledger.extend_handoff(args.add, args.approval) if command == "extend-budget"
                      else ledger.unlimit_handoff(args.phase, args.approval))
            _print(result)
            return
        if command == "resume":
            reset_exhausted_retry(ledger)
    if command == "stop-all":
        _print(StateStore(province.instance() / "state").set_control(stop_all=True))
    elif command == "resume":
        _print(StateStore(province.instance() / "state").set_control(collect=True, paused=False, stop_all=False))
    elif command == "extend-scope":
        production.validate_scope(province, json.loads(args.plan.read_text(encoding="utf-8"))["order"])
        cmd_extend_scope(province, args)
    else:
        {"pause": cmd_control, "backfill": cmd_backfill, "ack": cmd_ack,
         "release-hold": cmd_release_hold}[command](province, args)


def _print(value) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2, default=str))


def _budget_arg(value: str) -> int | None:
    """Parse the explicit handoff budget mode used by offline cutover plans.

    The accepted non-numeric spellings all explicitly say unlimited. Omitting
    the option still fails argparse's required check, and zero/negative
    numbers are rejected by ``Ledger.grant_handoff``.
    """
    if value.strip().lower() in {"unlimited", "none", "无限"}:
        return None
    try:
        return int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("budget must be a positive integer or 'unlimited'") from None



def cmd_provinces(_args) -> None:
    rows = []
    for pid in province_ids():
        province = Province.load(pid)
        statuses: dict[str, int] = {}
        for spec in province.datasets().values():
            statuses[spec.status] = statuses.get(spec.status, 0) + 1
        rows.append({"id": pid, "name": province.name, "origin": province.origin, "datasets": statuses})
    _print(rows)


def cmd_check(province: Province, _args) -> None:
    specs = province.datasets()
    keepalive = province.keepalive_spec()
    _print({"province": province.id, "datasets": len(specs), "enabled": len(province.enabled()),
            "keepalive_dataset": keepalive.id if keepalive else None, "ok": True})


def cmd_datasets(province: Province, args) -> None:
    rows = []
    for s in province.datasets().values():
        if args.status not in (None, s.status):
            continue
        row = {"id": s.id, "name": s.name, "status": s.status, "period": s.period["kind"],
               "transport": s.request["transport"], "path": s.request.get("path"), "scopes": len(s.scopes)}
        if args.scopes:
            row["scope_keys"] = {key: values for key, values in s.scope_items() if key}
        rows.append(row)
    _print(rows)


def cmd_status(province: Province, args) -> None:
    from .reporting import ledger_snapshot, status_metrics
    production_release = getattr(province, "production_release", False)
    if getattr(args, "mail", False):
        # For a status mail bridge: counts and timestamps only, read-only.
        status = {"province": province.id, **status_metrics(province.instance())}
        if production_release:
            from .production import production_status
            status.update(production_status(province.instance(), province.datasets()))
            if requests := status.get("business_requests"):
                status["requests_last_hour"] = requests["charged_last_hour"]
            if (retry := status.get("site_retry")) and not status["blocked"]:
                status["headline"] = "站点不可达，退避次数已达上限" if retry["exhausted"] else "站点不可达，等待自动重试"
        _print(status)
        return
    release = "sampling" if getattr(province, "sampling_release", False) else "offline_only"
    status = {"province": province.id, "release": release, **ledger_snapshot(province.instance() / "ledger.sqlite3")}
    if production_release:
        from .production import production_status
        status.update(release="production", **production_status(
            province.instance(), province.datasets(), recheck_items=getattr(args, "sampling_empty_rechecks", False)))
    _print(status)


def cmd_health(province: Province, args) -> None:
    from .health import health
    if getattr(province, "production_release", False):
        _print(health(province.instance(), province.id, args.unit_state, production=True))
    else:
        _print(health(province.instance(), province.id, args.unit_state))


def cmd_control(province: Province, args) -> None:
    state = StateStore(province.instance() / "state")
    changes = {"start": {"collect": True, "paused": False}, "stop": {"collect": False},
               "pause": {"paused": True}, "resume": {"paused": False}}[args.command]
    _print(state.set_control(**changes))


def cmd_ack(province: Province, args) -> None:
    """After a human re-login / review: clear exactly the named block."""
    if not args.approval.strip():
        raise ValueError("approval_required")
    state = StateStore(province.instance() / "state")
    cleared = state.clear_block(args.reason)
    if args.reason == "page_operations_failing":
        # Its failures were acted on by this block; left in state they join the next single failure into
        # three at once (Anhui r24 2026-11-01 23:16: one failure blocked the province again).
        state.write("page_operation_failures", [])
    state.event("block_acknowledged", reason=args.reason, approval=args.approval)
    _print({"cleared": cleared})


def cmd_release_hold(province: Province, args) -> None:
    """After review: let one held dataset continue, or with --all every dataset held for exactly that reason."""
    if not args.approval.strip():
        raise ValueError("approval_required")
    state = StateStore(province.instance() / "state")
    cleared_streaks = {}
    with state.edit_dataset_holds() as holds:
        if getattr(args, "all", False):
            if args.dataset:
                raise ValueError("dataset_or_all")
            names = [name for name, hold in holds.items() if hold["reason"] == args.reason]
            if not names:
                raise ValueError("no_dataset_hold")
        else:
            current = holds.get(args.dataset)
            if current is None:
                raise ValueError("no_dataset_hold")
            if current["reason"] != args.reason:
                raise ValueError("hold_reason_mismatch")
            names = [args.dataset]
        if (args.reason.startswith("unsent:") and province.id in PRODUCTION_PROVINCES
                and registration(province.id).release_hold_resets_unsent_streak):
            # Persist the reset before the worker can see the dataset as released.
            streaks = state.read("unsent_streaks", {}) or {}
            cleared_streaks = {name: streaks.get(name, 0) for name in names}
            if any(name in streaks for name in names):
                state.write("unsent_streaks", {name: streak for name, streak in streaks.items()
                                              if name not in cleared_streaks})
        for name in names:
            del holds[name]
    for name in names:
        details = {"unsent_streak_cleared": cleared_streaks[name]} if name in cleared_streaks else {}
        state.event("dataset_released", dataset=name, reason=args.reason, approval=args.approval, **details)
    _print({"released": names, "reason": args.reason})


def _hold_datasets(province, args, scope, record):
    reason = state_code(args.reason)
    names = [name.strip() for name in args.datasets.split(",")]
    if len(names) != len(set(names)) or not set(names) <= set(scope):
        raise ValueError("hold_datasets_must_be_distinct_and_in_handoff_scope")
    state = StateStore(province.instance() / "state")
    with state.edit_dataset_holds() as holds:
        existing = {name: holds[name]["reason"] for name in names if name in holds}
        added = [name for name in names if name not in holds]
        record()
        for name in added:
            holds[name] = {"reason": reason, "status": "paused", "source": "operator", "at": now_iso()}
    for name in added:
        state.event("dataset_held", dataset=name, reason=reason, status="paused", approval=args.approval)
    return {"held": added, "already_held": existing, "reason": reason}


def cmd_skip_lapse(province: Province, args) -> None:
    """A person's decision: the suspected query lapse is a real denial (e.g. no data by hand either)."""
    from .engine import settle_query_lapse
    if not args.approval.strip():
        raise ValueError("approval_required")
    state = StateStore(province.instance() / "state")
    if state.read("query_lapse") is None:
        raise ValueError("no_query_lapse")
    held = settle_query_lapse(state, "query_lapse_skipped", approval=args.approval)
    _print({"province": province.id, "held": held})


def cmd_settle(province: Province, args) -> None:
    ledger = Ledger(province.instance() / "ledger.sqlite3")
    try:
        ledger.settle_unknown(args.attempt)
        _print({"attempt": args.attempt, "outcome": "unknown"})
    finally:
        ledger.close()


# Errors the PMOS page scripts throw before they call any page function (see
# _NATIVE_JS / _COMPONENT_JS): such an attempt cannot have sent anything.
PRE_CALL_CODES = frozenset({
    "webpack_runtime_missing", "webpack_require_unavailable", "native_module_missing", "native_export_missing",
    "component_missing", "component_ambiguous", "component_param_missing", "component_method_missing"})


def cmd_review_attempt(province: Province, args) -> None:
    """After review: settle the local page failure that blocked the province, then clear the block.

    Only the latest attempt, failed locally with no HTTP status, and only while
    it is the reviewed block. ``not_sent`` (only for an error raised before the
    page call): the attempt consumes nothing and the item stays pending.
    ``isolated``: the task settles ``failed``, never retried, identity and file
    stay consumed. Nothing is sent either way.
    """
    if not args.approval.strip():
        raise ValueError("approval_required")
    state = StateStore(province.instance() / "state")
    ledger = Ledger(province.instance() / "ledger.sqlite3")
    try:
        block = state.blocked()
        attempt = ledger.db.execute("SELECT * FROM attempts WHERE id=?", (args.attempt,)).fetchone()
        latest = ledger.db.execute("SELECT MAX(id) FROM attempts").fetchone()[0]
        if attempt is None or attempt["id"] != latest or ledger.unsettled():
            raise ValueError("latest_settled_attempt_required")
        if (attempt["outcome"], attempt["http_status"], attempt["business_status"]) != ("failed", None, None):
            raise ValueError("unsent_local_failure_required")
        if (block is None or block.get("category") != "local" or block.get("reason") != attempt["reason"]
                or block.get("dataset") != attempt["dataset"] or block.get("http_status") is not None):
            raise ValueError("matching_local_block_required")
        task = ledger.task(attempt["dataset"], attempt["period"], attempt["scope"])
        if task is None or task["status"] != "pending":
            raise ValueError("pending_task_required")
        entry = {"dataset": attempt["dataset"], "period": attempt["period"], "scope": attempt["scope"],
                 "attempt": attempt["id"], "decision": args.decision, "at": time.strftime("%Y-%m-%dT%H:%M:%S")}
        if args.decision == "not_sent":
            if attempt["reason"] not in PRE_CALL_CODES:
                raise ValueError("not_a_pre_call_failure")
            ledger.not_sent(attempt["id"], attempt["reason"], reviewed=True)
        else:
            reason = "isolated:" + attempt["reason"]
            ledger.settle_task(attempt["dataset"], attempt["period"], "failed", scope=attempt["scope"], reason=reason)
            entry.update(reason=reason, category="local")
            state.write("isolated_items", (state.read("isolated_items", []) or [])[-999:] + [entry])
        state.event("attempt_reviewed", approval=args.approval, **entry)
        state.clear_block(attempt["reason"])
        _print({"reviewed": entry, "block_cleared": attempt["reason"]})
    finally:
        ledger.close()


async def _browser(province: Province, *, record: bool = False, preserve_existing_page: bool = False):
    from playwright.async_api import async_playwright
    from .browser.attach import attach
    from .browser.session import Recorder, visible_logout
    from .browser.transport import PageTransport, Templates
    from . import memory
    # Before the driver starts (NODE_OPTIONS) and before any CDP connection.
    memory.prepare_driver(province, province.instance() / "state")
    memory.install_asyncio_wait_fix()
    playwright = await async_playwright().start()
    config = province.browser_config()
    if preserve_existing_page:
        if province.id != "liaoning" or not config.get("work_page", {}).get("name"):
            raise ValueError("preserving_handoff_requires_liaoning_named_page")
        config = {**config, "work_page": {**config["work_page"], "existing_only": True}}
    browser, page = await attach(playwright, province.origin, config)
    tasks: set = set()

    def spawn(coroutine):
        task = asyncio.ensure_future(coroutine)
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    templates = Templates(province.origin, ttl=float(province.browser_config().get("template_ttl_seconds", 900)))
    # Listen to page requests only during PMOS's own operations unless the
    # province asks otherwise (driver memory: see Templates).
    templates.observe(page.context, spawn, always=province.browser_config().get("observe_templates") == "always")
    transport = PageTransport(page, province.origin, templates, province.policy.request_timeout_seconds,
                              province.scripts(), gate=bool(province.browser_config().get("request_gate")),
                              main_frame_fallback=province.browser_config().get("template_frame_fallback") == "main_frame")
    # Frames a previous run opened may carry a session from before a re-login.
    if not preserve_existing_page:
        await transport.reset_frames()

    async def reopen(old):
        """A fresh page of the crashed one's role: the work page from the portal, else the same address."""
        from .browser.attach import work_page
        config = province.browser_config()
        if config.get("work_page"):
            return await work_page(browser, province.origin, config["work_page"], exclude=(old,))
        fresh = await old.context.new_page()
        await fresh.goto(old.url, wait_until="load", timeout=province.policy.request_timeout_seconds * 1000)
        return fresh
    transport.reopen = reopen
    recorder = None
    if record:
        recorder = Recorder(province.origin, province.instance() / "captures" / f"{time.strftime('%Y%m%d-%H%M%S')}.jsonl")
        recorder.attach(page.context, spawn)

    async def check_session():
        page = transport.page             # a crash recovery replaces it
        if not browser.is_connected() or page.is_closed():
            return Fault("browser_disconnected", "unknown")
        code = await visible_logout(page)
        return Fault(code, "auth") if code else None

    return playwright, transport, check_session, recorder


def _maintenance(engine: Engine, transport) -> list:
    """Memory upkeep between ticks, and (opt-in per province) the memory admission."""
    from .memory import Admission, BrowserReclaim, Maintenance, PageHeapRefresh
    page = getattr(transport, "page", None)
    upkeep = [Maintenance(engine.state, getattr(getattr(page, "context", None), "browser", None))]
    # Shanxi (merged from shanxi/pmos-live 693e3c9): an in-place reload of the site tab past a JS heap limit.
    refresh = engine.province.browser_config().get("page_heap_refresh_mib")
    if page is not None and refresh:
        upkeep.append(PageHeapRefresh(engine.state, page, transport, limit_mib=float(refresh)))
    alert = engine.province.browser_config().get("renderer_alert")
    profile = engine.province.browser_config().get("profile_dir")
    if alert and profile:
        from .memory import RendererWatch
        upkeep.append(RendererWatch(engine.state, str(Path(profile).expanduser()), alert))
    guard = engine.province.browser_config().get("memory_guard")
    if guard:
        engine.admission = Admission(engine.state, guard)
        if page is not None:
            upkeep.append(BrowserReclaim(engine.state, page, guard))
    return upkeep


def _stop_event() -> asyncio.Event:
    stopped = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signum, stopped.set)
    return stopped


async def _run(province: Province) -> None:
    playwright, transport, check_session, _ = await _browser(province)
    try:
        engine = Engine(province, transport, check_session)
        await engine.run(_stop_event(), between=_maintenance(engine, transport))
    finally:
        await playwright.stop()  # disconnect only; the browser keeps running


def acceptance_gate(province: Province) -> dict:
    """Acceptance runs need this instance's reviewed handoff; checked before any browser attach."""
    from .ledger import Ledger
    path = province.instance() / "ledger.sqlite3"
    if not path.is_file():
        raise ValueError("acceptance_requires_a_handoff_ledger; see docs/SHANXI_MIGRATION.md")
    ledger = Ledger(path)
    try:
        handoff = ledger.handoff()
        if handoff is None:
            raise ValueError("acceptance_requires_owner_handoff_receipt")
        if handoff["province"] != province.id:
            raise ValueError("acceptance_receipt_province_mismatch")
        blocker = ledger.dispatch_blocker()
        if blocker:
            raise ValueError(f"acceptance_not_dispatchable:{blocker}")
        if StateStore(province.instance() / "state").blocked():
            raise ValueError("acceptance_instance_blocked_review_first")
        return {**handoff, "used": ledger.attempts_since_handoff(), "request_budget": ledger.request_budget()}
    finally:
        ledger.close()


async def _accept(province: Province, handoff: dict, *, preserve_existing_page: bool = False) -> None:
    """Work the receipt's scope until its budget is used, anything blocks, or the scope is done."""
    print(json.dumps({"acceptance": province.id, "scope": len(handoff["scope"]), "budget": handoff["request_budget"],
                      "used": handoff["used"], "receipt_sha256": handoff["receipt_sha256"]}, ensure_ascii=False),
          file=sys.stderr)
    if preserve_existing_page and province.id != "liaoning":
        raise ValueError("preserving_handoff_liaoning_only")
    playwright, transport, check_session, _ = await _browser(province, preserve_existing_page=True) if preserve_existing_page else await _browser(province)
    try:
        engine = Engine(province, transport, check_session, account_alias=handoff["account_alias"])
        engine.state.set_control(collect=True, stop_all=False)

        def finished() -> bool:
            phase = (engine.state.read("status", {}) or {}).get("phase")
            return bool(engine.ledger.dispatch_blocker() or not _held(engine.state)
                        or engine.state.control().get("stop_all") or phase == "complete")
        await engine.run(_stop_event(), stop_when=finished,  # closes the engine's ledger
                         between=_maintenance(engine, transport))
        ledger = Ledger(province.instance() / "ledger.sqlite3")
        try:
            attempts = ledger.attempts_since_handoff()
        finally:
            ledger.close()
        _print({"acceptance_finished": province.id, "status": engine.state.read("status"),
                "block": engine.state.blocked(), "attempts": attempts})
    finally:
        await playwright.stop()  # disconnect only; the browser keeps running


def _held(state: StateStore) -> bool:
    """No block, or one the worker holds while renewing the login (it stays for review).

    Like Shanxi's session hold: only a block that forbids keepalive, or a
    renewal that failed during the hold, ends the process.
    """
    block = state.blocked()
    if block is None:
        return True
    hold = state.read("hold", {}) or {}
    renewal_stopped = hold.get("block_at") == block["at"] and hold.get("keepalive") is False
    return bool(block.get("keepalive_allowed")) and not renewal_stopped


def cmd_probe_blank(province: Province, args) -> None:
    """Queue one blank-option probe for the running worker (it keeps the single request sequence) and wait."""
    spec = province.datasets().get(args.dataset)
    if spec is None or not spec.scopes:
        raise ValueError("probe_needs_a_per_option_dataset")
    state = StateStore(province.instance() / "state")
    command_id = enqueue(state, {"action": "probe_blank", "dataset": args.dataset, "period": args.period,
                                 **({"timeout": args.timeout} if args.timeout else {}),
                                 **({"option": args.option} if args.option else {})})
    deadline = time.time() + args.wait
    while time.time() < deadline:
        result = state.read("command_results", {}).get(command_id)
        if result is not None:
            _print(result)
            return
        time.sleep(2)
    _print({"queued": command_id, "note": "the worker has not run it yet"})


def cmd_look(province: Province, args) -> None:
    """Queue probe-report / read-dictionary for the running worker and wait for what it found. No data request."""
    if args.dataset not in province.datasets():
        raise ValueError("unknown_dataset")
    command = {"action": args.command.replace("-", "_"), "dataset": args.dataset}
    if getattr(args, "period", None):
        command["period"] = args.period
    state = StateStore(province.instance() / "state")
    command_id = enqueue(state, command)
    deadline = time.time() + args.wait
    while time.time() < deadline:
        result = state.read("command_results", {}).get(command_id)
        if result is not None:
            _print(result)
            return
        time.sleep(2)
    _print({"queued": command_id, "note": "the worker has not run it yet"})


def cmd_try_report(province: Province, args) -> None:
    """One real request for a report on trial (a candidate in the handoff's scope), on the user's words; an answer makes it sampled."""
    if not args.approval.strip():
        raise ValueError("approval_required")
    spec = province.datasets().get(args.dataset)
    if spec is None:
        raise ValueError("unknown_dataset")
    if spec.status != "candidate":
        raise ValueError("not_a_candidate:" + spec.status)
    scope = None
    if getattr(args, "scope", None):
        from .spec import scope_key
        scope = scope_key(json.loads(args.scope))
        if scope not in spec.scope_index():
            raise ValueError("scope_not_of_this_report")
    ledger = Ledger(province.instance() / "ledger.sqlite3")
    try:
        handoff = ledger.handoff()
        asked = ledger.consumed(args.dataset, args.period, scope if scope is not None else spec.scope_items()[0][0])
    finally:
        ledger.close()
    if handoff is None or args.dataset not in handoff["scope"]:
        raise ValueError("not_in_the_handoff_scope")
    if asked:
        raise ValueError("already_asked_try_another_period")
    state = StateStore(province.instance() / "state")
    command_id = enqueue(state, {"action": "sample", "dataset": args.dataset, "period": args.period, "scope": scope})
    state.event("report_tried", dataset=args.dataset, period=args.period, approval=args.approval)
    deadline = time.time() + args.wait
    while time.time() < deadline:
        result = state.read("command_results", {}).get(command_id)
        if result is not None:
            _print(result)
            return
        time.sleep(2)
    _print({"queued": command_id, "note": "the worker has not run it yet"})


def cmd_queue_and_wait(province: Province, args) -> None:
    """Queue collect-one / probe-api-blank for the running worker (one request sequence) and wait for it."""
    spec = province.datasets().get(args.dataset)
    if spec is None or not spec.scopes:
        raise ValueError("needs_a_per_option_dataset")
    command = {"action": args.command.replace("-", "_"), "dataset": args.dataset}
    if getattr(args, "period", None):
        command["period"] = args.period
    if getattr(args, "option", None):
        command["option"] = args.option
    if getattr(args, "export_path", None):
        command.update(export_path=args.export_path, date_field=args.date_field)
    state = StateStore(province.instance() / "state")
    command_id = enqueue(state, command)
    deadline = time.time() + args.wait
    while time.time() < deadline:
        result = state.read("command_results", {}).get(command_id)
        if result is not None:
            _print(result)
            return
        time.sleep(2)
    _print({"queued": command_id, "note": "the worker has not run it yet"})


def cmd_release_denied(province: Province, args) -> None:
    ids = []
    for part in args.attempts.split(","):
        low, _, high = part.partition("-")
        ids += list(range(int(low), int(high or low) + 1))
    if not ids or len(ids) > 1000:
        raise ValueError("attempt_range_invalid")
    ledger = Ledger(province.instance() / "ledger.sqlite3")
    try:
        if ledger.unsettled():
            raise ValueError("unsettled_attempt")
        reopened = ledger.release_denied(ids, args.approval, defer=getattr(args, "defer", False))
    finally:
        ledger.close()
    StateStore(province.instance() / "state").event("denied_released", attempts=f"{ids[0]}-{ids[-1]}",
                                                    count=len(reopened), approval=args.approval)
    _print({"province": province.id, "released": len(reopened), "datasets": sorted({r[1] for r in reopened})})


def cmd_release_auth_expired(province: Province, args) -> None:
    """Offline, user-approved: attempts answered "login expired" (401) carried no data; their items are pending again."""
    ids = []
    for part in args.attempts.split(","):
        low, _, high = part.partition("-")
        ids += list(range(int(low), int(high or low) + 1))
    if not ids or len(ids) > 1000:
        raise ValueError("attempt_range_invalid")
    ledger = Ledger(province.instance() / "ledger.sqlite3")
    try:
        if ledger.unsettled():
            raise ValueError("unsettled_attempt")
        reopened = ledger.release_auth_expired(ids, args.approval)
    finally:
        ledger.close()
    StateStore(province.instance() / "state").event("auth_expired_released", attempts=f"{ids[0]}-{ids[-1]}",
                                                    count=len(reopened), approval=args.approval)
    _print({"province": province.id, "released": len(reopened), "datasets": sorted({r[1] for r in reopened})})


def cmd_release_early(province: Province, args) -> None:
    """Offline, user-approved: an answer saved before its day was published waits for its day again."""
    ledger = Ledger(province.instance() / "ledger.sqlite3")
    try:
        if ledger.unsettled():
            raise ValueError("unsettled_attempt")
        attempt, dataset, period, scope = ledger.release_early(args.attempt, args.approval)
    finally:
        ledger.close()
    StateStore(province.instance() / "state").event("early_answer_released", attempt=attempt, dataset=dataset,
                                                    period=period, approval=args.approval)
    _print({"province": province.id, "released": attempt, "dataset": dataset, "period": period, "scope": scope})


def cmd_release_interrupted(province: Province, args) -> None:
    """Offline, user-approved: an answer lost when the worker was stopped; its item may be asked once more."""
    ledger = Ledger(province.instance() / "ledger.sqlite3")
    try:
        if ledger.unsettled():
            raise ValueError("unsettled_attempt")
        attempt, dataset, period, scope = ledger.release_interrupted(args.attempt, args.approval)
    finally:
        ledger.close()
    StateStore(province.instance() / "state").event("interrupted_answer_released", attempt=attempt, dataset=dataset,
                                                    period=period, scope=scope, approval=args.approval)
    _print({"province": province.id, "released": attempt, "dataset": dataset, "period": period, "scope": scope})


def cmd_release_sample(province: Province, args) -> None:
    """User-approved: a sample refused for having more pages than PMOS could read then; its identity may be asked once more."""
    ledger = Ledger(province.instance() / "ledger.sqlite3")
    try:
        if ledger.unsettled():
            raise ValueError("unsettled_attempt")
        attempt, dataset, period, scope = ledger.release_sample(args.attempt, args.approval)
    finally:
        ledger.close()
    StateStore(province.instance() / "state").event("refused_sample_released", attempt=attempt, dataset=dataset,
                                                    period=period, scope=scope, approval=args.approval)
    _print({"province": province.id, "released": attempt, "dataset": dataset, "period": period, "scope": scope})


def cmd_reopen_task(province: Province, args) -> None:
    """User-approved: an item that failed for meeting a consumed identity, once that identity has been released."""
    ledger = Ledger(province.instance() / "ledger.sqlite3")
    try:
        if ledger.unsettled():
            raise ValueError("unsettled_attempt")
        ledger.reopen_refused(args.dataset, args.period, args.scope, args.approval)
    finally:
        ledger.close()
    StateStore(province.instance() / "state").event("refused_task_reopened", dataset=args.dataset, period=args.period,
                                                    scope=args.scope, approval=args.approval)
    _print({"province": province.id, "reopened": args.dataset, "period": args.period, "scope": args.scope})


def cmd_release_stage_failure(province: Province, args) -> None:
    """User-approved: one item of a report whose stage answered something else; it may be asked once more."""
    ledger = Ledger(province.instance() / "ledger.sqlite3")
    try:
        if ledger.unsettled():
            raise ValueError("unsettled_attempt")
        attempt, dataset, period, scope = ledger.release_stage_failure(args.attempt, args.approval)
    finally:
        ledger.close()
    StateStore(province.instance() / "state").event("stage_failure_released", attempt=attempt, dataset=dataset,
                                                    period=period, scope=scope, approval=args.approval)
    _print({"province": province.id, "released": attempt, "dataset": dataset, "period": period, "scope": scope})


def cmd_release_discovery(province: Province, args) -> None:
    """After review: a report whose dropdown discovery was held reads its options again (next day's roll-forward)."""
    if not args.approval.strip():
        raise ValueError("approval_required")
    state = StateStore(province.instance() / "state")
    holds = state.read("discovery_holds", {}) or {}
    names = sorted(holds) if getattr(args, "all", False) else [args.dataset]
    if (getattr(args, "all", False) and args.dataset) or not names or any(n not in holds for n in names):
        raise ValueError("no_discovery_hold")
    released = {name: holds.pop(name)["reason"] for name in names}
    state.write("discovery_holds", holds)
    for name, reason in released.items():
        state.event("options_discovery_released", dataset=name, reason=reason, approval=args.approval)
    _print({"province": province.id, "released": released})


def cmd_review_unsent(province: Province, args) -> None:
    """Offline, user-approved: reviewed page-menu failures (and one stopped mid-navigation) consume nothing."""
    ids = []
    for part in args.attempts.split(","):
        low, _, high = part.partition("-")
        ids += list(range(int(low), int(high or low) + 1))
    if not ids or len(ids) > 1000:
        raise ValueError("attempt_range_invalid")
    ledger = Ledger(province.instance() / "ledger.sqlite3")
    try:
        reopened = ledger.review_unsent(ids, args.approval)
    finally:
        ledger.close()
    StateStore(province.instance() / "state").event("navigation_reviewed_unsent", attempts=",".join(map(str, ids)),
                                                    count=len(reopened), approval=args.approval)
    _print({"province": province.id, "not_sent": [r[0] for r in reopened],
            "tasks": [{"dataset": r[1], "period": r[2], "scope": r[3]} for r in reopened]})


def cmd_reopen_refused_bootstrap(province: Province, args) -> None:
    """Offline, user-approved: an item isolated when the spacing refused its bootstrap; nothing was sent."""
    ledger = Ledger(province.instance() / "ledger.sqlite3")
    try:
        ledger.reopen_refused_bootstrap(args.dataset, args.period, args.scope, args.approval)
    finally:
        ledger.close()
    StateStore(province.instance() / "state").event("refused_bootstrap_reopened", dataset=args.dataset, period=args.period,
                                                    scope=args.scope, approval=args.approval)
    _print({"province": province.id, "reopened": {"dataset": args.dataset, "period": args.period, "scope": args.scope}})


def cmd_prioritize(province: Province, args) -> None:
    """These datasets are collected first (normal collection otherwise); --clear restores the handoff order."""
    state = StateStore(province.instance() / "state")
    entries = []
    for part in ([] if args.clear else [p for p in (args.datasets or "").split(",") if p]):
        name, _, count = part.partition(":")
        if count and (not count.isdigit() or int(count) < 1):
            raise ValueError("prioritize_items_invalid:" + part)
        entries.append({"dataset": name, "items": int(count) if count else None})
    unknown = [e["dataset"] for e in entries if e["dataset"] not in province.datasets()]
    if unknown or (not entries and not args.clear):
        raise ValueError("prioritize_datasets_unknown:" + ",".join(unknown) if unknown else "prioritize_datasets_required")
    ledger_path = province.instance() / "ledger.sqlite3"
    if ledger_path.is_file():
        from contextlib import closing
        with closing(Ledger(ledger_path, read_only=True)) as ledger:
            handoff = ledger.handoff()
        if handoff is not None:
            outside = [entry["dataset"] for entry in entries if entry["dataset"] not in handoff["scope"]]
            if outside:
                raise ValueError("prioritize_datasets_outside_scope:" + ",".join(outside))
    state.write("priority_datasets", entries)
    state.event("datasets_prioritized", datasets=",".join(
        e["dataset"] + (f":{e['items']}" if e["items"] else "") for e in entries) or "-")
    _print({"province": province.id, "priority_datasets": entries})


def cmd_retire_scope(province: Province, args) -> dict:
    """Offline: permanently remove approved duplicate datasets from a registered production handoff."""
    plan = json.loads(args.plan.read_text(encoding="utf-8"))
    if not isinstance(plan, dict) or set(plan) != {"retire"}:
        raise ValueError("scope_retirement_plan_invalid")
    instance = province.instance()
    path = instance / "ledger.sqlite3"
    if not path.is_file():
        raise ValueError("production_handoff_required")
    cursor = None
    cursor_path = instance / "state" / "page_cursor.json"
    if cursor_path.is_file():
        try:
            cursor = json.loads(cursor_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise ValueError("scope_retirement_cursor_unreadable") from None
    in_flight = []
    if isinstance(cursor, dict) and isinstance(cursor.get("dataset"), str):
        in_flight.append(cursor["dataset"])
    from contextlib import closing
    with closing(Ledger(path)) as ledger:
        from .production import ensure_receipt
        ensure_receipt(ledger, province)
        result = ledger.retire_scope(plan["retire"], args.approval, in_flight=in_flight)
    state = StateStore(instance / "state")
    state.event("scope_retired", datasets=[entry["dataset"] for entry in result["retired"]],
                aliases={entry["dataset"]: entry["alias_of"] for entry in result["retired"]},
                receipt_sha256=result["receipt_sha256"])
    output = {"province": province.id, **result}
    _print(output)
    return output


def cmd_backfill(province: Province, args) -> None:
    """Offline: these reports also get the days before what they know, back to their spec start.

    Anhui 2026-11-01: its handoff (legacy_pending_only) gave the per-option reports only the legacy
    queue's open candidates and the new days, and the legacy worker, newest day first, had reached
    September; the earlier months of 2026 were nobody's task. They become daily-seeded (what the legacy
    owner completed stays out, seed()), and those days go after every report's newer ones
    (``backfill_before``, _next_sendable). ``--dry-run`` writes nothing.
    """
    names = [name for name in args.datasets.split(",") if name]
    specs = province.datasets()
    production = getattr(province, "production_release", False)
    ledger = Ledger(province.instance() / "ledger.sqlite3", read_only=True) if production and args.dry_run else Ledger(
        province.instance() / "ledger.sqlite3")
    try:
        handoff = ledger.handoff()
        if handoff is None:
            raise ValueError("backfill_requires_a_handoff")
        outside = [name for name in names if name not in specs or name not in handoff["scope"]]
        if not names or outside:
            raise ValueError("backfill_datasets_outside_scope:" + ",".join(outside))
        legacy = ledger.legacy_periods()
        plan = {}
        for name in names:
            spec = specs[name]
            if not production and spec.period["kind"] != "day":
                raise ValueError("backfill_day_reports_only:" + name)
            known = [p for p in (ledger.oldest_task_period(name), min(legacy.get(name, {}) or [""]) or None) if p]
            if not known:
                raise ValueError("backfill_nothing_known:" + name)
            before = min(known)
            options = len(spec.scope_items())
            if production:
                from .production import annual_periods
                eligible = annual_periods(spec)
                periods_before = sum(p < before for p in eligible)
                pages = spec.request.get("pagination", {}).get("max_pages", 500) if "pagination" in spec.request else 1
                plan[name] = {"before": before, "periods": periods_before, "options": options,
                              "requests_at_most": periods_before * options * pages}
            else:
                days = sum(p < before for p in spec.periods_to_collect())
                plan[name] = {"before": before, "days": days, "options": options, "requests_at_most": days * options}
        result = {"province": province.id, "backfill": plan,
                  "requests_at_most": sum(item["requests_at_most"] for item in plan.values()),
                  "budget": ledger.request_budget(), "used": ledger.attempts_since_handoff()}
        if production:
            result["count_scope"] = "scheduled_data_pages_before_oldest_known_period"
        if args.dry_run:
            _print({**result, "dry_run": True})
            return
        if not (args.approval or "").strip():
            raise ValueError("backfill_approval_required")
        ledger.extend_scope(handoff["scope"], handoff["seeded"] + [n for n in names if n not in handoff["seeded"]], args.approval)
    finally:
        ledger.close()
    state = StateStore(province.instance() / "state")
    state.write("backfill_before", {**(state.read("backfill_before", {}) or {}), **{n: plan[n]["before"] for n in names}})
    state.event("backfill_granted", datasets=names, requests_at_most=result["requests_at_most"], approval=args.approval)
    _print(result)


def cmd_extend_scope(province: Province, args) -> None:
    """Offline: the approved order (a superset of the scope) and the datasets seeded daily from their spec periods."""
    plan = json.loads(args.plan.read_text(encoding="utf-8"))
    specs = province.datasets()
    unknown = [name for name in plan["order"] if name not in specs]
    if unknown:
        raise ValueError("scope_dataset_without_spec:" + ",".join(unknown))
    weak = [name for name in plan["seeded"] if specs[name].status not in ("sampled", "verified", "enabled")]
    if weak:
        raise ValueError("seeded_dataset_not_proven:" + ",".join(weak))
    ledger = Ledger(province.instance() / "ledger.sqlite3")
    try:
        _print({"province": province.id, **ledger.extend_scope(plan["order"], plan["seeded"], args.approval)})
    finally:
        ledger.close()


def cmd_import_manifest(province: Province, args) -> None:
    """Offline: the legacy main archive manifest as consumed export tombstones, so nothing it saved is sent again."""
    if province.id != "shanxi":
        raise ValueError("legacy_manifest_import_is_shanxi_only")
    from .migration.shanxi import manifest_tombstones
    ledger = Ledger(province.instance() / "ledger.sqlite3")
    try:
        handoff = ledger.handoff()
        if handoff is None:
            raise ValueError("late_import_requires_a_handoff")
        found = manifest_tombstones(args.manifest, province.datasets(), handoff["account_alias"])
        result = ledger.import_late_legacy(f"manifest:{args.manifest.name}", found["snapshot_sha256"], found["rows"],
                                           args.approval)
        _print({"province": province.id, **result, "skipped": found["skipped"], "datasets": found["datasets"],
                "snapshot_sha256": found["snapshot_sha256"]})
    finally:
        ledger.close()


def cmd_cutover(province: Province, args) -> None:
    """Offline cutover planning and ledger building (no browser, no site request)."""
    import importlib
    try:
        module = importlib.import_module(f".migration.{province.id}", __package__)
    except ModuleNotFoundError:
        raise ValueError("no_cutover_module_for_province") from None
    directory = province.datasets_dir
    if args.command == "cutover-plan":
        plan = (module.plan_cutover(args.snapshot) if province.id == "liaoning"
                else module.plan_cutover(args.snapshot, directory))
        if args.report:
            args.report.parent.mkdir(parents=True, exist_ok=True)
            with args.report.open("x", encoding="utf-8") as stream:
                json.dump(plan, stream, ensure_ascii=False, indent=1)
        _print({k: plan[k] for k in ("ready", "global_blockers", "scope", "pending_in_scope", "pending_total",
                                      "excluded_pending", "plan_sha256") if k in plan})
        return
    plan = json.loads(args.plan.read_text(encoding="utf-8"))
    cutover = json.loads((province.directory / "cutover.json").read_text(encoding="utf-8"))
    if province.id != "shanxi":
        raise ValueError("cutover_apply_cli_is_shanxi_only_for_now")
    result = module.apply_cutover(args.snapshot, directory, province.instance(), plan,
                                  legacy_owner={"stopped_evidence": args.owner_evidence}, code_sha=args.code_sha,
                                  approval=args.approval, request_budget=args.budget, cutover=cutover)
    _print({"receipt_sha256": result["receipt"]["receipt_sha256"], "scope": len(result["receipt"]["scope"]),
            "budget": result["receipt"]["request_budget"], "seeded": sum(result["seeded"].values()),
            "ledger": result["ledger"]})


async def _observation_page(province: Province, *, unique_site_page=False):
    """Attach to one existing page without work-page creation, navigation or frame resets."""
    from playwright.async_api import async_playwright
    from .browser.attach import cdp_endpoint, select_page

    playwright = await async_playwright().start()
    try:
        config = province.browser_config()
        browser = await playwright.chromium.connect_over_cdp(cdp_endpoint(config))
        page = select_page(browser, province.origin, None if unique_site_page else config.get("page_url_contains"))
        return playwright, page
    except BaseException:
        await playwright.stop()
        raise


async def _production_page(province: Province):
    return await _observation_page(province, unique_site_page=True)


async def _capture_observer(province: Province):
    from .browser.session import Recorder
    playwright, page = await _observation_page(province)
    try:
        recorder = Recorder(province.origin, province.instance() / "captures" / f"{time.strftime('%Y%m%d-%H%M%S')}.jsonl")
        tasks: set = set()

        def spawn(coroutine):
            task = asyncio.ensure_future(coroutine)
            tasks.add(task)
            task.add_done_callback(tasks.discard)

        recorder.attach(page.context, spawn)
        return playwright, recorder
    except BaseException:
        await playwright.stop()
        raise


async def _menu_recon(province, args):
    from .recon import menu_observe, menu_tree
    if args.command == "menu-observe" and not (province.instance() / "evidence/menu_tree.json").is_file():
        raise ValueError("observation_menu_tree_required")
    playwright, page = await _observation_page(province)
    try:
        result = (await menu_tree(page, province) if args.command == "menu-tree" else
                  await menu_observe(page, province, args.menus, args.max_business_requests))
        _print({**result, "menus": len(result["menus"]) if isinstance(result["menus"], list) else result["menus"]})
        if not result["ok"]:
            if result["requests"]["reason"] == "observation_tree_business_attempt" and not result["requests"]["needs_review"]:
                raise ValueError("observation_tree_business_attempt")
            raise ValueError("observation_stopped_requires_review:" + str(result["requests"]["reason"]))
    except OSError:
        raise ValueError("observation_evidence_unavailable") from None
    finally:
        await playwright.stop()


async def _sample_session(province, args):
    import sqlite3

    from .sampling import load_plan, run_session
    try:
        plan = load_plan(province, args.tasks, args.tasks_sha256, args.account_alias)
        result = await run_session(province, plan, args.max_business_requests, args.approval,
                                   args.account_alias, attach=_observation_page,
                                   record_intent=lambda: _record_adapting_operation(province, args))
    except (OSError, sqlite3.Error):
        raise ValueError("sampling_local_io_failed") from None
    _print(result)
    if not result["ok"]:
        raise ValueError("sampling_session_stopped:" + str(result["reason"]))


def _menus_arg(value):
    menus = [part.strip() for part in value.split(",")]
    if (not all(menus) or len(set(menus)) != len(menus)
            or any("?" in menu or "://" in menu or any(ord(char) < 32 for char in menu) for menu in menus)):
        raise argparse.ArgumentTypeError("menus must be distinct loaded menu IDs/local routes without query values")
    return menus


def _business_budget_arg(value):
    try:
        budget = int(value)
    except ValueError:
        budget = 0
    if budget <= 0:
        raise argparse.ArgumentTypeError("business request budget must be a positive integer")
    return budget


async def _capture(province: Province, minutes: float) -> None:
    if province.id in ADAPTING_PROVINCES | SAMPLING_PROVINCES:
        playwright, recorder = await _capture_observer(province)
    else:
        playwright, _, _, recorder = await _browser(province, record=True)
    try:
        print(f"Recording {province.name} API calls to {recorder.path} for {minutes} min; "
              "open the report and click query/export in the browser. Ctrl-C to finish.", file=sys.stderr)
        stopped = _stop_event()
        try:
            await asyncio.wait_for(stopped.wait(), timeout=minutes * 60)
        except asyncio.TimeoutError:
            pass
        _print({"captures": recorder.count, "file": str(recorder.path)})
    finally:
        await playwright.stop()


def cmd_candidate(province: Province, args) -> None:
    captures = sorted((province.instance() / "captures").glob("*.jsonl"))
    if not captures:
        raise SpecError("no capture files; run `capture` first")
    path = captures[-1] if args.file is None else args.file
    entry = adapt.read_capture(path, args.index)
    spec = adapt.candidate_from_capture(province, entry, args.id, args.name, args.period, args.start,
                                        args.date_field, args.transport)
    _print(spec.to_json())


def cmd_sample(province: Province, args) -> None:
    """Queue a sample for the running worker and wait for its result."""
    state = StateStore(province.instance() / "state")
    if args.dataset not in province.datasets():
        raise SpecError(f"unknown dataset {args.dataset}")
    command_id = enqueue(state, {"action": "sample", "dataset": args.dataset, "period": args.period,
                                 "scope": args.scope})
    deadline = time.time() + args.wait
    while time.time() < deadline:
        result = state.read("command_results", {}).get(command_id)
        if result is not None:
            _print(result)
            return
        time.sleep(2)
    _print({"queued": command_id, "note": "worker has not run it yet; is `pmos <id> run` active?"})


def cmd_enable(province: Province, args) -> None:
    spec = province.datasets()[args.dataset]
    _print(adapt.enable(spec, force_reason=args.force_reason).to_json())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pmos", description="Unified PMOS province collector")
    sub = parser.add_subparsers(dest="target", required=True)
    sub.add_parser("provinces", help="list provinces and dataset counts")
    offline_demo = sub.add_parser("offline-demo", help="fixed sanitized fixtures through the shared engine; no browser")
    offline_demo.add_argument("province", choices=["liaoning", "anhui", "shanxi", "all"])
    replay_parser = sub.add_parser("replay", help="read one controlled original; print aggregates only")
    replay_parser.add_argument("province", choices=["liaoning", "anhui", "shanxi"])
    replay_parser.add_argument("input", type=lambda v: __import__("pathlib").Path(v))
    replay_parser.add_argument("--sha256", required=True)
    replay_parser.add_argument("--contract", type=lambda v: __import__("pathlib").Path(v),
                               help="explicit phase-two bound contract; never use a credential config")
    replay_parser.add_argument("--contract-sha256")
    audit = sub.add_parser("offline-audit", help="rebuild local retained-source inventory; no network or queue writes")
    audit.add_argument("province", choices=["liaoning", "anhui", "shanxi"])
    audit.add_argument("--legacy-root", type=lambda v: __import__("pathlib").Path(v))
    audit.add_argument("--report", type=lambda v: __import__("pathlib").Path(v), help="optional output under pmos/var only")
    legacy = sub.add_parser("legacy-review", help="read a declared old queue and optionally index a NEW offline shadow")
    legacy.add_argument("province", choices=["liaoning", "anhui", "shanxi"])
    legacy.add_argument("format", choices=["journal", "jobs", "liaoning", "frontier", "sqlite-requests", "sqlite-publication"])
    legacy.add_argument("input", type=lambda v: __import__("pathlib").Path(v))
    legacy.add_argument("--sha256", required=True)
    legacy.add_argument("--account-alias", required=True)
    legacy.add_argument("--dataset", default="")
    legacy.add_argument("--period-kind", choices=["day", "week", "month", "year", "snapshot", "range", "week_start_monday"])
    legacy.add_argument("--operation", choices=["query", "export", "listing", "attachment", "article"],
                        help="reviewed operation; do not infer export/query from the queue filename")
    legacy.add_argument("--snapshot-anchor")
    legacy.add_argument("--attempts", type=lambda v: __import__("pathlib").Path(v))
    legacy.add_argument("--attempts-sha256")
    legacy.add_argument("--mapping", type=lambda v: __import__("pathlib").Path(v))
    legacy.add_argument("--mapping-sha256")
    legacy.add_argument("--shadow-dir", type=lambda v: __import__("pathlib").Path(v))
    queue_audit = sub.add_parser("legacy-audit", help="audit declared local legacy journals into a temporary fenced index")
    queue_audit.add_argument("province", choices=["liaoning", "anhui", "shanxi"])
    queue_audit.add_argument("--legacy-root", type=lambda v: __import__("pathlib").Path(v))
    queue_audit.add_argument("--report", type=lambda v: __import__("pathlib").Path(v))
    new = sub.add_parser("new-province", help="scaffold provinces/<id>")
    new.add_argument("id")
    new.add_argument("--name", required=True)
    new.add_argument("--origin", required=True)
    for pid in province_ids():
        p = sub.add_parser(pid, help=f"{pid} commands")
        commands = p.add_subparsers(dest="command", required=True)
        if pid == "jibei":
            commands.add_parser("check", help="show the retained Jibei menu inventory")
            commands.add_parser("datasets", help="list the retained Jibei menus and historical qualifications")
            j = commands.add_parser("review-work", help="review a frozen JSON work export against retained originals")
            j.add_argument("snapshot", type=Path)
            j.add_argument("--sha256", required=True)
            j.add_argument("--original-root", type=Path, required=True)
            j.add_argument("--account-alias", required=True)
            j.add_argument("--records", action="store_true", help="include per-row identity digests and holds")
            continue
        commands.add_parser("check", help="validate province.json and every dataset spec")
        d = commands.add_parser("datasets", help="list dataset specs")
        d.add_argument("--status")
        d.add_argument("--scopes", action="store_true", help="list scope keys and values")
        st_parser = commands.add_parser("status", help="instance status (no browser, no requests)")
        status_flags = st_parser.add_mutually_exclusive_group() if pid in PRODUCTION_PROVINCES else st_parser
        status_flags.add_argument("--mail", action="store_true", help="the metrics a status mail needs, as JSON")
        if pid in PRODUCTION_PROVINCES:
            status_flags.add_argument("--sampling-empty-rechecks", action="store_true", help="list retained empty pages and their rechecks")
        h = commands.add_parser("health", help="read-only fleet health (no archive scan)")
        h.add_argument("--unit-state", choices=("active", "inactive", "failed", "activating", "deactivating",
                                                 "reloading", "maintenance", "refreshing", "unknown"))
        for name in ("start", "stop", "pause", "resume"):
            commands.add_parser(name, help=f"{name} collection (read by the running worker)")
        a = commands.add_parser("ack", help="clear a reviewed block, e.g. after re-login")
        a.add_argument("reason")
        a.add_argument("--approval", required=True, help="the user's approval, verbatim")
        rh = commands.add_parser("release-hold", help="let one reviewed held dataset continue")
        rh.add_argument("dataset", nargs="?")
        rh.add_argument("--all", action="store_true", help="every dataset held for exactly --reason")
        rh.add_argument("--reason", required=True, help="the hold's reason, as status shows it")
        rh.add_argument("--approval", required=True, help="the user's approval, verbatim")
        sl = commands.add_parser("skip-lapse", help="a person's decision: the suspected query lapse is a real denial")
        sl.add_argument("--approval", required=True, help="the user's words, verbatim")
        st = commands.add_parser("settle-unknown", help="mark an interrupted attempt as unknown after review")
        st.add_argument("attempt", type=int)
        ra = commands.add_parser("review-attempt", help="offline: review a failed collection attempt")
        ra.add_argument("attempt", type=int)
        if pid in PRODUCTION_PROVINCES:
            hold = commands.add_parser("hold-dataset", help="pause collection for one or more approved datasets")
            hold.add_argument("datasets", help="comma-separated dataset IDs")
            hold.add_argument("--reason", required=True, help="a fixed lowercase reason code")
            hold.add_argument("--approval", required=True, help="the user's approval, verbatim")
            from .production_review import (RECOLLECT_AFTER_RELOGIN, RELEASE_ENTRY_RELOAD, RELEASE_LEGACY_DEFAULT,
                                            RETRY_EMPTY_RESPONSE)
            review_decisions = ("retry", "isolated", RECOLLECT_AFTER_RELOGIN)
            if registration(pid).production_entry_drain_seconds is not None:
                review_decisions += (RELEASE_ENTRY_RELOAD,)
            if registration(pid).production_empty_response_retry_datasets:
                review_decisions += (RETRY_EMPTY_RESPONSE,)
            if pid == "heilongjiang" and registration(pid).production_legacy_default_unsent_retry_datasets:
                review_decisions += (RELEASE_LEGACY_DEFAULT,)
            unsent = commands.add_parser("review-unsent-attempt", help="offline: release a failed identity with a proven unsent target")
            unsent.add_argument("attempt", type=int)
            unsent.add_argument("--approval", required=True, help="the user's approval, verbatim")
        else:
            review_decisions = ("not_sent", "isolated")
        ra.add_argument("--decision", required=True, choices=review_decisions)
        ra.add_argument("--approval", required=True, help="the user's approval, verbatim")
        commands.add_parser("run", help="attach to the logged-in browser and run the worker")
        accept = commands.add_parser("accept", help="acceptance run: only with a handoff receipt, stops at its budget")
        accept.add_argument("--preserve-existing-page", action="store_true", help="reviewed Liaoning handoff only: attach existing named page, no frame reset or new page")
        commands.add_parser("stop-all", help="no request of any kind, keepalive included (read by the worker)")
        eb = commands.add_parser("extend-budget", help="offline: add a user-approved request budget to the handoff")
        eb.add_argument("--add", required=True, type=int)
        eb.add_argument("--approval", required=True, help="the user's approval, verbatim")
        ub = commands.add_parser("unlimit-budget", help="offline: record a user-approved phase without a cumulative request cap")
        ub.add_argument("--phase", required=True, help="stable identifier for this approved phase")
        ub.add_argument("--approval", required=True, help="the user's approval, verbatim")
        cp = commands.add_parser("cutover-plan", help="offline: which datasets move from a frozen legacy snapshot")
        cp.add_argument("--snapshot", required=True, type=lambda v: __import__("pathlib").Path(v))
        cp.add_argument("--report", type=lambda v: __import__("pathlib").Path(v), help="write the full plan here")
        ca = commands.add_parser("cutover-apply", help="offline: build a NEW instance ledger with tombstones and the handoff")
        ca.add_argument("--snapshot", required=True, type=lambda v: __import__("pathlib").Path(v))
        ca.add_argument("--plan", required=True, type=lambda v: __import__("pathlib").Path(v))
        ca.add_argument("--budget", required=True, type=_budget_arg)
        ca.add_argument("--approval", required=True, help="the user's approval, verbatim")
        ca.add_argument("--owner-evidence", required=True, help="how the legacy owner was proven stopped")
        ca.add_argument("--code-sha", required=True)
        pb = commands.add_parser("probe-blank", help="queue one blank-option request (1000 per page) for the running worker")
        pb.add_argument("dataset")
        pb.add_argument("--period", required=True)
        pb.add_argument("--wait", type=float, default=180)
        pb.add_argument("--timeout", type=float, help="page-call timeout for this probe (at least the policy's)")
        pb.add_argument("--option", default="", help="an option value instead of blank (e.g. the page's default)")
        co = commands.add_parser("collect-one", help="queue: collect the dataset's next pending item now (normal collection)")
        co.add_argument("dataset")
        co.add_argument("--period", help="with --option: that day and option instead of the next pending item")
        co.add_argument("--option")
        co.add_argument("--wait", type=float, default=180)
        pr = commands.add_parser("probe-report", help="queue: what a report's form asks for (its mapping and widgets, or its query fields); no data request")
        pr.add_argument("dataset")
        pr.add_argument("--wait", type=float, default=180)
        tr = commands.add_parser("try-report", help="queue: one real request for a candidate in the handoff's scope; an answer makes it sampled")
        tr.add_argument("dataset")
        tr.add_argument("period")
        tr.add_argument("--approval", required=True, help="the user's words, verbatim")
        tr.add_argument("--scope", help="one option, as JSON (default the report's first)")
        tr.add_argument("--wait", type=float, default=300)
        rd = commands.add_parser("read-dictionary", help="queue: the options a report's own dictionary call lists now; no data request")
        rd.add_argument("dataset")
        rd.add_argument("--period", help="the day it is asked for (default yesterday)")
        rd.add_argument("--wait", type=float, default=180)
        pa = commands.add_parser("probe-api-blank",
                                 help="queue: replay the page's query once with every option blank (after collect-one)")
        pa.add_argument("dataset")
        pa.add_argument("--period", required=True)
        pa.add_argument("--wait", type=float, default=180)
        pe = commands.add_parser("probe-export-blank", help="queue: the export endpoint once with every option blank")
        pe.add_argument("dataset")
        pe.add_argument("--period", required=True)
        pe.add_argument("--export-path", required=True)
        pe.add_argument("--date-field", default="tdate")
        pe.add_argument("--option", default="", help="an option value instead of blank (e.g. the page's default)")
        pe.add_argument("--wait", type=float, default=180)
        rd = commands.add_parser("release-denied", help="offline: user-approved, denied (40302) attempts back to pending")
        rd.add_argument("attempts", help="attempt ids, e.g. 622-637 or 622,623")
        rd.add_argument("--defer", action="store_true", help="not yet published: the items wait for the next day")
        rd.add_argument("--approval", required=True, help="the user's approval, verbatim")
        ra = commands.add_parser("release-auth-expired",
                                 help="offline: user-approved, attempts answered 'login expired' (401) back to pending")
        ra.add_argument("attempts", help="attempt ids, e.g. 17579 or 17579,17580")
        ra.add_argument("--approval", required=True, help="the user's approval, verbatim")
        re_ = commands.add_parser("release-early",
                                  help="offline: user-approved, an answer saved before its day was published waits again")
        re_.add_argument("attempt", type=int)
        re_.add_argument("--approval", required=True, help="the user's approval, verbatim")
        pr = commands.add_parser("prioritize", help="these datasets are collected first (read by the running worker)")
        pr.add_argument("datasets", nargs="?", help="comma-separated dataset ids in order, each optionally :N items")
        pr.add_argument("--clear", action="store_true", help="back to the handoff order")
        rb = commands.add_parser("reopen-refused-bootstrap",
                                 help="an item isolated when the spacing refused its bootstrap goes back to pending")
        rb.add_argument("dataset")
        rb.add_argument("period")
        rb.add_argument("scope")
        rb.add_argument("--approval", required=True, help="the user's approval, verbatim")
        ru = commands.add_parser("review-unsent",
                                 help="offline: user-approved, reviewed page-menu failures (or one stopped mid-navigation) consume nothing")
        ru.add_argument("attempts", help="attempt ids, e.g. 3-16 or 3,4,17")
        ru.add_argument("--approval", required=True, help="the user's approval, verbatim")
        ri = commands.add_parser("release-interrupted", help="offline: an answer lost when the worker was stopped may be asked once more")
        ri.add_argument("attempt", type=int)
        ri.add_argument("--approval", required=True, help="the user's approval, verbatim")
        rs = commands.add_parser("release-sample", help="a sample refused for more pages than could be read then may be asked once more")
        rs.add_argument("attempt", type=int)
        rs.add_argument("--approval", required=True, help="the user's approval, verbatim")
        rt = commands.add_parser("reopen-task", help="an item that failed for meeting a consumed identity, once that identity was released")
        rt.add_argument("dataset")
        rt.add_argument("period")
        rt.add_argument("--scope", default="", help="the item's scope key, if it has one")
        rt.add_argument("--approval", required=True, help="the user's approval, verbatim")
        rsf = commands.add_parser("release-stage-failure", help="one item of a report whose stage answered something else may be asked once more")
        rsf.add_argument("attempt", type=int)
        rsf.add_argument("--approval", required=True, help="the user's approval, verbatim")
        rdisc = commands.add_parser("release-discovery", help="after review: a held dropdown discovery runs again")
        rdisc.add_argument("dataset", nargs="?")
        rdisc.add_argument("--all", action="store_true", help="every held discovery")
        rdisc.add_argument("--approval", required=True, help="the user's approval, verbatim")
        es = commands.add_parser("extend-scope", help="offline: add a user-approved collection order and daily seeding")
        es.add_argument("--plan", required=True, type=lambda v: __import__("pathlib").Path(v),
                        help="JSON with order and seeded, e.g. provinces/<id>/full_year_scope.json")
        es.add_argument("--approval", required=True, help="the user's approval, verbatim")
        bf = commands.add_parser("backfill", help="offline: the days before what these reports know, after every new day")
        bf.add_argument("--datasets", required=True, help="comma separated")
        bf.add_argument("--approval", help="the user's approval, verbatim")
        bf.add_argument("--dry-run", action="store_true", help="only print the plan")
        im = commands.add_parser("import-legacy-manifest",
                                 help="offline: the legacy main archive manifest as consumed tombstones (after handoff)")
        im.add_argument("--manifest", required=True, type=lambda v: __import__("pathlib").Path(v))
        im.add_argument("--approval", required=True, help="the user's approval, verbatim")
        c = commands.add_parser("capture", help="record the page's own API calls while a human browses")
        c.add_argument("--minutes", type=float, default=10)
        if pid in ADAPTING_PROVINCES | SAMPLING_PROVINCES:
            c.add_argument("--approval", required=True, help="the user's approval, verbatim")
            tree = commands.add_parser("menu-tree", help="read loaded menu data with zero business requests")
            tree.add_argument("--approval", required=True, help="the user's approval, verbatim")
            observe = commands.add_parser("menu-observe", help="observe loaded menus sequentially within a business budget")
            observe.add_argument("--menus", required=True, type=_menus_arg)
            observe.add_argument("--max-business-requests", required=True, type=_business_budget_arg)
            observe.add_argument("--approval", required=True, help="the user's approval, verbatim")
        if pid in SAMPLING_PROVINCES:
            session = commands.add_parser("sample-session", help="foreground: only explicit sample identities, finite business budget")
            session.add_argument("--tasks", type=Path, required=True, help="private JSON list of exact dataset/period/dimensions/page tasks")
            session.add_argument("--tasks-sha256", required=True)
            session.add_argument("--account-alias", required=True, help="stable non-secret instance account alias")
            session.add_argument("--max-business-requests", type=_business_budget_arg, required=True)
            session.add_argument("--approval", required=True, help="the user's approval, verbatim")
        if pid in PRODUCTION_PROVINCES:
            if registration(pid).production_menu_observation:
                mo = commands.add_parser("observe-menus", help="observe reviewed native menus with the worker stopped")
                mo.add_argument("--menus", required=True, type=_menus_arg, help="ordered inventory aliases")
                mo.add_argument("--menu-tree", type=Path, help="reviewed private menu_tree.json (default: instance evidence)")
                conditions = mo.add_mutually_exclusive_group(required=True)
                conditions.add_argument("--date", help="fixed China calendar day for the native filters")
                conditions.add_argument("--default-conditions", action="store_true",
                                        help="keep the native filters and allow at most one verified target per menu")
                mo.add_argument("--sentinels", type=int, help="fixed date only: stop if the first N menus are unavailable")
                mo.add_argument("--max-menu-business", required=True, type=int)
                mo.add_argument("--max-entry-business", required=True, type=int)
                mo.add_argument("--max-business-requests", required=True, type=int)
                mo.add_argument("--max-requests", required=True, type=int, help="cap for all HTTP routes")
                mo.add_argument("--approval", required=True, help="the user's approval, verbatim")
            if registration(pid).production_candidate_runs:
                cr = commands.add_parser("candidate-run", help="run fixed-day candidates with a total request cap")
                cr.add_argument("--datasets", required=True, help="comma separated dataset IDs")
                mode = cr.add_mutually_exclusive_group()
                mode.add_argument("--inspect-navigation", action="store_true",
                                help="inspect registered menus; at most 150 site requests")
                if registration(pid).production_directory_evidence:
                    mode.add_argument("--directory-evidence", action="store_true",
                                      help="inspect one held shared directory with at most one native first-page query")
                cr.add_argument("--require-ready-portal", action="store_true",
                                help="reuse an already loaded entry page and menu tree for inspection")
                cr.add_argument("--inspect-attachment-controls", nargs="+", type=int, metavar="ROW",
                                help="with --inspect-navigation, allow one verified native query and inspect up to five zero-based rows")
                cr.add_argument("--inspect-attachment-click", type=int, metavar="ROW",
                                help="inspect one native attachment click on a row named in --inspect-attachment-controls")
                cr.add_argument("--max-requests", type=int, required=True, help="cap for all site requests")
                cr.add_argument("--approval", required=True, help="the user's approval, verbatim")
            if registration(pid).production_scoped_options:
                bs = commands.add_parser("backfill-scopes", help="offline: seed option scopes for existing handoff datasets")
                bs.add_argument("--datasets", required=True, help="comma separated")
                bs.add_argument("--approval", help="the user's approval, verbatim")
                bs.add_argument("--dry-run", action="store_true", help="only count missing tasks")
            if registration(pid).production_early_rechecks:
                er = commands.add_parser("backfill-early-rechecks", help="offline: register one recheck per early settled day and scope")
                er.add_argument("--approval", help="the user's approval, verbatim")
                er.add_argument("--dry-run", action="store_true", help="only count eligible tasks")
            for name in ("accept", "pause", "resume", "stop-all", "settle-unknown"):
                commands.choices[name].add_argument("--approval", help="required for production, verbatim")
            retire = commands.add_parser("retire-scope", help="offline: permanently remove approved duplicate datasets")
            retire.add_argument("--plan", required=True, type=Path,
                                help="JSON with retire entries containing dataset, alias_of and reason")
            retire.add_argument("--approval", required=True, help="the user's approval, verbatim")
            aq = commands.add_parser("accept-quarantined", help="offline: accept one complete isolated answer with the worker stopped")
            aq.add_argument("attempt", type=int)
            aq.add_argument("--approval", required=True, help="the user's approval, verbatim")
            if registration(pid).production_directory_ownership:
                review = commands.add_parser("review-directory-ownership",
                                             help="offline: review one isolated directory response with the worker stopped")
                review.add_argument("attempt", type=int)
                review.add_argument("--decision", choices=("accept", "reject", "accept-recollected"), required=True,
                                    help="accept-recollected verifies an already sent, authorized replacement page")
                review.add_argument("--source-sha256", required=True, help="SHA-256 of the reviewed original")
                review.add_argument("--approval", required=True, help="the user's approval, verbatim")
                recollect = commands.add_parser("recollect-directory-page",
                                                help="offline: authorize one new attempt for a rejected directory page")
                recollect.add_argument("attempt", type=int)
                prior = recollect.add_mutually_exclusive_group()
                prior.add_argument("--after-unsent", type=int,
                                   help="reauthorize after this exact replacement was proved not sent")
                prior.add_argument("--after-rejected", type=int,
                                   help="reauthorize once after this sent replacement was reviewed and rejected for a wrong page")
                recollect.add_argument("--source-sha256", required=True, help="SHA-256 of the rejected original")
                recollect.add_argument("--rejected-sha256", help="SHA-256 of the rejected replacement original")
                recollect.add_argument("--approval", required=True, help="the user's approval, verbatim")
                if registration(pid).production_directory_evidence:
                    recover = commands.add_parser("recover-directory-snapshot",
                                                  help="offline: preserve an unproved old page and authorize a new dated snapshot")
                    recover.add_argument("attempt", type=int, help="the old formal first-page attempt")
                    recover.add_argument("--date", required=True, help="the actual collection date (today in China)")
                    recover.add_argument("--source-sha256", required=True, help="SHA-256 of the old formal original")
                    recover.add_argument("--evidence-run", required=True, help="run of the local rows_bound candidate receipt")
                    recover.add_argument("--result-sha256", required=True, help="SHA-256 of that candidate result")
                    recover.add_argument("--approval", required=True, help="the user's approval, verbatim")
            rs = commands.add_parser("reopen-settled", help="offline: approve one recollection of settled periods")
            rs.add_argument("dataset")
            rs.add_argument("periods", nargs="+")
            rs.add_argument("--scope", default="", help="the exact task scope key, if scoped")
            rs.add_argument("--reason", choices=("request_fixed", "period_incomplete"), required=True)
            rs.add_argument("--approval", required=True, help="the user's approval, verbatim")
            first = commands.add_parser("first-handoff", help="offline: hand off a stopped sampling or observation instance")
            first.add_argument("--sample-instance", type=Path, required=True)
            first.add_argument("--account-alias", required=True)
            first.add_argument("--datasets", required=True, help="comma-separated enabled dataset IDs")
            first.add_argument("--trial-date", required=True, help="exact China calendar date for trial tasks")
            first.add_argument("--budget", type=_business_budget_arg, required=True)
            first.add_argument("--keepalive-dataset")
            first.add_argument("--keepalive-period")
            first.add_argument("--approval", required=True, help="the user's approval, verbatim")
        cand = commands.add_parser("candidate", help="create a candidate spec from a captured call")
        cand.add_argument("index", type=int)
        cand.add_argument("--id", required=True)
        cand.add_argument("--name", required=True)
        cand.add_argument("--period", choices=["day", "month", "year", "snapshot"], required=True)
        cand.add_argument("--start", required=True)
        cand.add_argument("--date-field", action="append")
        cand.add_argument("--transport", choices=["fetch", "component", "ui"], default="fetch")
        cand.add_argument("--file", type=lambda v: __import__("pathlib").Path(v))
        s = commands.add_parser("sample", help="one adaptation sample through the running worker")
        s.add_argument("dataset")
        s.add_argument("period")
        s.add_argument("--scope", help="scope key (see `datasets --scopes`); default: the first scope")
        s.add_argument("--wait", type=float, default=300)
        e = commands.add_parser("enable", help="enable a verified dataset")
        e.add_argument("dataset")
        e.add_argument("--force-reason")
    args = parser.parse_args(argv)
    try:
        adapting = _adapting_province(args)
        if adapting is not None:
            if (getattr(adapting, "production_release", False)
                    and (args.command in _PRODUCTION_ARGUMENTS or args.command in _PRODUCTION_EXTRA_COMMANDS)):
                try:
                    _production_command(adapting, args)
                except (OSError, __import__("sqlite3").Error):
                    raise ValueError("production_local_io_failed") from None
            elif args.command == "sample-session":
                from .browser.observation import province_owner
                with province_owner(adapting.id):
                    asyncio.run(_sample_session(adapting, args))
            elif args.command in ("capture", "menu-tree", "menu-observe"):
                from contextlib import nullcontext
                from .browser.observation import observation_owner, province_owner
                owner = province_owner(adapting.id) if adapting.id in PRODUCTION_PROVINCES else nullcontext()
                with owner, observation_owner(adapting.instance()):
                    asyncio.run(_capture(adapting, args.minutes) if args.command == "capture" else _menu_recon(adapting, args))
            else:
                {"check": cmd_check, "datasets": cmd_datasets, "status": cmd_status,
                 "health": cmd_health, "candidate": cmd_candidate}[args.command](adapting, args)
            return 0
        if args.target == "jibei":
            from .migration.jibei import INVENTORY, summary
            if args.command in ("check", "datasets"):
                inventory = json.loads(INVENTORY.read_bytes())
                specs = Province.load("jibei").datasets()
                _print({**summary(inventory), "candidate_first_pages": len(specs),
                        "enabled": sum(s.status == "enabled" for s in specs.values())}
                       if args.command == "check" else
                       [{**s, "candidate_first_page": s["id"] in specs} for s in inventory["entries"]])
            else:
                from .migration.jibei_review import review
                result = review(args.snapshot, args.sha256, args.original_root, args.account_alias)
                if not args.records:
                    result.pop("records")
                _print(result)
        elif args.target == "offline-demo":
            from .offline import demo
            ids = ["liaoning", "anhui", "shanxi"] if args.province == "all" else [args.province]
            _print([asyncio.run(demo(pid)) for pid in ids])
        elif args.target == "replay":
            from .offline import replay
            contract = None
            if args.contract is not None:
                from .queue_compat import read_json
                if not args.contract_sha256:
                    raise ValueError("contract_sha256_required")
                contract, _ = read_json(args.contract, expected_sha256=args.contract_sha256)
            _print(replay(args.province, args.input, args.sha256, contract=contract))
        elif args.target == "offline-audit":
            from .offline import audit_inventory
            from .contracts import canonical
            report = audit_inventory(args.province, args.legacy_root or REPO.parent / args.province)
            if args.report:
                path = offline_output(args.report)
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("xb") as stream:
                    stream.write(canonical(report) + b"\n")
            _print({k: report[k] for k in report if k not in {
                "entries", "units", "excluded_units", "sources", "indicator_rows", "input_refs", "source_references",
                "catalog_references", "public_input_hashes"}})
        elif args.target == "legacy-review":
            cmd_legacy_review(args)
        elif args.target == "legacy-audit":
            from .queue_audit import audit_queues
            from .contracts import canonical
            report = audit_queues(args.province, args.legacy_root or REPO.parent / args.province)
            if args.report:
                path = offline_output(args.report)
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("xb") as stream:
                    stream.write(canonical(report) + b"\n")
            _print({k: report[k] for k in report if k not in {"source_views", "source_refs"}})
        elif args.target == "new-province" or getattr(args, "command", None) not in (
                None, "check", "datasets", "status", "health", "accept", "stop-all", "cutover-plan", "cutover-apply",
                "extend-budget", "unlimit-budget", "review-attempt", "ack", "release-hold", "extend-scope", "backfill", "pause", "resume", "skip-lapse",
                "import-legacy-manifest", "release-denied", "release-early", "release-interrupted", "release-sample", "reopen-task", "release-stage-failure", "release-discovery", "review-unsent", "prioritize", "probe-blank", "probe-report", "read-dictionary", "try-report", "collect-one", "probe-api-blank", "probe-export-blank", "release-auth-expired", "reopen-refused-bootstrap"):
            # This release cannot attach outside acceptance, queue a sample or
            # enable a dataset; clearing a block or a hold needs the user's
            # approval text. pause/resume only toggle collection of a running
            # worker (it keeps renewing the login). No environment variable bypass.
            raise ValueError("offline_release_live_actions_disabled; see docs/ACCEPTANCE.md")
        elif args.target == "provinces":
            cmd_provinces(args)
        elif args.target == "new-province":
            _print({"created": str(adapt.scaffold(args.id, args.name, args.origin))})
        else:
            province = Province.load(args.target)
            handlers = {"check": cmd_check, "datasets": cmd_datasets, "status": cmd_status, "health": cmd_health,
                        "start": cmd_control, "stop": cmd_control, "pause": cmd_control, "resume": cmd_control,
                        "ack": cmd_ack, "settle-unknown": cmd_settle, "review-attempt": cmd_review_attempt,
                        "release-hold": cmd_release_hold, "skip-lapse": cmd_skip_lapse,
                        "candidate": cmd_candidate,
                        "sample": cmd_sample, "enable": cmd_enable}
            if args.command == "run":
                asyncio.run(_run(province))
            elif args.command == "accept":
                handoff = acceptance_gate(province)
                asyncio.run(_accept(province, handoff, preserve_existing_page=True) if args.preserve_existing_page else _accept(province, handoff))
            elif args.command == "stop-all":
                StateStore(province.instance() / "state").set_control(stop_all=True)
                _print({"province": province.id, "stop_all": True})
            elif args.command in ("cutover-plan", "cutover-apply"):
                cmd_cutover(province, args)
            elif args.command == "probe-blank":
                cmd_probe_blank(province, args)
            elif args.command in ("collect-one", "probe-api-blank", "probe-export-blank"):
                cmd_queue_and_wait(province, args)
            elif args.command in ("probe-report", "read-dictionary"):
                cmd_look(province, args)
            elif args.command == "try-report":
                cmd_try_report(province, args)
            elif args.command == "release-denied":
                cmd_release_denied(province, args)
            elif args.command == "release-auth-expired":
                cmd_release_auth_expired(province, args)
            elif args.command == "release-early":
                cmd_release_early(province, args)
            elif args.command == "release-discovery":
                cmd_release_discovery(province, args)
            elif args.command == "release-sample":
                cmd_release_sample(province, args)
            elif args.command == "reopen-task":
                cmd_reopen_task(province, args)
            elif args.command == "release-stage-failure":
                cmd_release_stage_failure(province, args)
            elif args.command == "release-interrupted":
                cmd_release_interrupted(province, args)
            elif args.command == "review-unsent":
                cmd_review_unsent(province, args)
            elif args.command == "reopen-refused-bootstrap":
                cmd_reopen_refused_bootstrap(province, args)
            elif args.command == "prioritize":
                cmd_prioritize(province, args)
            elif args.command == "extend-scope":
                cmd_extend_scope(province, args)
            elif args.command == "backfill":
                cmd_backfill(province, args)
            elif args.command == "import-legacy-manifest":
                cmd_import_manifest(province, args)
            elif args.command == "extend-budget":
                ledger = Ledger(province.instance() / "ledger.sqlite3")
                try:
                    _print({"province": province.id, **ledger.extend_handoff(args.add, args.approval)})
                finally:
                    ledger.close()
            elif args.command == "unlimit-budget":
                ledger = Ledger(province.instance() / "ledger.sqlite3")
                try:
                    _print({"province": province.id, **ledger.unlimit_handoff(args.phase, args.approval)})
                finally:
                    ledger.close()
            elif args.command == "capture":
                asyncio.run(_capture(province, args.minutes))
            else:
                handlers[args.command](province, args)
        return 0
    except (SpecError, ValueError, Fault) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


def offline_output(path):
    result = path.resolve()
    if not result.is_relative_to((REPO / "var").resolve()):
        raise ValueError("offline_output_must_be_under_pmos_var")
    return result


def cmd_legacy_review(args):
    import hashlib
    from .queue_compat import (QueueContext, read_json, decode_journal, decode_jobs, decode_liaoning,
        decode_frontier, read_native_sqlite, summarize, import_shadow)
    mapping = {}
    if args.mapping:
        if not args.mapping_sha256:
            raise ValueError("mapping_sha256_required")
        mapping, _ = read_json(args.mapping, expected_sha256=args.mapping_sha256)
    context = QueueContext(args.province, args.account_alias, args.dataset, args.period_kind,
        operation=args.operation or mapping.get("operation", "query"),
        dataset_aliases=mapping.get("dataset_aliases", {}), snapshot_anchor=args.snapshot_anchor)
    context.check()
    if args.format.startswith("sqlite-"):
        if args.input.is_symlink():
            raise ValueError("regular_queue_snapshot_required")
        before = hashlib.sha256(args.input.read_bytes()).hexdigest()
        if before != args.sha256:
            raise ValueError("queue_snapshot_sha256_changed")
        rows = read_native_sqlite(args.input, context, table="work" if args.format.endswith("publication") else "requests")
    else:
        value, before = read_json(args.input, expected_sha256=args.sha256)
        if args.format == "journal":
            rows = decode_journal(value, context)
        elif args.format == "jobs":
            attempts = None
            if args.attempts:
                if not args.attempts_sha256:
                    raise ValueError("attempts_sha256_required")
                attempts, _ = read_json(args.attempts, expected_sha256=args.attempts_sha256)
            rows = decode_jobs(value, context, attempts=attempts)
        elif args.format == "liaoning":
            rows = decode_liaoning(value, context, period_kinds=mapping.get("period_kinds"),
                                    source_contracts=mapping.get("source_contracts"))
        else:
            rows = decode_frontier(value, context)
    if hashlib.sha256(args.input.read_bytes()).hexdigest() != before:
        raise ValueError("rolling_source_changed_requires_new_snapshot")
    result = {"province": args.province, "source_sha256": before, **summarize(rows)}
    if args.shadow_dir:
        directory = offline_output(args.shadow_dir)
        if directory.exists():
            raise ValueError("new_offline_shadow_directory_required")
        ledger = Ledger(directory / "ledger.sqlite3")
        try:
            result.update(import_shadow(ledger, rows, context, source_id=args.format, snapshot_sha256=before))
            result["index"] = ledger.legacy_summary()
        finally:
            ledger.close()
    _print(result)
