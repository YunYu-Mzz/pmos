"""Queue a batch of isolated Jilin days, up to five at a time.

Run on the production host with ``python -m tools.jilin_daily_recollect`` to
preview. ``--apply`` uses the normal worker boundary and official reviews.
Explicitly approved reopens share the cap and are queued in batch windows only.
"""

from __future__ import annotations

import argparse
from datetime import date, datetime
import os
from pathlib import Path
import re
import signal

from pmos.periods import CHINA, today
from pmos.production_jilin_recollect import REOPEN, REFUNDED_NETWORK_FAILURES, ZERO_TOTAL_FAILURE, ZERO_TOTAL_ISOLATED
from pmos.production_jilin_review import RATE_LIMIT_REQUEST, REOPEN_ISOLATIONS, RESUME_RATE_LIMIT_PAGE
from tools.jilin_planned_cutover import (
    Cutover, CutoverError, Host, PAGE_VIEW_APPROVAL, UNIT, UNKNOWN_GUARD, UNKNOWN_ISOLATION, UNSENT_REVIEW_REASONS, _failure,
    _interrupted, collecting, has_table, positive, require, reviewed_unknown, worker,
)


ISOLATIONS = {"isolated:" + reason: reason for reason in UNSENT_REVIEW_REASONS}
CANDIDATE_SCOPE = re.compile(r"p[0-9]{4,5}\Z")
FRESH_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\Z")
MAX_DAYS_PER_BATCH = 5
APPROVED_REOPENS = {51767: ("JL254", "2026-07-26", ""), 51659: ("JL254", "2026-07-27", "")}


def is_day(value):
    if not FRESH_DAY.fullmatch(value):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def reviewed_rate_limit_candidate(db, dataset, period, slot, identity, attempt, started):
    if not has_table(db, "jilin_attempt_reviews"):
        return (None, None, None)
    rows = db.execute(
        "SELECT a.id,p.run,p.sequence FROM attempts a JOIN attempt_identities i ON i.attempt_id=a.id "
        "JOIN released_attempts r ON r.attempt_id=a.id JOIN jilin_attempt_reviews j ON j.attempt_id=a.id "
        "JOIN production_requests p ON p.attempt_id=a.id "
        "WHERE (a.dataset,a.period,a.scope,i.identity_key)=(?,?,?,?) AND a.id<? AND a.kind='collect' "
        "AND a.outcome='failed' AND a.reason=? AND a.http_status IS NULL AND a.business_status IS NULL "
        "AND r.released_at BETWEEN a.finished_at AND ? AND r.approval=? AND j.approval=r.approval "
        "AND p.outcome='stopped' AND p.charged=1 AND p.http_status=200 AND p.reason=a.reason "
        "AND p.started_at>=a.started_at AND p.ended_at BETWEEN p.started_at AND a.finished_at "
        "AND json_extract(j.entry_json,'$.decision')=? AND json_extract(j.entry_json,'$.reason')=a.reason "
        "AND json_extract(j.entry_json,'$.no_original')=1 "
        "AND (json_extract(j.entry_json,'$.attempt'),json_extract(j.entry_json,'$.dataset'), "
        "json_extract(j.entry_json,'$.period'),json_extract(j.entry_json,'$.scope'), "
        "json_extract(j.entry_json,'$.attempt_scope'),json_extract(j.entry_json,'$.identity_key'), "
        "json_extract(j.entry_json,'$.page'),json_extract(j.entry_json,'$.verified_prefix_pages')) "
        "=(a.id,a.dataset,a.period,'',a.scope,i.identity_key,?,?) "
        "AND (json_extract(j.entry_json,'$.target.run'),json_extract(j.entry_json,'$.target.sequence'), "
        "json_extract(j.entry_json,'$.target.method'),json_extract(j.entry_json,'$.target.path'), "
        "json_extract(j.entry_json,'$.target.started_at'),json_extract(j.entry_json,'$.target.ended_at')) "
        "=(p.run,p.sequence,p.method,p.path,p.started_at,p.ended_at) LIMIT 2",
        (dataset, period, slot, identity, attempt, RATE_LIMIT_REQUEST, started, PAGE_VIEW_APPROVAL,
         RESUME_RATE_LIMIT_PAGE, int(slot[1:]), int(slot[1:]) - 1),
    ).fetchall()
    return rows[0] if len(rows) == 1 else (None, None, None)


def reopen_candidates(db, held, closed_before):
    if not has_table(db, "jilin_day_recollections"):
        return []
    selected = []
    for source, key in APPROVED_REOPENS.items():
        dataset, period, _ = key
        if dataset in held or period >= closed_before:
            continue
        row = db.execute(
            "SELECT t.reason FROM tasks t JOIN jilin_day_recollections r USING(dataset,period,scope) "
            "WHERE r.source_attempt_id=? AND (r.dataset,r.period,r.scope)=(?,?,?) AND r.finished_at IS NOT NULL "
            "AND r.status='isolated' AND t.status='failed' AND t.artifact_sha256 IS NULL "
            "AND t.dataset NOT IN (SELECT dataset FROM retired_scope)", (source, *key)).fetchone()
        if row is not None and row[0] in REOPEN_ISOLATIONS:
            selected.append((source, (key, row[0])))
    return selected


def reopen_window_open(moment):
    local = moment.astimezone(CHINA)
    return local.hour in (3, 9, 15, 21) and 15 <= local.minute < 45


def plan(db, held, limit, *, include_reopens=True):
    """Return attempt IDs and coordinates for later official evidence checks."""
    require(limit > 0, "invalid_daily_recollection_limit")
    limit = min(limit, MAX_DAYS_PER_BATCH)
    prior_plans = set(db.execute("SELECT dataset,period,scope FROM jilin_day_recollections")) if has_table(
        db, "jilin_day_recollections") else set()
    closed_before = today().isoformat()
    tasks = db.execute(
        "SELECT dataset,period,scope,reason FROM tasks WHERE status='failed' AND artifact_sha256 IS NULL "
        "AND scope='' AND reason IN (?,?,?,?) AND dataset NOT IN (SELECT dataset FROM retired_scope) "
        "ORDER BY updated_at,dataset,period", (*sorted(ISOLATIONS), UNKNOWN_ISOLATION, ZERO_TOTAL_ISOLATED),
    )
    selected = reopen_candidates(db, held, closed_before)[:limit] if include_reopens else []
    for dataset, period, scope, isolation in tasks:
        if len(selected) == limit:
            break
        key = (dataset, period, scope)
        if key in prior_plans or dataset in held or not is_day(period):
            continue
        # A new attempt on this day supersedes its isolation source. Never
        # fall back to an older not_sent entry after any newer outcome.
        row = db.execute(
            "SELECT a.id,a.kind,a.scope,a.outcome,a.reason,a.started_at,a.finished_at,a.http_status,a.business_status,"
            "i.identity_key,r.attempt_id FROM attempts a LEFT JOIN attempt_identities i ON i.attempt_id=a.id "
            "LEFT JOIN released_attempts r ON r.attempt_id=a.id WHERE a.kind IN ('collect','sample') "
            "AND (a.dataset,a.period)=(?,?) ORDER BY a.id DESC LIMIT 1",
            (dataset, period),
        ).fetchone()
        if row is None:
            continue
        attempt, kind, slot, outcome, reason, started, finished, http, business, identity, released = row
        if isolation == ZERO_TOTAL_ISOLATED:
            if (period >= closed_before or kind != "collect" or not CANDIDATE_SCOPE.fullmatch(slot)
                    or int(slot[1:]) < 2 or (outcome, reason, http, business, released) !=
                    ("failed", ZERO_TOTAL_FAILURE, 200, None, None) or not identity or finished is None
                    or started > finished or not has_table(db, "jilin_attempt_reviews")):
                continue
            receipt = db.execute(
                "SELECT 1 FROM jilin_attempt_reviews WHERE attempt_id=? AND trim(approval)<>'' "
                "AND json_extract(entry_json,'$.decision')='isolate-incomplete-day' "
                "AND json_extract(entry_json,'$.reason')=? AND json_extract(entry_json,'$.identity_key')=? "
                "AND json_extract(entry_json,'$.quarantined_zero_total.total')=0",
                (attempt, isolation, identity),
            ).fetchone()
            if receipt is None:
                continue
            selected.append((attempt, (key, isolation)))
            if len(selected) == limit:
                break
            continue
        if isolation == UNKNOWN_ISOLATION:
            # The existing command requires an explicit, matching single-
            # attempt isolation receipt for an incomplete HTTP 200 response.
            # Automatic discovery cannot create or substitute this receipt.
            try:
                reviewed_key, isolated, _, _, _ = reviewed_unknown(db, attempt)
            except CutoverError as error:
                if str(error) != UNKNOWN_GUARD:
                    raise
                continue
            if (reviewed_key, isolated) != (key, True):
                continue
            selected.append((attempt, (key, isolation)))
            if len(selected) == limit:
                break
            continue
        if (kind != "collect" or not CANDIDATE_SCOPE.fullmatch(slot) or int(slot[1:]) < 2
                or slot != f"p{int(slot[1:]):04d}"
                or (outcome, reason, http, business, released) != ("not_sent", ISOLATIONS[isolation], None, None, None)
                or not identity or finished is None or started > finished):
            continue
        predecessor = reviewed_rate_limit_candidate(db, dataset, period, slot, identity, attempt, started)
        if db.execute(
            "SELECT 1 FROM attempts a LEFT JOIN attempt_identities i ON a.id=i.attempt_id "
            "WHERE a.kind IN ('collect','sample') AND a.id<>? AND a.id IS NOT ? AND (i.identity_key=? OR "
            "(a.dataset,a.period,a.scope)=(?,?,?)) AND (a.outcome<>'not_sent' OR a.finished_at IS NULL OR "
            "a.http_status IS NOT NULL OR a.business_status IS NOT NULL) LIMIT 1",
            (attempt, predecessor[0], identity, dataset, period, slot),
        ).fetchone() or db.execute("SELECT 1 FROM legacy_records WHERE identity_key=? AND consumed=1 LIMIT 1",
                                  (identity,)).fetchone():
            continue
        if db.execute(
            "SELECT 1 FROM production_requests p JOIN attempts a ON p.attempt_id=a.id "
            "WHERE (a.dataset,a.period)=(?,?) AND p.outcome IN ('pending','unknown') LIMIT 1",
            (dataset, period),
        ).fetchone():
            continue
        network_reasons = ",".join("?" for _ in REFUNDED_NETWORK_FAILURES)
        if db.execute(
            "SELECT 1 FROM production_requests p JOIN attempts a ON p.attempt_id=a.id "
            "LEFT JOIN attempt_identities i ON a.id=i.attempt_id "
            "WHERE a.kind IN ('collect','sample') AND (i.identity_key=? OR (a.dataset,a.period,a.scope)=(?,?,?)) "
            "AND (a.id,p.run,p.sequence) IS NOT (?,?,?) "
            "AND NOT COALESCE(p.started_at>=a.started_at AND p.ended_at BETWEEN p.started_at AND a.finished_at "
            "AND ((p.outcome='not_sent' AND p.charged=0 AND p.http_status IS NULL) OR "
            "(p.outcome='finished' AND p.charged=1 AND p.http_status=200 AND p.reason IS NULL) OR "
            "(a.id<? AND a.reason='production_site_unavailable' AND a.finished_at<=? AND p.outcome='unavailable' "
            "AND p.charged=0 AND p.http_status IS NULL AND p.reason IN (" + network_reasons + "))),0) LIMIT 1",
            (identity, dataset, period, slot, *predecessor, attempt, started, *REFUNDED_NETWORK_FAILURES),
        ).fetchone():
            continue
        selected.append((attempt, (key, isolation)))
        if len(selected) == limit:
            break
    return selected


def planned(host, limit, *, include_reopens=True):
    with host.ledger() as db:
        return plan(db, host.state("dataset_holds", {}), limit, include_reopens=include_reopens)


def describe(selected):
    return [{"attempt": attempt, "dataset": key[0], "period": key[1], "scope": key[2], "reason": reason,
             **({"decision": REOPEN} if APPROVED_REOPENS.get(attempt) == key else {})}
            for attempt, (key, reason) in selected]


class DailyRecollection(Cutover):
    def run(self, selected, wait_seconds):
        self.unblocked()
        require(self.active_filter_trial() is None, "filter_proof_in_progress")
        require(0 < len(selected) <= MAX_DAYS_PER_BATCH, "invalid_daily_recollection_limit")
        require(len({key for _, (key, _) in selected}) == len(selected), "duplicate_recollection_day")
        self.worker = worker(self.running(release=self.old))
        self.host.queue()
        require(collecting(self.host.state("control")), "collection_control_changed")
        self.host.emit("daily_recollect_waiting_for_period_end", selected=describe(selected), pid=self.worker[0])
        try:
            self.phase = "waiting_for_period_end"
            self.wait_period_boundary(wait_seconds)
            self.phase = "stopping_worker"
            self.drain()
        except (Exception, KeyboardInterrupt):
            if self.paused is not None:
                self.undo_pause()
            raise

        self.phase = "reviewing_recollect_days"
        approved, rejected = [], []
        for candidate in selected:
            counts = self.host.counts()
            try:
                source, (key, _) = candidate
                self.review([candidate], reopen=APPROVED_REOPENS.get(source) == key)
            except CutoverError as error:
                # Ordinary evidence rejections precede the official review's
                # ledger transaction. An ambiguous or partial write leaves
                # the unit stopped for a human to inspect.
                reason = str(error)
                if (not re.fullmatch(r"pmos_review-attempt_failed:(?:review_[a-z0-9_]+|dataset_outside_handoff_scope)", reason)
                        or self.host.counts() != counts):
                    raise
                self.require_stopped_clean(inactive=True)
                rejected.append(candidate)
                self.host.emit("daily_recollect_evidence_refused", selected=describe([candidate]), reason=reason)
            else:
                approved.append(candidate)
        self.phase = "starting_worker"
        self.require_stopped_clean(inactive=True)
        require(self.host.current() == self.old, "current_release_changed")
        require(collecting(self.host.command(self.old, "resume")), "resume_after_recollection_review_failed")
        unit = self.start(self.old)
        self.host.emit("daily_recollect_queued", selected=describe(approved), refused=describe(rejected), unit=UNIT,
                       pid=unit["MainPID"])
        return not rejected


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="queue the batch for the existing production worker")
    parser.add_argument("--limit", type=positive, default=MAX_DAYS_PER_BATCH,
                        help=f"maximum days queued per run (capped at {MAX_DAYS_PER_BATCH})")
    parser.add_argument("--wait-seconds", type=positive, default=3600, help="maximum wait for the running day to finish")
    parser.add_argument("--approval", default="")
    args = parser.parse_args()
    if args.apply and not args.approval.strip():
        parser.error("--apply requires --approval")

    os.umask(0o077)
    signal.signal(signal.SIGTERM, _interrupted)
    signal.signal(signal.SIGHUP, _interrupted)
    host = Host(Path.home() / "pmos-releases", Path.home() / "pmos-data" / "jilin-prod", args.approval)
    batch = None
    try:
        if not args.apply:
            host.emit("daily_recollect_plan", selected=describe(planned(host, args.limit)))
            return 0
        with host.lock():
            selected = planned(host, args.limit, include_reopens=reopen_window_open(datetime.now(CHINA)))
            if not selected:
                host.emit("daily_recollect_no_eligible_days")
                return 0
            release = host.current()
            batch = DailyRecollection(host, release, release)
            return 0 if batch.run(selected, args.wait_seconds) else 1
    except (Exception, KeyboardInterrupt) as error:
        host.emit("daily_recollect_stopped", phase=batch.phase if batch else "preflight", reason=_failure(error))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
