"""Review and recover one verified Jilin read-only list timeout."""
from __future__ import annotations

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import re
import time
from types import SimpleNamespace

from pmos.browser.observation import province_owner
from pmos.cli import _record_adapting_operation
from pmos.ledger import Ledger
from pmos.production_jilin_review import (_event_moment, _jsonl, _reviewed_request, _validate_incomplete, list_timeout_counts,
                                         list_timeout_threshold_reached, validate_recollection_timeout)
from pmos.production_jilin_timeout_cooldown import (COOLDOWN_DECISION, ensure_no_cooldown_requests, fleet_check_receipt,
                                                    guard_timeout_cooldown)
from pmos.production_jilin_unknown_evidence import (GUARD_UNKNOWN, INTERRUPTED_LIST_RETRY, LIST_QUERY, LIST_TIMEOUT_DECISION, LIST_TIMEOUT_HOLD,
                                                     PAGE_VIEW_APPROVAL, RECOLLECT_PAGE_TIMEOUT, UNKNOWN_REQUEST)
from pmos.province import Province
from pmos.state import StateStore, now_iso
from tools.jilin_planned_cutover import (Cutover, CutoverError, Host, UNKNOWN_DECISION, collecting, fields_match,
                                        canonical_sha256, require, reviewed_unknown, verify_release, verify_source_branch)


def inspect_timeout(host, state, province, attempt):
    block = state.blocked()
    if fields_match(block, {"reason": GUARD_UNKNOWN}):
        with closing(Ledger(host.instance / "ledger.sqlite3", read_only=True)) as ledger:
            entry = _validate_incomplete(ledger, host.instance, province, state, attempt, approval=host.approval)
        if entry.get("block_reason") != GUARD_UNKNOWN:
            raise ValueError("review_list_timeout_block_mismatch")
        return block, entry["dataset"], entry["period"], entry["attempt_scope"], entry["timeout_counts"]
    if (not fields_match(block, {"reason": UNKNOWN_REQUEST, "category": "unknown", "keepalive_allowed": False})
            or block.get("http_status") is not None or block.get("business_status") is not None):
        raise ValueError("review_list_timeout_block_mismatch")
    with closing(Ledger(host.instance / "ledger.sqlite3", read_only=True)) as ledger:
        if ledger.unsettled() or ledger.db.execute("SELECT 1 FROM production_requests WHERE outcome='pending'").fetchone():
            raise ValueError("production_unsettled_requires_review")
        row = ledger.db.execute(
            "SELECT a.*,i.identity_key FROM attempts a JOIN attempt_identities i ON i.attempt_id=a.id "
            "WHERE a.id=? AND a.id=(SELECT MAX(id) FROM attempts)", (attempt,),
        ).fetchone()
        if (row is None or (row["kind"], row["outcome"], row["reason"], row["http_status"], row["business_status"]) !=
                ("collect", "unknown", UNKNOWN_REQUEST, None, None)):
            raise ValueError("review_list_timeout_attempt_not_eligible")
        spec = province.datasets().get(row["dataset"])
        if spec is None or (spec.request.get("method"), spec.request.get("path")) != ("POST", LIST_QUERY):
            raise ValueError("review_list_timeout_spec_not_supported")
        target, stop_at = _reviewed_request(ledger, host.instance, row, spec,
                                            first_page=row["scope"].rsplit(".", 1)[-1] == "p0001")
        if abs((_event_moment(block) - stop_at).total_seconds()) >= 2:
            raise ValueError("review_list_timeout_block_mismatch")
        counts = list_timeout_counts(ledger, host.instance, target)
        return block, row["dataset"], row["period"], row["scope"], counts


def reviewed_timeout(host, state, attempt):
    with host.ledger() as db:
        key, isolated, _, entry, approval = reviewed_unknown(db, attempt)
    dataset, period, scope = key
    hold = state.read("dataset_holds", {}).get(dataset)
    target = entry["incomplete_target"]
    proof = bool(scope)
    recollection = entry.get("decision") == RECOLLECT_PAGE_TIMEOUT
    hold_valid = fields_match(hold, {"status": "paused", "reason": LIST_TIMEOUT_HOLD, "attempt_id": attempt,
                                     "period": period, "approval": approval})
    hold_released = recollection and hold is None and state.blocked() is None
    block = state.read("block_history_last") if hold_released else (hold or {}).get("block")
    if (isolated or approval != host.approval or entry.get("automatic_timeout") is not True
            or not (hold_valid or hold_released)
            or not fields_match(block, {"reason": UNKNOWN_REQUEST, "category": "unknown", "keepalive_allowed": False})
            or abs(_event_moment(block).timestamp() - target["ended_at"]) >= 2):
        raise ValueError("review_list_timeout_receipt_mismatch")
    if recollection:
        if canonical_sha256(block) != entry["block_canonical_sha256"]:
            raise ValueError("review_list_timeout_receipt_mismatch")
        event_path = host.instance / "state/events.jsonl"
        matches = [{key: value for key, value in event.items() if key != "at"}
                   for _, event in _jsonl(event_path) if (event.get("phase"), event.get("attempt")) == (
                       "recollection_list_timeout_reviewed", attempt)]
        if matches != [{"phase": "recollection_list_timeout_reviewed", "approval": approval, **entry}]:
            raise ValueError("review_list_timeout_receipt_mismatch")
    if proof:
        plan = state.read("jilin_filter_trials", {}).get(dataset)
        expected = {"status": "pending", "proof_id": entry["replacement_proof_id"], "max_queries": entry["max_queries"]}
        if entry.get("resume_page") is True:
            expected["last_recovery"] = entry["recovery"]
        else:
            expected.update(restarted_unknown=attempt, queries={})
        if not fields_match(plan, expected):
            raise ValueError("review_list_timeout_receipt_mismatch")
    return dataset, period, scope, entry, block, proof


def finish_recovery(host, state, release, attempt, checked, commit):
    dataset, period, scope, entry, block, _ = reviewed_timeout(host, state, attempt)
    recollection = entry.get("decision") == RECOLLECT_PAGE_TIMEOUT
    unit = host.unit()
    cutover = Cutover(host, release, release)
    if unit["MainPID"] == "0":
        with host.stopped_instance():
            active_block = state.blocked()
            cursor_sha = entry.get("cursor_sha256") if recollection else None
            cursor = state.read("page_cursor")
            if ((host.raw_state_sha256("page_cursor") if cursor is not None else None) != cursor_sha
                    or active_block not in (None, block)):
                raise ValueError("review_list_timeout_state_changed")
            if recollection and (any(host.queue()) or active_block is not None and
                                  host.raw_state_sha256("block") != entry["block_sha256"]):
                raise ValueError("review_list_timeout_state_changed")
            if active_block is not None and host.command(release, "ack", UNKNOWN_REQUEST) != {"cleared": block}:
                raise ValueError("review_list_timeout_ack_mismatch")
            if state.read("block_history_last") != block or not collecting(host.command(release, "resume")):
                raise ValueError("review_list_timeout_resume_failed")
            if recollection and dataset in state.read("dataset_holds", {}) and host.command(
                    release, "release-hold", dataset, "--reason", LIST_TIMEOUT_HOLD) != {
                        "released": [dataset], "reason": LIST_TIMEOUT_HOLD}:
                raise ValueError("review_list_timeout_release_mismatch")
        started = cutover.start(release)
    else:
        started = cutover.running(release=release)
        if state.read("block_history_last") != block or state.blocked() is not None:
            raise ValueError("review_list_timeout_state_changed")
        if recollection and dataset in state.read("dataset_holds", {}):
            raise ValueError("review_list_timeout_release_mismatch")
    if (not recollection or dataset in state.read("dataset_holds", {})) and host.command(
            release, "release-hold", dataset, "--reason", LIST_TIMEOUT_HOLD) != {
            "released": [dataset], "reason": LIST_TIMEOUT_HOLD}:
        raise ValueError("review_list_timeout_release_mismatch")
    target = entry["incomplete_target"]
    host.emit("timeout_recovered", attempt=attempt, dataset=dataset, period=period, scope=scope,
              counts=entry["timeout_counts"], commit=commit, checked_files=checked, pid=started["MainPID"],
              approval=host.approval, run=target["run"], sequence=target["sequence"], recovery=entry.get("recovery"),
              resume_page=entry.get("resume_page"), next_page=entry.get("next_page"))
    return 0


def recover(host, attempt, *, apply):
    release = host.current()
    metadata = json.loads((release / "RELEASE.json").read_bytes())
    commit = metadata["commit"]
    checked, _ = verify_release(release, commit, host.link.parent)
    profile = json.loads((release / "provinces/jilin/province.json").read_bytes())
    if profile["release"]["mode"] != "production" or profile["policy"]["response_interval_seconds"] != 1:
        raise ValueError("review_list_timeout_release_mismatch")
    if Path.cwd().resolve() != release or host.command(release, "check").get("ok") is not True:
        raise ValueError("review_list_timeout_check_failed")
    os.environ["PMOS_DATA"] = str(host.data)
    province = Province.load("jilin")
    state = StateStore(host.instance / "state")
    if state.blocked() is None:
        dataset, period, scope, entry, block, _ = reviewed_timeout(host, state, attempt)
        if state.read("block_history_last") != block:
            raise ValueError("review_list_timeout_state_changed")
        if apply:
            return finish_recovery(host, state, release, attempt, checked, commit)
        host.emit("timeout_recovery_incomplete", attempt=attempt, dataset=dataset, period=period, scope=scope,
                  counts=entry["timeout_counts"], commit=commit, checked_files=checked)
        return 0
    unit = host.unit()
    if unit["MainPID"] != "0" or (unit["ActiveState"], unit["SubState"]) not in (
            ("inactive", "dead"), ("failed", "failed"), ("activating", "auto-restart")):
        raise ValueError("review_list_timeout_worker_running")
    with host.stopped_instance():
        block, dataset, period, scope, counts = inspect_timeout(host, state, province, attempt)
        fields = {"attempt": attempt, "dataset": dataset, "period": period, "scope": scope,
                  "counts": counts, "commit": commit, "checked_files": checked}
        if list_timeout_threshold_reached(counts):
            if apply and unit["ActiveState"] == "activating" and host.unit() == unit and state.blocked() == block:
                host.systemctl("stop")
            host.emit("timeout_threshold_reached", **fields)
            return 2
        proof = re.fullmatch(r"jlproof_[0-9a-f]{32}\.p[0-9]{4,5}", scope) is not None
        if not proof and not re.fullmatch(r"p[0-9]{4,5}", scope):
            host.emit("timeout_scope_requires_review", **fields)
            return 2
        with closing(Ledger(host.instance / "ledger.sqlite3", read_only=True)) as ledger:
            from pmos.production_jilin_list_retry import predecessor

            if predecessor(ledger.db, attempt) is not None:
                host.emit("in_place_list_retry_requires_review", **fields)
                return 2
            if ledger._table_exists("jilin_day_recollection_attempts") and ledger.db.execute(
                    "SELECT 1 FROM jilin_day_recollection_attempts WHERE attempt_id=?", (attempt,)).fetchone():
                entry = validate_recollection_timeout(ledger, host.instance, province, state, attempt, host.approval,
                                                      require_hold=False)
                fields.update(recollection_source_attempt_id=entry["recollection_source_attempt_id"],
                              next_page=entry["next_page"], verified_prefix_pages=entry["verified_prefix_pages"])
        host.emit("timeout_candidate", **fields)
        if not apply:
            return 0
        if block["reason"] == GUARD_UNKNOWN:
            raise ValueError("review_guard_timeout_requires_explicit_recovery")
        if host.current() != release or host.unit() != unit or state.blocked() != block:
            raise ValueError("review_list_timeout_state_changed")
        if unit["ActiveState"] == "activating":
            host.systemctl("stop")
        hold = {"status": "paused", "reason": LIST_TIMEOUT_HOLD, "at": now_iso(), "attempt_id": attempt,
                "period": period, "approval": host.approval, "block": block}
        with province_owner("jilin", create=False), state.edit_dataset_holds() as holds:
            existing = holds.get(dataset)
            if existing is not None and {**existing, "at": hold["at"]} != hold:
                raise ValueError("review_list_timeout_conflicting_hold")
            if existing is None:
                changes = {dataset: {"before": None, "after": hold}}
                _record_adapting_operation(province, SimpleNamespace(command="hold-dataset-operator", approval=host.approval),
                                           arguments={"datasets": [dataset], "changes": changes, "attempt_id": attempt})
                holds[dataset] = hold
                state.event("dataset_holds_operator_applied", datasets=[dataset], changes=changes, approval=host.approval)
    receipt = host.command(release, "review-attempt", str(attempt), "--decision", LIST_TIMEOUT_DECISION)
    reviewed_dataset, reviewed_period, reviewed_scope, entry, reviewed_block, reviewed_proof = reviewed_timeout(host, state, attempt)
    status_key = "proof_status" if proof else "task_status"
    if (receipt != {"reviewed": entry, status_key: "pending"} or entry.get("timeout_counts") != counts
            or (reviewed_dataset, reviewed_period, reviewed_scope, reviewed_block, reviewed_proof)
            != (dataset, period, scope if proof else "", block, proof)):
        raise ValueError("review_list_timeout_receipt_mismatch")
    return finish_recovery(host, state, release, attempt, checked, commit)


def recover_after_cooldown(host, attempt, fleet_check_log):
    release = host.current()
    require(Path.cwd().resolve() == release, "review_list_timeout_release_mismatch")
    commit = json.loads((release / "RELEASE.json").read_bytes())["commit"]
    checked, _ = verify_release(release, commit, host.link.parent)
    verify_source_branch(release, commit, host.link.parent / ".jilin-source-refs.git", expected_mode="production")
    block = host.state("block")
    unit = host.unit()
    require(unit["MainPID"] == "0", "review_list_timeout_worker_running")
    if unit["ActiveState"] == "activating" and unit["SubState"] == "auto-restart":
        with host.stopped_instance():
            require(host.unit() == unit and host.state("block") == block, "review_list_timeout_state_changed")
            host.systemctl("stop")
    try:
        entry = host.recovery_review(attempt)
    except CutoverError:
        require(fields_match(block, {"reason": UNKNOWN_REQUEST, "category": "unknown", "keepalive_allowed": False}),
                "review_list_timeout_block_mismatch")
        receipt = host.command(release, "review-attempt", str(attempt), "--decision", COOLDOWN_DECISION,
                               "--fleet-check-log", str(fleet_check_log))
        entry = host.recovery_review(attempt)
        require(receipt == {"reviewed": entry, "task_status": "failed"}, "review_list_timeout_receipt_mismatch")
    require("timeout_cooldown" in entry, "review_list_timeout_receipt_mismatch")
    host.emit("timeout_cooldown_isolated", attempt=attempt, checked_files=checked, counts=entry["timeout_counts"],
              cooldown=entry["timeout_cooldown"], approval=host.approval)
    Cutover(host, release, release).recover(attempt)
    return 0


def guard_acknowledged_at(state, entry, approval, *, reason=GUARD_UNKNOWN):
    matches = [event for _, event in _jsonl(state.root / "events.jsonl")
               if fields_match(event, {"phase": "block_acknowledged", "reason": reason, "approval": approval})
               and _event_moment(event) >= _event_moment(entry)]
    require(len(matches) == 1, "review_guard_timeout_ack_mismatch")
    return _event_moment(matches[0]).timestamp()


def require_guard_login(state, entry, approval, log, *, now=None, reason=GUARD_UNKNOWN):
    acked_at = guard_acknowledged_at(state, entry, approval, reason=reason)
    fleet = fleet_check_receipt(log)
    current = time.time() if now is None else now
    require(acked_at <= fleet["started_at"] <= fleet["checked_at"] <= current + 1
            and current - fleet["checked_at"] <= 15 * 60, "review_guard_timeout_login_not_fresh")
    return fleet


def require_guard_cooldown(db, entry, *, now=None):
    cooldown = guard_timeout_cooldown(entry["incomplete_target"], entry["timeout_counts"])
    require(entry.get("guard_timeout_cooldown") == cooldown, "review_list_timeout_receipt_mismatch")
    if cooldown is not None:
        require(cooldown["ready_at"] is not None, "review_timeout_cooldown_hard_limit")
        ensure_no_cooldown_requests(db, cooldown["settled_at"])
        return (time.time() if now is None else now) >= cooldown["ready_at"]
    return True


def recover_guard(host, release, attempt, *, apply, fleet_check_log=None, interrupted_retry=False):
    reason = UNKNOWN_REQUEST if interrupted_retry else GUARD_UNKNOWN
    event_prefix = "interrupted_list_retry" if interrupted_retry else "guard_timeout"
    require(not interrupted_retry or attempt == INTERRUPTED_LIST_RETRY[0], "review_interrupted_list_retry_not_eligible")
    require(Path.cwd().resolve() == release, "review_list_timeout_release_mismatch")
    commit = json.loads((release / "RELEASE.json").read_bytes())["commit"]
    checked, sums_sha256 = verify_release(release, commit, host.link.parent)
    verify_source_branch(release, commit, host.link.parent / ".jilin-source-refs.git", expected_mode="production")
    require(host.command(release, "check").get("ok") is True, "review_list_timeout_check_failed")
    os.environ["PMOS_DATA"] = str(host.data)
    province = Province.load("jilin")
    require(province.policy.response_interval_seconds == 1, "review_list_timeout_release_mismatch")
    state = StateStore(host.instance / "state")
    old, unit, block = host.current(), host.unit(), state.blocked()
    restarting = interrupted_retry and block is not None and (unit["ActiveState"], unit["SubState"]) == (
        "activating", "auto-restart")
    require(unit["MainPID"] == "0" and (restarting or (unit["ActiveState"], unit["SubState"]) in (
        ("inactive", "dead"), ("failed", "failed"))), "service_not_stopped_for_reviewed_recovery")
    with host.ledger() as db:
        require(db.execute("SELECT MAX(id) FROM attempts").fetchone() == (attempt,), "review_guard_timeout_attempt_changed")
    if block is not None:
        require(fleet_check_log is None and block.get("reason") == reason, "review_list_timeout_block_mismatch")
        try:
            entry = host.recovery_review(attempt)
        except CutoverError:
            with host.stopped_instance():
                with closing(Ledger(host.instance / "ledger.sqlite3", read_only=True)) as ledger:
                    expected = _validate_incomplete(ledger, host.instance, province, state, attempt, approval=host.approval)
            host.emit(event_prefix + "_candidate", attempt=attempt, dataset=expected["dataset"], period=expected["period"],
                      next_page=expected["next_page"], saved_pages=len(expected["saved_pages"]),
                      counts=expected["timeout_counts"], commit=commit, checked_files=checked, sums_sha256=sums_sha256)
            if not apply:
                return 0
            require(host.unit() == unit and state.blocked() == block and host.current() == old,
                    "review_list_timeout_state_changed")
            if restarting:
                with host.stopped_instance():
                    require(host.unit() == unit and state.blocked() == block, "review_list_timeout_state_changed")
                    host.systemctl("stop")
                unit = host.unit()
                restarting = False
                require(unit["MainPID"] == "0" and (unit["ActiveState"], unit["SubState"]) in (
                    ("inactive", "dead"), ("failed", "failed")), "service_not_stopped_for_reviewed_recovery")
            if interrupted_retry:
                with host.ledger() as db:
                    ensure_no_cooldown_requests(db, expected["incomplete_target"]["ended_at"])
            receipt = host.command(release, "review-attempt", str(attempt), "--decision", UNKNOWN_DECISION)
            entry = host.recovery_review(attempt)
            require(receipt == {"reviewed": entry, "task_status": "failed"}
                    and all(entry.get(key) == value for key, value in expected.items()), "review_list_timeout_receipt_mismatch")
    else:
        entry = host.recovery_review(attempt)
    require(("interrupted_retry" in entry if interrupted_retry else entry.get("block_reason") == GUARD_UNKNOWN),
            "review_list_timeout_receipt_mismatch")
    require(canonical_sha256(block or state.read("block_history_last")) == entry["block_canonical_sha256"],
            "recovery_block_mismatch")
    if not apply:
        host.emit(event_prefix + "_already_isolated", attempt=attempt, acknowledged=block is None, commit=commit)
        return 0
    with host.stopped_instance():
        require(host.unit() == unit and host.current() == old and state.blocked() == block
                and state.read("page_cursor") is None and not any(host.queue()), "review_list_timeout_state_changed")
        if block is not None:
            require(host.raw_state_sha256("block") == entry["block_sha256"], "recovery_block_mismatch")
            if restarting:
                host.systemctl("stop")
                unit = host.unit()
                require(unit["MainPID"] == "0" and (unit["ActiveState"], unit["SubState"]) == (
                    "inactive", "dead"), "service_not_stopped_for_reviewed_recovery")
            with host.ledger() as db:
                if interrupted_retry:
                    ensure_no_cooldown_requests(db, entry["incomplete_target"]["ended_at"])
                    cooldown_ready = True
                else:
                    cooldown_ready = require_guard_cooldown(db, entry)
            if old != release:
                host.switch(old, release)
            require(host.command(release, "pause").get("paused") is True, "pause_not_set")
            if not cooldown_ready:
                host.emit("guard_timeout_cooling", attempt=attempt, commit=commit, counts=entry["timeout_counts"],
                          cooldown=entry["guard_timeout_cooldown"], approval=host.approval)
                return 0
            require(host.command(release, "ack", reason).get("cleared") == block, "recovery_ack_mismatch")
            host.emit(event_prefix + "_acknowledged", attempt=attempt, commit=commit, checked_files=checked,
                      counts=entry["timeout_counts"], approval=host.approval)
            return 0
        require(old == release and (state.control() or {}).get("paused") is True, "review_list_timeout_state_changed")
        with host.ledger() as db:
            if interrupted_retry:
                ensure_no_cooldown_requests(db, entry["incomplete_target"]["ended_at"])
            else:
                require(require_guard_cooldown(db, entry), "review_timeout_cooldown_active")
        fleet = require_guard_login(state, entry, host.approval, fleet_check_log, reason=reason)
        require(collecting(host.command(release, "resume")), "review_list_timeout_resume_failed")
    started = Cutover(host, release, release).start(release)
    host.emit(event_prefix + "_recovered", attempt=attempt, dataset=entry["dataset"], period=entry["period"],
              saved_pages=len(entry["saved_pages"]), counts=entry["timeout_counts"], commit=commit,
              checked_files=checked, fleet=fleet, pid=started["MainPID"], approval=host.approval)
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--attempt", type=int, required=True)
    parser.add_argument("--approval", required=True)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--recollection", type=int)
    parser.add_argument("--page", type=int)
    parser.add_argument("--fleet-check-log", type=Path)
    incident = parser.add_mutually_exclusive_group()
    incident.add_argument("--guard-release", type=Path)
    incident.add_argument("--interrupted-retry-release", type=Path)
    arguments = parser.parse_args()
    if not 0 < arguments.attempt < 2**63 or arguments.approval != PAGE_VIEW_APPROVAL:
        parser.error("the exact attempt and standing approval are required")
    if (arguments.recollection is None) != (arguments.page is None):
        parser.error("recollection and page must be supplied together")
    if ((arguments.fleet_check_log is not None and not arguments.apply)
            or arguments.recollection is not None and any((arguments.fleet_check_log, arguments.guard_release,
                                                           arguments.interrupted_retry_release))):
        parser.error("cooldown recovery requires --apply and the exact stopped continuation attempt")
    os.umask(0o077)
    host = Host(Path.home() / "pmos-releases", Path.home() / "pmos-data/jilin-prod", arguments.approval)
    try:
        with host.lock():
            if arguments.interrupted_retry_release is not None:
                return recover_guard(host, arguments.interrupted_retry_release.absolute(), arguments.attempt,
                                     apply=arguments.apply, fleet_check_log=arguments.fleet_check_log, interrupted_retry=True)
            if arguments.guard_release is not None:
                return recover_guard(host, arguments.guard_release.absolute(), arguments.attempt, apply=arguments.apply,
                                     fleet_check_log=arguments.fleet_check_log)
            if arguments.fleet_check_log is not None:
                return recover_after_cooldown(host, arguments.attempt, arguments.fleet_check_log.absolute())
            if arguments.recollection is not None:
                with host.ledger() as db:
                    reservation = db.execute("SELECT source_attempt_id,page FROM jilin_day_recollection_attempts "
                                             "WHERE attempt_id=?", (arguments.attempt,)).fetchone()
                if reservation != (arguments.recollection, arguments.page):
                    raise ValueError("review_recollection_timeout_mismatch")
            return recover(host, arguments.attempt, apply=arguments.apply)
    except (OSError, ValueError, CutoverError) as error:
        reason = str(error)
        host.emit("timeout_recovery_stopped", attempt=arguments.attempt,
                  reason=reason if re.fullmatch(r"[a-z][a-z0-9_:]{0,120}", reason) else type(error).__name__)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
