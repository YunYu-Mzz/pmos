"""The province worker: one serialized request at a time, durable accounting.

Each ``tick`` decides exactly one thing:

1. a visible logout notice  -> block (auth), stop all requests
2. a block awaiting review   -> hold; keep the login alive only if the fault
                                allows it (faults.decide), first failure ends it
3. an unsettled attempt      -> block; a human settles it (``pmos ack``)
4. collection off / paused / complete / waiting for spacing
                              -> session keeping (renewing request when the
                                 site would otherwise count us idle)
5. otherwise                 -> collect the next pending task

The engine is transport-agnostic: ``transport.send(request) -> Response`` and
``check_session() -> Fault | None`` are injected (browser in production, fakes
in tests). Adaptation commands (``pmos <id> sample``) are queued in state and
run by the same worker, so they share its pacing and its browser connection.
"""
from __future__ import annotations

import asyncio
import fcntl
import inspect
import os
import time
from dataclasses import dataclass
from pathlib import Path

from .archive import Archive
from .contracts import TaskIdentity
from .faults import Decision, Fault, decide
from .ledger import BUDGET_KINDS, Ledger, validate_ledger_path
from .pacing import DAY, wait_seconds
from .periods import last_day, today
from .province import Province
from .spec import DatasetSpec
from .state import StateStore
from .validate import Outcome, Response, evaluate

PROBE_RESPONSE = {"kind": "json", "empty_when_no_data": False}
# Local faults that describe the worker or province, never one item.
# Network timeouts in a row after which the province stops even when items are isolated.
NETWORK_STREAK = 3
# A failing answer up to this size is kept in quarantine for review.
QUARANTINE_MAX_BYTES = 4 * 1024 * 1024
GLOBAL_LOCAL_FAULTS = frozenset({
    "spacing_not_elapsed", "stop_all_requested", "handoff_request_budget_exhausted", "province_blocked",
    "unsettled_attempt", "legacy_shadow_requires_owner_handoff", "dataset_outside_handoff_scope",
    "request_template_missing", "request_template_stale", "report_frame_missing", "internal_error",
    "business_identity_context_mismatch"})
# This many isolated failures in a row in one dataset pause that dataset: the
# fault is then the dataset's, and each further item would only be consumed.
ISOLATION_STREAK = 3
# Likewise for HTTP 200 + 40302 denials (production records them and goes on;
# 2026-10-31 one date's sections were denied one after another).
DENIAL_STREAK = 5
# Shanxi 2026-10-31 22:03: one disclosure page query after another answered
# HTTP 200 + 40302 while the same service's exports kept working. The queries'
# permission had lapsed (entering 信息披露 from the portal restores it); it
# was no denial. 40302 on queries of this many datasets in a row, with no
# answered query of the service in between, is that lapse: the items stay
# pending, the service's queries wait, its exports go on, and PMOS enters the
# report from the portal menu and verifies with one query.
QUERY_LAPSE_DATASETS = 2
QUERY_TRANSPORTS = ("component", "native")
QUERY_LAPSE_RECOVERIES_PER_HOUR = 3
LAPSE_RULE = ("用户原话：等它改完自动化再恢复（2026-10-31）：同一服务的查询在两个数据集上连续 HTTP 200 + 40302 "
              "视为查询权限失效，不记为拒绝；自动从门户菜单重新进入该报表，用一个查询验证")
# Memory upkeep runs in waits of a second or more, and at least this often: at
# a 1 s pace (user, 2026-10-31) no wait between requests reaches a second.
UPKEEP_EVERY_SECONDS = 30
UNPUBLISHED_RULE = ("用户原话：近 7 天的 40302 第二天再试（2026-10-31）：窗口内的 HTTP 200 + 40302 视为尚未发布，"
                    "第二天再试一次，超出窗口才算拒绝")


def store_document(archive: Archive, spec: DatasetSpec, item: dict, result: "Result", **receipt) -> list[dict]:
    """Archive a downloaded document (or each part of an article) with its listing metadata."""
    response, outcome = result.response, result.outcome
    pieces = list(zip(response.parts, outcome.detail["parts"])) if response.parts else [(response, outcome)]
    meta = {"record_id": item["record_id"], "title": item["title"], "published": item.get("published"),
            "period_basis": item["period_basis"], "attachment_id": item["attachment"]["id"], **receipt}
    records = []
    for index, (part, part_outcome) in enumerate(pieces, 1):
        scope = f"{item['scope']}.{index:02d}" if response.parts else item["scope"]
        records.append(archive.store(
            spec.id, item["period"], part.body, part_outcome.extension, scope=scope, http_status=part.status,
            attachment_name=part.name or item["attachment"]["name"], **meta,
            **({"container": part_outcome.detail} if part_outcome.detail else {})))
    return records


def enqueue(state: StateStore, command: dict) -> str:
    """Queue an adaptation command for the running worker (CLI side)."""
    import uuid
    command = {**command, "id": uuid.uuid4().hex[:12]}
    state.write("commands", state.read("commands", []) + [command])
    return command["id"]


@dataclass
class Result:
    outcome: Outcome
    response: Response
    record: dict | None = None
    parsed: object | None = None


class WorkerLockConflict(RuntimeError):
    """Raised when another process already holds ``<instance>/state/.worker.lock``."""


def acquire_worker_lock(instance: Path | str) -> int:
    """Acquire an exclusive non-blocking flock on ``<instance>/state/.worker.lock``."""
    state_dir = Path(instance) / "state"
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor = os.open(state_dir / ".worker.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(descriptor)
        raise WorkerLockConflict("another worker owns this province instance") from None
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def legacy_consumed_states(ledger: Ledger, identity: TaskIdentity) -> list[str]:
    """Legacy tombstone states consuming ``identity`` (empty if unconsumed)."""
    states = ledger.legacy_states(identity.key)
    if not states and identity.file_key and ledger.legacy_file_tombstone(identity.file_key):
        states = ["file_tombstone"]
    return states


class Engine:
    def __init__(self, province: Province, transport, check_session=None, *, instance=None,
                 clock=time.time, decode_response=None, account_alias="offline-default",
                 lock_fd: int | None = None):
        if lock_fd is not None and (type(lock_fd) is not int or lock_fd < 0):
            raise ValueError("invalid_lock_fd")
        self.province = province
        self.policy = province.policy
        self.transport = transport
        self.check_session = check_session
        # Optional memory admission (pmos.memory.Admission): () -> {"allowed", "reasons"}.
        self.admission = None
        self._held_block = None
        self._network_streak = 0  # timeouts in a row; any answered request resets it
        self._app_cache = None
        self.clock = clock
        self.decode_response = decode_response
        self.account_alias = account_alias
        self.instance = instance or province.instance()
        validate_ledger_path(self.instance / "ledger.sqlite3")
        self.state = StateStore(self.instance / "state")
        self.ledger = Ledger(self.instance / "ledger.sqlite3", clock)
        self.archive = Archive(self.instance / "original", province.id)
        self.samples = Archive(self.instance / "samples", province.id)
        self.responses = Archive(self.instance / "responses", province.id)
        self.quarantine = Archive(self.instance / "quarantine", province.id)
        self.serial = asyncio.Lock()
        self._lock_fd: int | None = lock_fd
        self._seeded_on = None

    # -- process ownership ------------------------------------------------
    def acquire(self) -> None:
        """One worker per province instance, across processes."""
        if self._lock_fd is not None:
            return
        self._lock_fd = acquire_worker_lock(self.instance)

    def release(self) -> None:
        try:
            self.ledger.close()
        finally:
            if self._lock_fd is not None:
                os.close(self._lock_fd)
                self._lock_fd = None

    # -- one request ------------------------------------------------------
    def spacing_wait(self, kind: str, lane: str | None = None) -> float:
        charged = kind in BUDGET_KINDS
        starts = self.ledger.budget_starts(self.clock() - DAY) if charged else None
        return wait_seconds(self.policy, self.clock(), self.ledger.last_response_end(), starts, charged=charged,
                            lane=lane)

    async def request(self, kind: str, request: dict, response_spec: dict, *,
                      dataset: str | None = None, period: str | None = None, scope: str = "", identity=None,
                      lane: str | None = None) -> Result:
        """Send one request if spacing allows; the attempt is durable before sending."""
        async with self.serial:
            if kind == "watch":
                from .publication_watch import assert_grant
                assert_grant(self, dataset, period, scope)
            blocker = self.ledger.dispatch_blocker()
            if blocker == "legacy_shadow_requires_owner_handoff":
                # Offline compatibility imports never authorize ownership or
                # dispatch, including keepalive and a newly invented identity.
                raise Fault(blocker, "unknown")
            if blocker:
                raise Fault(blocker, "local")
            if self.state.control().get("stop_all"):
                raise Fault("stop_all_requested", "local")
            handoff = self.ledger.handoff()
            if handoff and kind in BUDGET_KINDS and dataset not in handoff["scope"]:
                raise Fault("dataset_outside_handoff_scope", "local")
            if identity is not None:
                if (identity.province != self.province.id or identity.dataset != dataset
                        or identity.account_alias != self.account_alias):
                    raise Fault("business_identity_context_mismatch", "local")
                if kind in ("collect", "sample") and self.ledger.consumed_identity(identity.key):
                    raise Fault("consumed_identity_requires_review", "unknown")
                if kind in ("collect", "sample") and identity.file_key and self.ledger.consumed_file(identity.file_key):
                    raise Fault("consumed_file_requires_review", "unknown")
            block = self.state.blocked()
            if block and (kind not in ("keepalive", "probe") or not block.get("keepalive_allowed")):
                raise Fault("province_blocked", "local")
            if self.ledger.unsettled():
                raise Fault("unsettled_attempt", "local")
            if self.policy.extra.get('preserve_failed_requests') and dataset is not None and period is not None:
                bad = self.ledger.db.execute(
                    "SELECT 1 FROM attempts WHERE dataset=? AND period=? AND scope=? AND outcome IN ('failed','unknown','pending') LIMIT 1",
                    (dataset, period, scope)).fetchone()
                if bad:
                    raise Fault('previous_failure_preserved', 'local', unsent=True)
            if kind in ("collect", "sample") and dataset is not None and period is not None:
                if self.ledger.consumed(dataset, period, scope):
                    raise Fault("consumed_identity_requires_review", "unknown")
            if self.spacing_wait(kind, lane) > 0:
                raise Fault("spacing_not_elapsed", "local")
            if request.get("transport") == "fetch" and not self._ready(request):
                # Proven local, before durable dispatch. Never create a fake
                # sent attempt for the historical missing-template failure.
                raise Fault("request_template_missing", "local")
            preflight = getattr(self.transport, "preflight", None)
            if preflight is not None and request.get("transport") in ("component", "native"):
                try:
                    await preflight(request)
                except Fault as fault:
                    if fault.category not in ("local", "network"):
                        raise
                    # Not sent, nothing consumed: the dataset waits for review.
                    raise Fault("preflight_deferred:" + fault.code, "local") from None
                request = {**request, "_preflighted": True}
            attempt = self.ledger.begin(kind, dataset, period, scope, identity=identity, watch_authorized=(kind == "watch"))
            try:
                response = await self.transport.send({"timeout": self.policy.request_timeout_seconds, **request})
            except Fault as fault:
                if fault.unsent:
                    # The request gate proves nothing got out: the identity
                    # stays unconsumed, like a deferred preflight.
                    self.ledger.not_sent(attempt, fault.code)
                else:
                    self.ledger.finish(attempt, "unknown" if fault.category == "network" else "failed",
                                       reason=fault.code)
                raise
            except Exception:
                self.ledger.finish(attempt, "unknown", reason="transport_exception")
                raise Fault("transport_exception", "network") from None
            try:
                outcome = evaluate(response_spec, response)
                parsed = self.decode_response(response.body) if self.decode_response else None
            except Fault as fault:
                # Keep what the site answered for review, whatever the category
                # (a non-JSON page of a large listing was otherwise lost: Shanxi
                # node prices 2026-11-01, json_expected on random pages).
                if response.body and (fault.category == "site_data" or len(response.body) <= QUARANTINE_MAX_BYTES):
                    self.quarantine.store(dataset or "response", period or "undated", response.body,
                                          ".bin", scope=f"attempt_{attempt}", reason=fault.code)
                self.ledger.finish(attempt, "failed", http_status=response.status,
                                   business_status=fault.business_status, reason=fault.code)
                raise
            if kind in BUDGET_KINDS and response.body:
                # A crash before task confirmation can be reviewed offline.
                self.responses.store(dataset or "response", period or "undated", response.body,
                                     outcome.extension if outcome.extension != ".parts" else ".bin",
                                     scope=f"attempt_{attempt}", outcome=outcome.result)
            elif kind in BUDGET_KINDS and response.parts:
                for number, (part, part_outcome) in enumerate(zip(response.parts, outcome.detail["parts"]), 1):
                    self.responses.store(dataset or "response", period or "undated", part.body,
                                         part_outcome.extension, scope=f"attempt_{attempt}.{number}")
            self._network_streak = 0
            self.ledger.finish(attempt, "empty" if outcome.result == "empty" else "success",
                               http_status=response.status, business_status=outcome.business_status)
            if response.operation:
                # Every request the page made during the call, as the gate decided it.
                self.state.event("operation", attempt=attempt, dataset=dataset, **{
                    k: v for k, v in response.operation.items() if k != "blocked_paths"},
                    **({"blocked_paths": ",".join(response.operation["blocked_paths"])}
                       if response.operation.get("blocked_paths") else {}))
            return Result(outcome, response, parsed=parsed)

    # -- collection -------------------------------------------------------
    def collection_specs(self) -> list[DatasetSpec]:
        """What may be collected: the handoff scope after a cutover, else enabled specs."""
        handoff = self.ledger.handoff()
        if handoff is None:
            return self.province.enabled()
        specs = self.province.datasets()
        order = {name: index for index, name in enumerate(handoff["scope"])}
        # The receipt is the authorization; a sampled spec (proven by the legacy
        # owner's own completed rows) may be in it, a candidate or denied one not.
        return sorted((specs[name] for name in handoff["scope"]
                       if name in specs and specs[name].status in ("sampled", "verified", "enabled")),
                      key=lambda s: order[s.id])

    def seed(self) -> None:
        if self.ledger.dispatch_blocker() == "legacy_shadow_requires_owner_handoff":
            raise Fault("legacy_shadow_requires_owner_handoff", "unknown")
        day = today()
        if self._seeded_on == day:
            return
        # Items deferred as not yet published get their one try of the day.
        if not self.policy.extra.get('preserve_failed_requests'):
            self.ledger.reopen_deferred(time.mktime(day.timetuple()))
        else:
            # Only an unsent, incomplete calendar period may be reopened.
            self.ledger.db.execute(
                "UPDATE tasks SET status='pending',updated_at=? WHERE status='deferred' AND reason='period_not_complete' "
                "AND NOT EXISTS (SELECT 1 FROM attempts a WHERE a.dataset=tasks.dataset AND a.period=tasks.period "
                "AND a.scope=tasks.scope AND a.outcome IN ('failed','unknown','pending'))", (self.clock(),))
        handoff = self.ledger.handoff()
        if handoff is None:
            for spec in self.collection_specs():
                due = spec.periods_to_collect(on=day)
                for key, _ in spec.scope_items():
                    self.ledger.seed(spec.id, due, key)
            self._seeded_on = day
            return
        # After a handoff only the seeded datasets grow (legacy_pending_only:
        # those an approved scope extension names); the legacy queue's pending
        # tasks were seeded at handoff.
        seeded = set(handoff["seeded"])
        # Extensions of a legacy_pending_only handoff skip what the legacy owner
        # completed; a spec_periods handoff seeds every period and lets each
        # task record its legacy_consumed skip.
        extension = handoff["seeding"] == "legacy_pending_only"
        legacy = self.ledger.legacy_periods() if seeded and extension else {}
        for spec in self.collection_specs():
            if spec.id not in seeded:
                continue
            if spec.period["kind"] == "snapshot" and self.ledger.has_tasks(spec.id):
                continue  # a registry snapshot is taken once, not every day
            done = legacy.get(spec.id, {})
            strict = bool(spec.source.get("skip_legacy_periods"))
            # A period the legacy owner completed (in any operation: its export
            # covers a native query's day too) is not seeded again; one with
            # unconsumed legacy rows is, and its consumed pages are skipped.
            # ``skip_legacy_periods`` (a changed page size): any legacy record skips it.
            due = [p for p in spec.periods_to_collect(on=day)
                   if p not in done or not (strict or (done[p][0] and not done[p][1]))]
            for key, _ in spec.scope_items():
                self.ledger.seed(spec.id, due, key)
        self._seeded_on = day

    def _cursor_task(self, enabled: list[DatasetSpec]):
        """A paginated task in progress keeps priority until its last page."""
        cursor = self.state.read("page_cursor")
        if not cursor or cursor["dataset"] not in {s.id for s in enabled}:
            return None
        row = self.ledger.task(cursor["dataset"], cursor["period"], cursor["scope"])
        if row is None or row["status"] != "pending":
            self.state.remove("page_cursor")
            return None
        return row

    def _next_sendable(self, enabled: list[DatasetSpec]):
        """(task, missing templates): the first pending task that can be sent now."""
        cursor = self._cursor_task(enabled)
        if cursor is not None:
            return cursor, set()
        missing = set()
        for spec in enabled:
            task = self.ledger.next_task([spec.id])
            if self.policy.extra.get('preserve_failed_requests'):
                task = self.ledger.db.execute(
                    "SELECT * FROM tasks t WHERE dataset=? AND status='pending' AND NOT EXISTS "
                    "(SELECT 1 FROM attempts a WHERE a.dataset=t.dataset AND a.period=t.period AND a.scope=t.scope "
                    "AND a.outcome IN ('failed','unknown','pending')) ORDER BY period DESC,scope LIMIT 1", (spec.id,)).fetchone()
            if task is None:
                continue
            if spec.request["transport"] == "fetch" and not task["scope"].startswith("f"):
                built = spec.build(task["period"], spec.scope_values(task["scope"]))
                if self._sendable(built) is None:
                    missing.add(built.get("template", built["path"]))
                    continue
            return task, missing
        return None, missing

    def dataset_holds(self) -> dict:
        return self.state.read("dataset_holds", {})

    def hold_dataset(self, dataset: str, reason: str, status: str) -> None:
        holds = self.dataset_holds()
        if dataset not in holds:
            holds[dataset] = {"reason": reason, "status": status, "at": time.strftime("%Y-%m-%dT%H:%M:%S")}
            self.state.write("dataset_holds", holds)
            self.state.event("dataset_held", dataset=dataset, reason=reason, status=status)

    async def collect(self, spec: DatasetSpec, period: str, scope: str = "", *, settle_empty: bool = True) -> Result:
        if spec.documents is not None and scope:
            return await self._collect_document(spec, period, scope)
        if "pagination" in spec.request:
            return await self._collect_page(spec, period, scope)
        values = spec.scope_values(scope)
        identity = self.task_identity(spec, period, scope)
        if self._skip_consumed(spec, period, scope, identity):
            return None
        request = self._sendable(spec.build(period, values))
        if request is None:
            raise Fault("request_template_missing", "local")
        try:
            result = await self.request("collect", request, spec.response, dataset=spec.id, period=period, scope=scope,
                                        identity=identity, lane=spec.source.get("lane"))
        except Fault as fault:
            if request.get("bootstrapping") and fault.category == "local":
                # The page could not be driven: that report waits, the others go on.
                raise Fault("bootstrap_" + fault.code, "site_data") from None
            raise
        if result.outcome.result == "saved":
            result.record = self.archive.store(spec.id, period, result.response.body, result.outcome.extension,
                                               scope=scope, http_status=result.response.status,
                                               business_status=result.outcome.business_status,
                                               **({"scope_values": values} if values else {}))
            self.ledger.settle_task(spec.id, period, "saved", scope=scope, sha256=result.record["sha256"])
            self.state.write("empty_streaks", {**self.state.read("empty_streaks", {}), spec.id: 0})
        else:
            if not settle_empty:
                return result
            self.ledger.settle_task(spec.id, period, "empty", scope=scope, reason="verified_empty_response")
            if spec.scopes:
                # A unit or node may legitimately have no rows; never pause the
                # whole dataset because one scope was empty twice.
                return result
            streaks = self.state.read("empty_streaks", {})
            streaks[spec.id] = streaks.get(spec.id, 0) + 1
            self.state.write("empty_streaks", streaks)
            if streaks[spec.id] >= self.policy.max_consecutive_empty:
                self.hold_dataset(spec.id, "consecutive_empty_periods", "paused")
        return result

    def _skip_consumed(self, spec: DatasetSpec, period: str, scope: str, identity) -> bool:
        """A task the legacy owner already consumed is never sent: it settles as
        skipped with the legacy states. Only legacy tombstones are expected
        here; an identity this ledger dispatched itself still reaches the
        dispatch guard as an anomaly for review.
        """
        states = legacy_consumed_states(self.ledger, identity)
        if not states:
            return False
        self.ledger.settle_task(spec.id, period, "skipped", scope=scope,
                                reason="legacy_consumed:" + ",".join(states))
        return True

    async def _collect_page(self, spec: DatasetSpec, period: str, scope: str) -> Result:
        """One page of a paginated task; the task settles after its last page."""
        from . import paging
        cursor = self.state.read("page_cursor")
        if not cursor or (cursor["dataset"], cursor["period"], cursor["scope"]) != (spec.id, period, scope):
            cursor = {"dataset": spec.id, "period": period, "scope": scope, "page_size": self._period_page_size(spec, period),
                      "page": paging.first_page(spec.request["pagination"]), "pages": [], "records": 0, "new_items": 0}
            spec = self._sized(spec, cursor["page_size"])
            # Pages the legacy owner completed are never asked again: resume after them.
            while self._skip_page(spec, period, scope, cursor["page"]):
                cursor["page"] += 1
                cursor["skipped_legacy_pages"] = cursor.get("skipped_legacy_pages", 0) + 1
        else:
            spec = self._sized(spec, cursor.get("page_size") or self._period_page_size(spec, period))
        pagination = spec.request["pagination"]
        values = spec.scope_values(scope)
        request = paging.apply(spec.build(period, values), pagination, cursor["page"])
        if not self._ready(request):
            raise Fault("request_template_missing", "local")
        attempt_scope = f"{scope}.p{cursor['page']:04d}" if scope else f"p{cursor['page']:04d}"
        result = await self.request("collect", request, spec.response, dataset=spec.id, period=period, scope=attempt_scope,
                                    identity=self.task_identity(spec, period, scope, page=cursor["page"]),
                                    lane=spec.source.get("lane"))
        try:
            count, done = paging.page_result(result.response.body, pagination, cursor["page"])
        except paging.PagingError as exc:
            self.state.remove("page_cursor")
            raise Fault(str(exc), "site_data", http_status=result.response.status) from None
        if count:
            page_scope = f"{scope}.p{cursor['page']:04d}" if scope else f"p{cursor['page']:04d}"
            record = self.archive.store(spec.id, period, result.response.body, ".json", scope=page_scope,
                                        page=cursor["page"], records=count,
                                        **({"scope_values": values} if values else {}))
            cursor["pages"].append({"page": cursor["page"], "sha256": record["sha256"], "records": count})
            cursor["records"] += count
            result.record = record
            if spec.documents is not None and self._list_documents(spec, result.response.body, pagination, cursor):
                done = True
        if not done:
            cursor["page"] += 1
            self.state.write("page_cursor", cursor)
            return result
        self.state.remove("page_cursor")
        if spec.documents is not None:
            self.ledger.supersede(spec.id, scope, period, "superseded_by_newer_listing")
            complete = self.state.read("listing_complete", {})
            if spec.id not in complete:
                # the first listing to reach the real end (early stops need one)
                self.state.write("listing_complete", {**complete, spec.id: period})
        if cursor["records"]:
            reason = f"pages={len(cursor['pages'])},records={cursor['records']}"
            if spec.documents is not None:
                reason += f",new_files={cursor.get('new_items', 0)}"
            self.ledger.settle_task(spec.id, period, "saved", scope=scope, sha256=cursor["pages"][-1]["sha256"],
                                    reason=reason)
        else:
            self.ledger.settle_task(spec.id, period, "empty", scope=scope, reason="verified_empty_listing")
        return result

    def _period_page_size(self, spec: DatasetSpec, period: str) -> int | None:
        """The spec's page size, unless the period was begun (by legacy or here) at another one.

        Pages of one period at two sizes would overlap or leave gaps between
        their page numbers: such a period finishes at the size it began with.
        """
        sizes = self.ledger.page_sizes(spec.id, period)
        if len(sizes) > 1:
            raise Fault("period_page_sizes_mixed", "local")
        return sizes[0] if sizes else spec.request["pagination"].get("page_size")

    @staticmethod
    def _sized(spec: DatasetSpec, size: int | None) -> DatasetSpec:
        current = spec.request["pagination"].get("page_size")
        return spec if size is None or size == current else spec.with_page_size(size)

    def _skip_page(self, spec: DatasetSpec, period: str, scope: str, page: int) -> bool:
        if page - paging_first(spec) + 1 > spec.request["pagination"].get("max_pages", 500):
            return False
        return bool(self.ledger.legacy_states(self.task_identity(spec, period, scope, page=page).key))

    def _list_documents(self, spec: DatasetSpec, body: bytes, pagination: dict, cursor: dict) -> bool:
        """Queue one download task per new attachment; True when listing may stop.

        Listings are newest first: with ``stop_at_known`` a page of records
        that are all known ends the listing (an earlier run saw the rest), but
        only after one listing has reached the real end of the list once.
        """
        import json
        from . import documents, paging
        try:
            items = documents.extract(paging.get_path(json.loads(body), pagination["records"]), spec.documents)
        except documents.DocumentError as exc:
            self.state.remove("page_cursor")
            raise Fault(str(exc), "site_data") from None
        fields = spec.documents.get("fields", {})
        records = [r for r in paging.get_path(json.loads(body), pagination["records"]) or [] if isinstance(r, dict)]
        ids = [str(paging.get_path(r, fields["id"])) for r in records]
        known, added = self.ledger.put_listing(spec.id, ids, items)
        cursor["new_items"] = cursor.get("new_items", 0) + added
        complete = spec.id in self.state.read("listing_complete", {})
        return bool(spec.documents.get("stop_at_known") and complete and ids and set(ids) <= known)

    async def _collect_document(self, spec: DatasetSpec, period: str, scope: str) -> Result:
        """Download one listed attachment; its request is rebuilt from the ledger item."""
        item = self.ledger.item(spec.id, period, scope)
        if item is None:
            raise Fault("document_item_missing", "local")
        response_spec = spec.documents.get("download_response", {"kind": "document"})
        identity = self.document_identity(spec, item)
        if self._skip_consumed(spec, period, scope, identity):
            return None
        result = await self.request("collect", spec.build_download(item), response_spec,
                                    dataset=spec.id, period=period, scope=scope, identity=identity,
                                    lane=spec.source.get("lane"))
        if result.outcome.result != "saved":
            self.ledger.settle_task(spec.id, period, "empty", scope=scope, reason="verified_empty_response")
            return result
        records = store_document(self.archive, spec, item, result)
        result.record = records[0]
        self.ledger.settle_task(spec.id, period, "saved", scope=scope, sha256=records[0]["sha256"],
                                reason=f"files={len(records)}" if len(records) > 1 else None)
        return result

    def task_identity(self, spec: DatasetSpec, period: str, scope: str = "", *, page=None) -> TaskIdentity:
        return task_identity(self.province.id, self.account_alias, spec, period, scope, page=page)

    def document_identity(self, spec: DatasetSpec, item: dict) -> TaskIdentity:
        record_only = spec.documents.get("record_only") is True
        return TaskIdentity(self.province.id, self.account_alias, spec.id,
            {"kind": "snapshot", "anchor": "undated"},
            {"record_id": item["record_id"]} if record_only else {"file_id": item["attachment"]["id"]},
            operation="article" if record_only else "attachment")

    # -- session keeping --------------------------------------------------
    def _keepalive_app(self, spec: DatasetSpec) -> list[str] | None:
        """The datasets of the keepalive's own site service, or None if it has none.

        A subsystem's session idles on its own: two hours of announcement
        downloads kept the Shanxi login alive while its disclosure subsystem
        lapsed, and every disclosure query then returned 40302 (2026-10-31).
        """
        app = app_of(spec)
        if app is None:
            return None
        if self._app_cache is None or self._app_cache[0] != (spec.id, app):
            self._app_cache = ((spec.id, app), [s.id for s in self.province.datasets().values() if app_of(s) == app])
        return self._app_cache[1]

    async def keep_session(self, lane: str | None = None) -> str | None:
        """Renew with a business request when the keepalive's subsystem is idle; else a TIME probe if configured.

        ``lane``: the spacing the renewal may use (a collection slot it takes).
        Returns what was sent ("renewal"/"probe") or None. Raises Fault on failure.
        """
        spec = self._keepalive_spec()
        idle = self.clock() - self.ledger.last_business_end(self._keepalive_app(spec) if spec is not None else None)
        waiting = []
        if spec is not None and idle >= self.policy.renew_after_idle_seconds and self.spacing_wait("keepalive", lane) == 0:
            # A fixed, proven period (Shanxi production renews with the day its
            # start-up check archived) wins over the latest period archived here.
            period = self._session().get("keepalive_period") or self.archive.latest_period(spec.id)
            built = spec.build(period) if period is not None else None
            request = self._sendable(built) if built is not None else None
            failed = self.state.read("renewal_bootstrap_failed")
            if built is None:
                waiting.append("renewal_needs_one_saved_period")
            elif request is None or (request.get("bootstrapping") and failed and failed.get('path') == built['path']):
                waiting.append("renewal_template:" + built["path"])
            else:
                try:
                    await self.request("keepalive", request, spec.response, dataset=spec.id, period=period, lane=lane)
                except Fault as fault:
                    if not (request.get("bootstrapping") and fault.category == "local"):
                        raise
                    # The page could not be driven: never retried; one 导出
                    # click in the page (the template) resumes renewals.
                    self.state.write("renewal_bootstrap_failed", {"code": fault.code, "path": built["path"]})
                    self.state.event("renewal_bootstrap_failed", reason=fault.code)
                    waiting.append("renewal_template:" + built["path"])
                else:
                    self._note_session_keeping(None)
                    return "renewal"
        probe = self._session().get("probe")
        if probe and self.spacing_wait("probe") == 0:
            last = self.ledger.last_attempt("probe")
            last_end = max(self.ledger.last_business_end(), (last["finished_at"] or last["started_at"]) if last else 0)
            if self.clock() - last_end >= self.policy.probe_after_idle_seconds:
                request = {"transport": "fetch", "method": "POST", **probe}
                request.setdefault("template", request["path"])
                if self._ready(request):
                    await self.request("probe", request, PROBE_RESPONSE)
                    self._note_session_keeping(None if not waiting else ", ".join(waiting))
                    return "probe"
                waiting.append("probe_template:" + request["path"])
        self._note_session_keeping(", ".join(waiting) if waiting else None)
        return None

    async def _renew(self, lane: str | None) -> str | bool | None:
        """keep_session within collection: what it sent, False if nothing, None if its failure blocked.

        A renewal failure is the session's, never the waiting task's: it must
        not be settled against an item that was not sent.
        """
        try:
            return await self.keep_session(lane=lane) or False
        except Fault as fault:
            if fault.code == "spacing_not_elapsed":
                return False
            self.block(fault, decide(fault, "collect"))
            self.state.event("renewal_failed", reason=fault.code)
            return None

    def _session(self) -> dict:
        """Session keeping: the handoff receipt's reviewed settings, else the province's."""
        handoff = self.ledger.handoff()
        value = {**self.province.session, **handoff["session"]} if handoff else self.province.session
        reviewed = self.state.read('reviewed_keepalive')
        if reviewed:
            from .retained_recheck import APPROVAL
            key = '|'.join((reviewed['dataset'], reviewed['period'], ''))
            accepted = self.state.read('p0_accepted_versions', {}).get(key, {})
            if (reviewed.get('approval') != APPROVAL or not accepted.get('all_fields_96')
                    or accepted.get('sha256') != reviewed.get('sha256')):
                raise Fault('reviewed_keepalive_evidence_invalid', 'local')
            if self.ledger.db.execute(
                    "SELECT 1 FROM attempts WHERE dataset=? AND period=? AND outcome IN ('failed','unknown','pending') LIMIT 1",
                    (reviewed['dataset'], reviewed['period'])).fetchone():
                raise Fault('reviewed_keepalive_previous_failure_preserved', 'local')
            value = {**value, 'keepalive_dataset':reviewed['dataset'], 'keepalive_period':reviewed['period']}
        return value

    def _keepalive_spec(self) -> DatasetSpec | None:
        handoff = self.ledger.handoff()
        name = (self._session().get('keepalive_dataset') if self.state.read('reviewed_keepalive')
                else (handoff or {}).get("session", {}).get("keepalive_dataset"))
        if not name:
            return self.province.keepalive_spec()
        spec = self.province.datasets().get(name)
        if spec is None or spec.status not in ("verified", "enabled") or spec.scopes or spec.period["kind"] == "snapshot":
            raise Fault("handoff_keepalive_dataset_invalid", "local")
        return spec

    def _sendable(self, request: dict) -> dict | None:
        """The request itself when its template is observed, else its bootstrap, else None."""
        if self._ready(request):
            return {k: v for k, v in request.items() if k != "bootstrap"}
        if request.get("bootstrap"):
            return {**request["bootstrap"], "bootstrapping": True}
        return None

    def _ready(self, request: dict) -> bool:
        """Session keeping is optional: an unobserved template is a wait, not a fault.

        The page's own polling or one human click provides it; nothing is sent
        (and no attempt is charged) until then.
        """
        ready = getattr(self.transport, "ready", None)
        return True if ready is None else bool(ready(request))

    def _note_session_keeping(self, waiting: str | None) -> None:
        current = (self.state.read("status", {}) or {}).get("session_keeping_waiting")
        if current != waiting:
            self.state.status(session_keeping_waiting=waiting)

    # -- the loop ---------------------------------------------------------
    def block(self, fault: Fault, decision: Decision, dataset: str | None = None) -> None:
        self.state.block(fault.code, category=fault.category, dataset=dataset,
                         keepalive_allowed=decision.keepalive, http_status=fault.http_status,
                         business_status=fault.business_status)

    async def tick(self) -> float:
        """One decision; returns seconds to sleep before the next tick."""
        blocker = self.ledger.dispatch_blocker()
        if blocker:
            self._status("offline_shadow_no_dispatch" if blocker == "legacy_shadow_requires_owner_handoff" else blocker)
            return 5
        if self.state.control().get("stop_all"):
            # Stop-all: no request of any kind, keepalive included (unlike pause).
            self._status("stopped_all")
            return 5
        if self.check_session is not None:
            fault = await self.check_session()
            if fault is not None:
                self.block(fault, decide(fault, "collect"))
        block = self.state.blocked()
        if block is not None:
            self._held_block = block
            return await self._hold(block)
        if self._held_block is not None:
            # A reviewed login block was cleared (after a human re-login): app
            # frames opened with the old session must not be reused.
            if self._held_block.get("category") == "auth" and hasattr(self.transport, "reset_frames"):
                await self.transport.reset_frames()
                self.state.event("frames_reset_after_relogin", block=self._held_block["reason"])
            self._held_block = None
        if self.ledger.unsettled():
            self.state.block("unsettled_attempt", category="local", keepalive_allowed=False)
            return 5
        if await self.run_command():
            return 1
        control = self.state.control()
        try:
            if not control.get("collect") or control.get("paused"):
                await self.keep_session()
                self._status("idle" if not control.get("collect") else "paused")
                return 5
            if self.state.read('reviewed_keepalive', {}).get('verify_once'):
                from .retained_recheck import verify_keeper_once
                if await verify_keeper_once(self):
                    self._status('reviewed_keeper_verifying')
                    return 1
            if self.state.read('p0_recheck', {}).get('enabled'):
                from .retained_recheck import run_one as run_recheck
                if await run_recheck(self):
                    self._status('p0_rechecking')
                    return 1
            lapse = self.state.read("query_lapse")
            if lapse is not None:
                return await self._recover_query_lapse(lapse)
            self.seed()
            holds = self.dataset_holds()
            enabled = [s for s in self.collection_specs() if s.id not in holds]
            task, missing = self._next_sendable(enabled)
            if task is None:
                await self.keep_session()
                try:
                    from .publication_watch import run_one
                    if await run_one(self, enabled):
                        return 0.2
                except Exception as exc:
                    self.state.write("publication_watch_health", {"status": "observer_error", "reason": type(exc).__name__})
                    if self.ledger.unsettled():
                        raise
                if missing:
                    # Reports whose fetch template the page has not shown yet
                    # (and that have no bootstrap) wait; nothing is blocked.
                    self._status("waiting_templates", templates=sorted(missing))
                elif holds:
                    # Held datasets keep pending items for review: not complete,
                    # so an acceptance run stays and keeps the login renewed.
                    self._status("waiting_holds", held=sorted(holds))
                elif self.state.read('publication_watch', {}).get('mode') == 'deadline_spool_v2':
                    # A bounded observation trial ending is not permission to
                    # disconnect the owner's independent session keeping.
                    self._status('publication_watch_idle')
                else:
                    self._status("complete")
                return min(10, getattr(self, '_publication_watch_next_wait', 10))
            spec = next(s for s in enabled if s.id == task["dataset"])
            wait = self.spacing_wait("collect", spec.source.get("lane"))
            if wait > 0:
                if await self._renew(None) is None:
                    return 1
                self._status("waiting", wait_seconds=round(wait, 1))
                return min(wait, 5)
            # The keepalive's subsystem idles while another one is worked: a
            # due renewal takes this collection slot. (Work in that subsystem
            # renews it by itself; a one-subsystem province never gets here.)
            keeper = self._keepalive_spec()
            app = self._keepalive_app(keeper) if keeper is not None else None
            if app is not None and spec.id not in app:
                renewed = await self._renew(spec.source.get("lane"))
                if renewed is None:
                    return 1
                if renewed:
                    self._status("renewed", last_dataset=keeper.id)
                    return 0.2
            if self._defer_incomplete(spec, task):
                return 0.2
            admitted = self.admission() if self.admission is not None else None
            if admitted is not None and not admitted["allowed"]:
                # Like Shanxi's memory guard: business waits, the login is still renewed.
                await self.keep_session()
                self._status("memory_paused", reasons=admitted["reasons"])
                return 5
            if await self.collect(spec, task["period"], task["scope"]) is not None:
                self._query_answered(spec)
            self._status("collecting", last_dataset=spec.id, last_period=task["period"], last_scope=task["scope"])
            return 0.2
        except Fault as fault:
            current = task if "task" in locals() else None
            self.handle_collect_fault(fault, current)
            return 1
        except Exception:
            # A bug of ours after any request was settled in the ledger.
            self.block_internal_error()
            raise

    def handle_collect_fault(self, fault: Fault, task=None) -> str:
        """Apply the worker's collection-fault policy and report which action ran.

        Returns one of ``"spacing"``, ``"dataset_held"``, ``"isolated"``, or
        ``"province_blocked"``. Shared by :meth:`tick` and triggered collection
        so state and ledger side effects stay identical.
        """
        if fault.code == "spacing_not_elapsed":
            return "spacing"
        if task is not None and (fault.code.startswith("preflight_deferred:") or fault.unsent):
            # Like the Shanxi coordinator's deferred scope: no request was
            # sent, the item stays pending, its dataset pauses for review
            # and the rest (keepalive included) continues.
            self.hold_dataset(task["dataset"], fault.code if not fault.unsent else "unsent:" + fault.code,
                              "paused")
            return "dataset_held"
        if task is not None and self._isolate_item(fault, task):
            return "isolated"
        decision = decide(fault, "collect", permission_scope=self.province.notices.get("permission_scope", "province"))
        dataset = task["dataset"] if task is not None else None
        if decision.scope == "dataset" and dataset:
            self.hold_dataset(dataset, fault.code, decision.dataset_status or "paused")
            return "dataset_held"
        self.block(fault, decision, dataset)
        return "province_blocked"

    def block_internal_error(self) -> None:
        """Block the province after an unexpected non-Fault error during collection."""
        self.block(Fault("internal_error", "local"), Decision("province", False))

    def _isolate_item(self, fault: Fault, task) -> bool:
        """Settle one failed item and continue, where the province policy says so.

        Shanxi production isolates non-auth single-item failures (user
        decision 2026-10-30) instead of stopping the province; 40302 only as
        HTTP 200 + business 40302. The item is never retried automatically: it
        settles ``failed`` (reason ``isolated:<code>`` / ``denied:40302``) and
        is listed in ``isolated_items`` for review; any sent identity stays
        consumed in the ledger.
        """
        if fault.category not in self.policy.isolate_items or fault.code in GLOBAL_LOCAL_FAULTS:
            return False
        if fault.category == "network":
            # One slow answer is the site's; several in a row are the browser's
            # or the network's: then the province stops as before.
            self._network_streak += 1
            if self._network_streak >= NETWORK_STREAK:
                self._network_streak = 0
                return False
        if fault.category == "permission" and not (fault.http_status == 200 and fault.business_status == "40302"):
            return False
        if fault.category == "permission" and self._query_lapse(task):
            return True
        if fault.category == "permission" and self._unpublished(task["dataset"], task["period"]):
            return self._defer_unpublished(task)
        row = self.ledger.task(task["dataset"], task["period"], task["scope"])
        if row is None or row["status"] != "pending":
            return False
        cursor = self.state.read("page_cursor")
        partial = None
        if cursor and (cursor["dataset"], cursor["period"], cursor["scope"]) == (task["dataset"], task["period"], task["scope"]):
            self.state.remove("page_cursor")
            if cursor.get("pages") and fault.category != "permission":
                # The pages before the failed one are archived: record what is missing
                # instead of discarding the period. Never re-asked automatically (user
                # decision 2026-11-01: missing pages are collected only on approval).
                partial = {"dataset": task["dataset"], "period": task["period"], "scope": task["scope"],
                           "failed_page": cursor["page"], "page_size": cursor.get("page_size"),
                           "pages_saved": len(cursor["pages"]), "records_saved": cursor.get("records", 0),
                           "code": fault.code, "at": time.strftime("%Y-%m-%dT%H:%M:%S")}
                self.state.write("partial_periods", (self.state.read("partial_periods", []) or [])[-999:] + [partial])
        if partial is not None:
            reason = (f"partial:{fault.code}:failed_page={partial['failed_page']},"
                      f"pages={partial['pages_saved']},records={partial['records_saved']}")
        else:
            reason = "denied:40302" if fault.category == "permission" else f"isolated:{fault.code}"
        self.ledger.settle_task(task["dataset"], task["period"], "failed", scope=task["scope"], reason=reason)
        entry = {"dataset": task["dataset"], "period": task["period"], "scope": task["scope"], "reason": reason,
                 "category": fault.category, "http_status": fault.http_status,
                 "business_status": fault.business_status, "at": time.strftime("%Y-%m-%dT%H:%M:%S")}
        self.state.write("isolated_items", (self.state.read("isolated_items", []) or [])[-999:] + [entry])
        self.state.event("item_isolated", **{k: v for k, v in entry.items() if v is not None})
        source = (self.province.datasets().get(task["dataset"]) or None)
        source = source.source if source else {}
        denied = fault.category == "permission"
        limit = int(source.get("denial_streak", DENIAL_STREAK) if denied else source.get("isolation_streak", ISOLATION_STREAK))
        if self.ledger.isolation_streak(task["dataset"], limit, "denied:" if denied else "isolated:") >= limit:
            # Stricter than production, which keeps going item by item.
            self.hold_dataset(task["dataset"], f"repeated_{'denial' if denied else 'isolation'}:{fault.code}", "paused")
        return True

    def _query_lapse(self, task) -> bool:
        """A query's 40302 joins its service's run; at QUERY_LAPSE_DATASETS datasets it is a lapse, not a denial.

        On a lapse this item and the run's denied ones return to pending (the
        run's deferred ones keep their next-day try), the service's queries
        are held and the recovery runs at the next send slot.
        """
        if self.policy.extra.get('preserve_failed_requests'):
            return False
        spec = self.province.datasets().get(task["dataset"])
        # Per-option reports are refused option by option for this account
        # (Shanxi 2026-10-31: every option, default and blank): no lapse sign.
        service = (app_of(spec) if spec is not None and spec.request["transport"] in QUERY_TRANSPORTS and not spec.scopes
                   else None)
        if service is None:
            return False
        runs = self.state.read("query_denials", {}) or {}
        entry = {"dataset": task["dataset"], "period": task["period"], "scope": task["scope"]}
        run = runs.get(service, []) + [entry]
        if len({item["dataset"] for item in run}) < QUERY_LAPSE_DATASETS:
            self.state.write("query_denials", {**runs, service: run})
            return False
        cursor = self.state.read("page_cursor")
        if cursor and (cursor["dataset"], cursor["period"], cursor["scope"]) == (task["dataset"], task["period"], task["scope"]):
            self.state.remove("page_cursor")
        self.ledger.settle_task(task["dataset"], task["period"], "failed", scope=task["scope"], reason="denied:40302")
        reopened = self._release_lapsed(run)
        reason = f"query_lapse_suspected:{service}"
        held = [s.id for s in self.collection_specs()
                if app_of(s) == service and s.request["transport"] in QUERY_TRANSPORTS]
        for name in held:
            self.hold_dataset(name, reason, "paused")
        self.state.write("query_lapse", {**entry, "service": service, "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                                         "run": run, "reopened": len(reopened)})
        self.state.write("query_denials", {k: v for k, v in runs.items() if k != service})
        self.state.event("query_lapse_suspected", service=service, datasets=sorted({i["dataset"] for i in run}),
                         held=len(held), reopened=len(reopened))
        return True

    def _release_lapsed(self, items: list) -> list:
        """Denied items of a lapse back to pending under LAPSE_RULE; the attempts stay in the history."""
        reopened = []
        for item in items:
            row = self.ledger.task(item["dataset"], item["period"], item["scope"])
            attempt = self.ledger.latest_denial(item["dataset"], item["period"])
            if row is not None and (row["status"], row["reason"]) == ("failed", "denied:40302") and attempt is not None:
                reopened += self.ledger.release_denied([attempt], LAPSE_RULE)
        return reopened

    async def _recover_query_lapse(self, lapse: dict) -> float:
        """Enter the lapsed report from the portal menu, verify with its one item, then let the service go on.

        Without a portal re-entry, after QUERY_LAPSE_RECOVERIES_PER_HOUR, or
        if the verifying query is still refused: the province holds (the login
        is still renewed) and a person enters 信息披露.
        """
        spec = self.province.datasets()[lapse["dataset"]]
        wait = self.spacing_wait("collect", spec.source.get("lane"))
        if wait > 0:
            self._status("query_lapse_waiting", wait_seconds=round(wait, 1))
            return min(wait, 5)
        now = self.clock()
        recent = [t for t in self.state.read("query_lapse_recoveries", []) or [] if now - t < 3600]
        reenter = getattr(self.transport, "portal_reentry", None)
        if reenter is None:
            return self._lapse_needs_a_person("query_lapse_needs_portal_entry", spec)
        if len(recent) >= QUERY_LAPSE_RECOVERIES_PER_HOUR:
            return self._lapse_refused(lapse, "query_lapse_recoveries_exhausted")
        self.state.write("query_lapse_recoveries", recent + [now])
        try:
            entered = await reenter(spec.request["frame"])
        except Fault as fault:
            return self._lapse_needs_a_person("query_lapse_reentry_failed", spec, cause=fault.code)
        self.state.event("query_lapse_reentered", dataset=spec.id, **entered)
        task = self.ledger.task(spec.id, lapse["period"], lapse["scope"])
        if task is None or task["status"] != "pending":
            return self._lapse_needs_a_person("query_lapse_verify_item_missing", spec)
        try:
            await self.collect(spec, task["period"], task["scope"])
        except Fault as fault:
            if fault.category == "permission" and (fault.http_status, fault.business_status) == (200, "40302"):
                # Refused even right after a fresh entry, as a person would see it:
                # a real denial of these reports, not a lapse (Shanxi r25 22:47).
                self.ledger.settle_task(spec.id, task["period"], "failed", scope=task["scope"], reason="denied:40302")
                return self._lapse_refused(lapse, "query_denied_after_portal_entry")
            return self._lapse_needs_a_person("query_lapse_verify_failed", spec, cause=fault.code)
        self._query_answered(spec)
        reason = f"query_lapse_suspected:{lapse['service']}"
        holds = self.dataset_holds()
        released = [name for name, hold in holds.items() if hold["reason"] == reason]
        self.state.write("dataset_holds", {k: v for k, v in holds.items() if k not in released})
        self.state.remove("query_lapse")
        self.state.event("query_lapse_recovered", dataset=spec.id, period=task["period"], released=len(released))
        self._status("query_lapse_recovered", last_dataset=spec.id)
        return 0.2

    def _lapse_refused(self, lapse: dict, reason: str) -> float:
        """Only the run's own reports wait for review; the service's other queries go on.

        Their items stay pending (never re-sent automatically); the province
        is not blocked.
        """
        mine = sorted({item["dataset"] for item in lapse.get("run", [])} | {lapse["dataset"]})
        held = f"query_lapse_suspected:{lapse['service']}"
        holds = self.dataset_holds()
        released = [name for name, hold in holds.items() if hold["reason"] == held and name not in mine]
        self.state.write("dataset_holds", {k: v for k, v in holds.items() if v["reason"] != held})
        for name in mine:
            self.hold_dataset(name, reason, "paused")
        self.state.remove("query_lapse")
        self.state.event("query_lapse_not_recovered", reason=reason, held=mine, released=len(released))
        self._status("query_lapse_not_recovered", held=mine)
        return 0.2

    def _lapse_needs_a_person(self, code: str, spec: DatasetSpec, cause: str | None = None) -> float:
        # The lapse stays recorded: after the person's entry and ``ack`` the recovery verifies again.
        # A block reason is a fixed code; the underlying fault goes to the event.
        self.state.write("query_lapse_recoveries", [])
        self.state.event("query_lapse_needs_a_person", reason=code, dataset=spec.id, **({"cause": cause} if cause else {}))
        self.block(Fault(code, "auth"), Decision("province", True), spec.id)
        return 5

    def _query_answered(self, spec: DatasetSpec) -> None:
        runs = self.state.read("query_denials", {}) or {}
        if spec.request["transport"] in QUERY_TRANSPORTS and app_of(spec) in runs:
            self.state.write("query_denials", {k: v for k, v in runs.items() if k != app_of(spec)})

    def _unpublished(self, dataset: str, period: str) -> bool:
        """A period that ended inside the policy's window (or has not ended): its 40302 means "not yet published"."""
        if self.policy.extra.get('preserve_failed_requests'):
            return False
        window = self.policy.unpublished_window_days
        spec = self.province.datasets().get(dataset)
        if window is None or spec is None or spec.period["kind"] not in ("day", "month"):
            return False
        try:
            age = (today() - last_day(spec.period["kind"], period)).days
        except Exception:
            return False
        return age <= window

    def _defer_incomplete(self, spec: DatasetSpec, task) -> bool:
        """A month (or year) still running is not asked for: its export would be partial and never redone.

        The task waits as deferred and gets its daily try once the period has ended.
        """
        kind = spec.period["kind"]
        if kind not in ("month", "year") or last_day(kind, task["period"]) < today():
            return False
        self.ledger.settle_task(spec.id, task["period"], "deferred", scope=task["scope"], reason="period_not_complete")
        self.state.event("incomplete_period_deferred", dataset=spec.id, period=task["period"])
        return True

    def _defer_unpublished(self, task) -> bool:
        """Not a denial: the attempt stops consuming the item, which is tried again tomorrow (user, 2026-10-31)."""
        attempt = self.ledger.latest_denial(task["dataset"], task["period"])
        if attempt is None:
            return False
        cursor = self.state.read("page_cursor")
        if cursor and (cursor["dataset"], cursor["period"], cursor["scope"]) == (task["dataset"], task["period"], task["scope"]):
            self.state.remove("page_cursor")
        self.ledger.settle_task(task["dataset"], task["period"], "failed", scope=task["scope"], reason="denied:40302")
        self.ledger.release_denied([attempt], UNPUBLISHED_RULE, defer=True)
        self.state.event("unpublished_deferred", dataset=task["dataset"], period=task["period"], scope=task["scope"],
                         attempt=attempt)
        return True

    # -- queued adaptation commands ---------------------------------------
    def enqueue(self, command: dict) -> str:
        return enqueue(self.state, command)

    async def run_command(self) -> bool:
        commands = self.state.read("commands", [])
        if not commands:
            return False
        # A probe uses its dataset's lane: on a busy 5 s lane the default
        # interval never elapses and the command would wait forever.
        spec = self.province.datasets().get(commands[0].get("dataset"))
        lane = (spec.source.get("lane") if spec is not None
                and commands[0].get("action") in ("probe_blank", "collect_one", "probe_api_blank", "probe_export_blank")
                else None)
        if self.spacing_wait("sample", lane) > 0:
            return False
        command, rest = commands[0], commands[1:]
        self.state.write("commands", rest)
        results = self.state.read("command_results", {})
        try:
            spec = self.province.datasets()[command["dataset"]]
            if command.get("action") == "sample":
                from .adapt import sample
                results[command["id"]] = {"ok": True, **await sample(self, spec, command["period"], command.get("scope"))}
            elif command.get("action") == "probe_blank":
                results[command["id"]] = {"ok": True, **await self._probe_blank(spec, command["period"],
                                                                                timeout=command.get("timeout"),
                                                                                option=command.get("option", ""))}
            elif command.get("action") == "collect_one":
                results[command["id"]] = {"ok": True, **await self._collect_one(spec, command.get("period"),
                                                                                command.get("option"))}
            elif command.get("action") == "probe_api_blank":
                results[command["id"]] = {"ok": True, **await self._probe_api_blank(spec, command["period"])}
            elif command.get("action") == "probe_export_blank":
                results[command["id"]] = {"ok": True, **await self._probe_export_blank(spec, command)}
            else:
                raise ValueError("command_unknown")
        except Fault as fault:
            results[command["id"]] = {"ok": False, "reason": fault.code, "category": fault.category}
            decision = decide(fault, "sample")
            if decision.scope == "province":
                self.block(fault, decision, command.get("dataset"))
        except Exception as exc:
            results[command["id"]] = {"ok": False, "reason": type(exc).__name__}
        self.state.write("command_results", results)
        return True

    async def _probe_blank(self, spec: DatasetSpec, period: str, timeout: float | None = None, option: str = "") -> dict:
        """One request with every option of a per-option dataset left blank, 1000 per page (user, 2026-10-31).

        Answers whether one query returns all options of a day. Its identity
        (the blank option) was never sent before; the page is kept as a sample.
        """
        import copy
        import json
        import math
        from . import paging
        if not spec.scopes:
            raise Fault("probe_needs_a_per_option_dataset", "local", unsent=True)
        # Blank by default; or one given option value (e.g. the page's own default).
        blank = {name: option for name in spec.scopes[0]}
        probe = spec.with_page_size(1000) if "pagination" in spec.request else copy.deepcopy(spec)
        probe.scopes = [blank]
        key = probe.scope_items()[0][0]
        request = probe.build(period, blank)
        pagination = probe.request.get("pagination") or {}
        page = None
        if pagination:
            page = paging.first_page(pagination)
            request = paging.apply(request, pagination, page)
        if timeout:
            request["timeout"] = max(float(timeout), self.policy.request_timeout_seconds)
        result = await self.request("sample", request, probe.response, dataset=spec.id, period=period,
                                    scope=f"blank.{key}", identity=self.task_identity(probe, period, key, page=page),
                                    lane=spec.source.get("lane"))
        body = json.loads(result.response.body)
        records = [r for r in (paging.get_path(body, pagination.get("records", "data.list")) or []) if isinstance(r, dict)]
        total = paging.get_path(body, pagination["total"]) if "total" in pagination else None
        record = self.samples.store(spec.id, period, result.response.body, ".json", scope=f"blank_{key}",
                                    acquisition="blank_option_probe")
        return {"dataset": spec.id, "period": period, "records_on_page": len(records), "total": total,
                "pages_at_1000": math.ceil(total / 1000) if isinstance(total, int) else None,
                "distinct_options_on_page": {name: len({r.get(name) for r in records if name in r}) for name in blank},
                "record_fields": sorted(records[0])[:40] if records else [], "sample_sha256": record["sha256"]}

    async def _collect_one(self, spec: DatasetSpec, period: str | None = None, option: str | None = None) -> dict:
        """One item collected as usual (its page call also shows the request PMOS may replay).

        Without ``period``/``option``: the dataset's next pending item. With
        them: that day and the scope whose single value is ``option``.
        """
        if period is None:
            task = self.ledger.next_task([spec.id])
        else:
            keys = [key for key, values in spec.scope_items() if option is not None and list(values.values()) == [option]]
            if len(keys) != 1:
                raise Fault("collect_one_option_unknown", "local", unsent=True)
            self.ledger.seed(spec.id, [period], keys[0])
            task = self.ledger.task(spec.id, period, keys[0])
            if task is not None and task["status"] != "pending":
                raise Fault("collect_one_item_not_pending", "local", unsent=True)
        if task is None:
            raise Fault("no_pending_item", "local", unsent=True)
        try:
            await self.collect(spec, task["period"], task["scope"])
        except Fault as fault:
            # Settled exactly as in normal collection (e.g. a recent 40302 is
            # deferred as not yet published, an older one denied).
            if not (fault.code.startswith("preflight_deferred:") or fault.unsent):
                self._isolate_item(fault, task)
            raise
        row = self.ledger.task(spec.id, task["period"], task["scope"])
        return {"dataset": spec.id, "period": task["period"], "scope": task["scope"],
                "status": row["status"] if row else None, "reason": row["reason"] if row else None}

    async def _probe_api_blank(self, spec: DatasetSpec, period: str) -> dict:
        """User 2026-10-31: the page's own query, replayed once with every option blank, 1000 per page.

        The page form refuses a blank option, so the site API itself answers
        whether one request returns all options of a day. The body is the
        component's ``queryConfig`` as the page sends it; the headers are those
        of the page's own latest request on this path (collect_one first).
        """
        import copy
        import json
        import math
        from . import paging
        templates = getattr(self.transport, "templates", None)
        path = spec.request["path"]
        if not spec.scopes:
            raise Fault("probe_needs_a_per_option_dataset", "local", unsent=True)
        if templates is None or path not in templates.items:
            raise Fault("api_probe_needs_a_page_request_first", "local", unsent=True)
        blank = {name: "" for name in spec.scopes[0]}
        probe = spec.with_page_size(1000) if "pagination" in spec.request else copy.deepcopy(spec)
        probe.scopes = [blank]
        key = probe.scope_items()[0][0]
        built = probe.build(period, blank)
        body = copy.deepcopy((built.get("set") or {}).get("queryConfig"))
        if not isinstance(body, dict) or not isinstance(body.get("data"), dict) or "pageInfo" not in body:
            raise Fault("api_probe_body_unknown", "local", unsent=True)
        body["pageInfo"].update(pageNum=1, pageSize=1000)
        request = {"transport": "fetch", "method": spec.request.get("method", "POST"), "path": path,
                   "template": path, "body": body}
        result = await self.request("sample", request, probe.response, dataset=spec.id, period=period,
                                    scope=f"apiblank.{key}", identity=self.task_identity(probe, period, key, page=1),
                                    lane=spec.source.get("lane"))
        value = json.loads(result.response.body)
        pagination = probe.request.get("pagination") or {}
        records = [r for r in (paging.get_path(value, pagination.get("records", "data.list")) or []) if isinstance(r, dict)]
        total = paging.get_path(value, pagination["total"]) if "total" in pagination else None
        record = self.samples.store(spec.id, period, result.response.body, ".json", scope=f"apiblank_{key}",
                                    acquisition="api_blank_option_probe")
        options = {name: sorted({str(r.get(name)) for r in records if name in r})[:5] for name in blank}
        return {"dataset": spec.id, "period": period, "status": value.get("status"), "records_on_page": len(records),
                "total": total, "pages_at_1000": math.ceil(total / 1000) if isinstance(total, int) else None,
                "distinct_options_on_page": {name: len({r.get(name) for r in records if name in r}) for name in blank},
                "option_examples": options, "record_fields": sorted(records[0])[:30] if records else [],
                "sample_sha256": record["sha256"]}

    async def _probe_export_blank(self, spec: DatasetSpec, command: dict) -> dict:
        """User 2026-10-31: the page's export endpoint once, every option blank or ``option`` (flat body, as legacy exported).

        With the page's own latest query on this dataset's page observed, its
        headers are reused (same page, same session). Otherwise the page's own
        ``exportData`` sends it, as legacy's browser export did: one request,
        nothing replayed. The file is kept as a sample.
        """
        import re
        from .contracts import TaskIdentity
        templates = getattr(self.transport, "templates", None)
        query_path = spec.request["path"]
        export_path = str(command.get("export_path") or "")
        if not spec.scopes or not re.fullmatch(r"/px-[a-z-]+/[A-Za-z0-9_/]+", export_path):
            raise Fault("export_probe_needs_a_per_option_dataset_and_path", "local", unsent=True)
        period = command["period"]
        option = str(command.get("option") or "")
        values = {name: option for name in spec.scopes[0]}
        body = {str(command.get("date_field") or "tdate"): period, **values}
        if templates is not None and query_path in templates.items:
            request = {"transport": "fetch", "method": "POST", "path": export_path, "template": query_path, "body": body}
        elif spec.request["transport"] == "component":
            page = spec.request
            current = page.get("set") or {}
            form = {key: option for key in ("selectValue",) if key in current}
            form.update({key: period for key in ("date",) if key in current})
            request = {"transport": "component", "method": "POST", "path": export_path, "call": "exportData",
                       "capture": "blob", "component": page["component"],
                       "match": {**(page.get("match") or {}), "exportUrl": export_path},
                       "set": {**form, "queryConfig.data": body},
                       **{key: page[key] for key in ("frame", "open_url", "menu", "prepare") if key in page}}
        else:
            raise Fault("api_probe_needs_a_page_request_first", "local", unsent=True)
        label = "exportoption" if option else "exportblank"
        identity = TaskIdentity(self.province.id, self.account_alias, spec.id,
                                {"kind": spec.period["kind"], "label": period}, values, operation="export")
        result = await self.request("sample", request, {"kind": "xlsx"}, dataset=spec.id, period=period,
                                    scope=label, identity=identity, lane=spec.source.get("lane"))
        record = self.samples.store(spec.id, period, result.response.body, result.outcome.extension,
                                    scope=label, acquisition=f"export_{'default' if option else 'blank'}_option_probe")
        return {"dataset": spec.id, "period": period, "via": request["transport"], "body": body,
                "http_status": result.response.status, "content_type": result.response.content_type,
                "bytes": len(result.response.body), "sample_sha256": record["sha256"], "sample_path": record.get("path")}

    async def _hold(self, block: dict) -> float:
        hold = self.state.read("hold", {})
        if hold.get("block_at") != block["at"]:
            hold = {"block_at": block["at"], "keepalive": bool(block.get("keepalive_allowed"))}
            self.state.write("hold", hold)
        # Unfinished sends outrank a previously allowed local hold.
        if self.ledger.unsettled() and hold["keepalive"]:
            hold.update(keepalive=False, stopped_by="unsettled_attempt")
            self.state.write("hold", hold)
        if hold["keepalive"]:
            try:
                await self.keep_session()
            except Fault as fault:
                if fault.code != "spacing_not_elapsed":
                    hold.update(keepalive=False, stopped_by=fault.code)
                    self.state.write("hold", hold)
                    self.state.event("hold_keepalive_stopped", reason=fault.code)
        self._status("blocked", block=block["reason"], hold_keepalive=hold["keepalive"])
        return 5

    def _status(self, phase: str, **fields) -> None:
        self.state.status(phase=phase, province=self.province.id, **fields)

    async def run(self, stopped: asyncio.Event, sleep=asyncio.sleep, stop_when=None, between=None) -> None:
        """``between``: callables (sync or async) run after a tick that leaves time to wait.

        Memory upkeep goes there: no request of this worker is open then. A
        fast pace never leaves a second, so they also run every
        ``UPKEEP_EVERY_SECONDS``.
        """
        self.acquire()
        last_upkeep = float("-inf")
        try:
            while not stopped.is_set():
                delay = await self.tick()
                if stop_when is not None and stop_when():
                    break
                if delay >= 1 or self.clock() - last_upkeep >= UPKEEP_EVERY_SECONDS:
                    last_upkeep = self.clock()
                    for upkeep in between or ():
                        result = upkeep()
                        if inspect.isawaitable(result):
                            await result
                try:
                    await asyncio.wait_for(stopped.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    pass
        finally:
            self.release()


def paging_first(spec: DatasetSpec) -> int:
    return spec.request["pagination"].get("first_page", 1)


def app_of(spec: DatasetSpec) -> str | None:
    """The site service a spec's requests go to: the first segment of its API path.

    Shanxi's disclosure pages, their exports and the renewal export all call
    ``/px-phbsx-retail-shop/...``; that service answered 40302 after idling
    while the announcement service kept the login alive.
    """
    segment = str(spec.request.get("path") or "").strip("/").split("/", 1)[0]
    return segment or None


def task_identity(province: str, account_alias: str, spec: DatasetSpec, period: str, scope: str = "", *,
                  page=None) -> TaskIdentity:
    """The business identity of one task, as the ledger and legacy tombstones key it.

    ``source.identity_contract`` binds it to the request actually sent:
    ``date_fields`` must carry the period, and ``dimension_fields`` (request
    path -> legacy name) names the only other parameters that identify the
    task, so UI resets such as ``tableData`` never become dimensions.
    """
    kind = spec.period["kind"]
    operation = "listing" if spec.documents is not None else (
        "export" if spec.response.get("kind") in {"xlsx", "xls", "excel", "pdf", "binary", "document"} else "query")
    dimensions = spec.scope_values(scope)
    rule = spec.source.get("identity_contract", {})
    if rule:
        if "body" in rule:
            # A page call has no request body of its own: the contract carries
            # the plaintext body the legacy queue keyed (Shanxi native lane).
            from .spec import render
            from . import periods as _periods
            values = {**_periods.variables("day" if kind == "snapshot" else kind, period), "scope": dimensions}
            body = render(rule["body"], values)
            data = body if rule.get("request_envelope") == "flat" else body["data"]
        else:
            data = spec.build(period, dimensions)
            for key in rule.get("request_data_path", ["body"]):
                data = data[key]
        fields = rule.get("date_fields")
        if not isinstance(fields, list) or any(data.get(field) != period for field in fields):
            raise Fault("identity_period_binding_changed", "local")
        if "dimension_fields" in rule:
            names = rule["dimension_fields"]
            if not isinstance(names, dict) or any(path not in data for path in names):
                raise Fault("identity_dimension_binding_changed", "local")
            dimensions = {name: data[path] for path, name in names.items()}
        else:
            dimensions = {k: v for k, v in data.items() if k not in fields}
    if page is None and rule.get("fixed_page") is not None:
        page = rule["fixed_page"]  # an unpaged legacy request still recorded its page
    elif page is not None:
        actual_size = spec.request.get("pagination", {}).get("page_size")
        if rule.get("page_size") is not None and actual_size is not None and rule["page_size"] != actual_size:
            raise Fault("identity_page_size_binding_changed", "local")
        size = rule.get("page_size", actual_size)
        if size is not None:
            if type(size) is not int or size < 1:
                raise Fault("identity_page_size_binding_changed", "local")
            dimensions = {**dimensions, "_page_size": size}
    return TaskIdentity(province, account_alias, spec.id, {"kind": kind, "label": period}, dimensions, page, operation)
