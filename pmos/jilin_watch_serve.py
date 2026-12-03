"""吉林监听子进程。

这个模块是 disclosure-watch 与吉林发布目录之间的窄协议边界。监听模式不
消费采集任务身份，也不写 ``original``；每次 ``look`` 只查第 1 页，并把
结果按 JSONL 回送。浏览器实现只在 :func:`run` 中组装，协议层可以用脱敏
假后端离线测试。
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import replace
from functools import partial
import hashlib
import inspect
import json
import os
from pathlib import Path
import signal
import sys
import threading
import time
import uuid
import fcntl
from urllib.parse import urlsplit

from . import platform, production, production_jilin_filter_trial as filter_trials
from .engine import Engine
from .faults import Fault, DriverLost
from .paging import get_path
from .province import Province
from .production_accounting import ProductionLog, initialize_accounting
from .state import StateStore

SCHEMA = "jilin-watch/1"
RATE_LIMIT_STATUSES = frozenset({403, 412, 429})
UNSENT_REASONS = frozenset({
    "jilin_menu_leaf_not_loaded", "jilin_native_date_picker_missing", "jilin_date_unselectable",
    "jilin_native_date_picker_disabled", "jilin_native_date_view_not_ready",
    "jilin_report_view_not_ready", "jilin_category_tree_not_loaded",
})
PROTECTION_TEXT = ("访问频繁", "访问过于频繁", "请求过于频繁", "请求太频繁", "too many requests")
AUTH_TEXT = ("登录", "验证码", "未登录", "登录失效", "会话过期", "会话已注销", "请重新登录")
BODY_LIMIT = 64 * 1024 * 1024
CATEGORIES = ("local", "network", "site_data", "permission", "auth", "rate_limit", "unknown")
AUTH_REASONS = frozenset({
    "observation_http_401", "observation_login_route", "observation_login_form",
    "observation_captcha", "observation_logout", "observation_business_unauthenticated",
    "production_auth_html",
})
RATE_LIMIT_REASONS = frozenset({
    "observation_http_403", "observation_http_412", "observation_http_429",
    "observation_rate_limited",
})
PERMISSION_REASONS = frozenset({"observation_business_denied"})
PROTECTION_REASONS = AUTH_REASONS | RATE_LIMIT_REASONS | PERMISSION_REASONS


def _protection_category(reason=None, status=None, category=None):
    """Return the explicit watch blocking category, never by substring guessing."""
    if reason in AUTH_REASONS or status == 401 or category == "auth":
        return "auth"
    if reason in RATE_LIMIT_REASONS or status in RATE_LIMIT_STATUSES or category == "rate_limit":
        return "rate_limit"
    if reason in PERMISSION_REASONS or category == "permission":
        return "permission"
    return None


def _refused(reason: str) -> dict:
    """The startup wire response is always machine-readable."""
    return {"schema": SCHEMA, "ready": False, "refused": str(reason)[:200]}


def _release_identity(province) -> tuple[str, str]:
    """Read the immutable release metadata without consulting production state."""
    root = Path(province.directory).resolve().parent.parent
    release = root.name
    commit = "unknown"
    metadata = root / "RELEASE.json"
    try:
        value = json.loads(metadata.read_text(encoding="utf-8"))
        if isinstance(value, dict) and isinstance(value.get("commit"), str):
            commit = value["commit"][:12]
    except (OSError, ValueError, TypeError):
        pass
    return release, commit


def _watch_spec_allowed(spec) -> bool:
    """Only independently enabled, dated, non-alias leaves are watchable."""
    if spec is None or spec.status != "enabled" or spec.period.get("kind") != "day":
        return False
    source = spec.source if isinstance(spec.source, dict) else {}
    if source.get("alias_of") or source.get("moved") or source.get("removed"):
        return False
    if getattr(spec, "alias_of", None) or getattr(spec, "moved", False) or getattr(spec, "removed", False):
        return False
    return True


def _text(value) -> str:
    return value if isinstance(value, str) else "" if value is None else str(value)


def _business_status(reply: dict) -> str | None:
    value = reply.get("business_status")
    return str(value) if value is not None else None


def classify_reply(reply: dict) -> dict:
    """Normalize a child reply and decide whether it is a shared protection.

    The returned object deliberately contains no response body.  A ``block`` is
    a request to the caller to stop both the listener and collector; this
    function never writes ``state/block.json`` itself.
    """
    if not isinstance(reply, dict):
        return {"outcome": "unknown", "category": "unknown", "reason": "reply_invalid",
                "block": False, "sent": False, "business_status": None}
    result = dict(reply)
    sent = result.get("sent") is True
    result["sent"] = sent
    status = result.get("http_status") if type(result.get("http_status")) is int else None
    business = _business_status(result)
    result["business_status"] = business
    reason = _text(result.get("reason")) or None
    message = _text(result.get("message"))
    outcome = result.get("outcome") if result.get("outcome") in ("success", "empty", "failed", "unknown") else "unknown"
    result["outcome"] = outcome
    protection = _protection_category(reason, status, result.get("category"))
    if protection is None:
        if (business in platform.AUTH_STATUS or result.get("login_page") or result.get("captcha")
                or any(text in message for text in AUTH_TEXT) or platform.AUTH_TEXT.search(message)):
            protection = "auth"
        elif (business in platform.RATE_LIMIT_STATUS or result.get("rate_limit")
                or any(text in message.lower() for text in PROTECTION_TEXT) or platform.RATE_LIMIT_TEXT.search(message)):
            protection = "rate_limit"
        elif business in platform.PERMISSION_STATUS or "无权限" in message or "无权访问" in message:
            protection = "permission"
    if protection is not None:
        fallback = {"auth": "auth_expired", "rate_limit": "rate_limited", "permission": "permission_denied"}
        result.update(category=protection, reason=reason or fallback[protection], block=True)
        return result
    if business == "5030" and status in (None, 200) and "暂不可用" in message:
        result.update(category="site_data", reason="site_service_unavailable", block=False, outcome="failed")
        return result
    if "稍后再试" in message:
        result.update(category="rate_limit", reason=reason or "rate_limited", block=True)
        return result
    if not sent:
        result.update(category="local", reason=reason or "jilin_watch_unsent", block=False)
        return result
    if outcome == "failed":
        category = result.get("category") if result.get("category") in CATEGORIES else "site_data"
        result.update(category=category, reason=reason or "watch_failed", block=False)
        return result
    if outcome == "unknown":
        # Unknown is retained for review, but one unknown must never stop the
        # collector.  Shared protection signals were handled above.
        result.update(category=result.get("category") if result.get("category") in CATEGORIES else "unknown",
                      reason=reason or "watch_unknown", block=False)
        return result
    result.update(category=result.get("category") if result.get("category") in CATEGORIES else "local",
                  reason=reason, block=False)
    return result


def _json_line(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _maybe_await(value):
    return inspect.isawaitable(value)


def _gate_close_reason(gate):
    if gate.closed or gate.refusal or gate.blocked:
        return gate.reason or gate.refusal or "production_gate_blocked"
    return None


async def _readline_or_close(service: "WatchServe", gate):
    """Read one pipe line without making SIGTERM wait on a blocking read.

    ``asyncio.to_thread`` cancellation does not interrupt a file object's
    ``readline``.  A short-lived daemon reader lets the owning loop observe the
    close event immediately; the daemon is harmless if its parent pipe remains
    open during process teardown.
    """
    loop = asyncio.get_running_loop()
    lines = asyncio.Queue(maxsize=1)

    def read_one():
        try:
            value = sys.stdin.readline()
        except Exception:
            value = ""
        with suppress(RuntimeError):
            loop.call_soon_threadsafe(lines.put_nowait, value)

    threading.Thread(target=read_one, name="jilin-watch-stdin", daemon=True).start()
    line_task = asyncio.create_task(lines.get())
    close_task = asyncio.create_task(service._close_event.wait())
    gate_task = asyncio.create_task(gate.stopped.wait())
    tasks = (line_task, close_task, gate_task)
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        if close_task in done or gate_task in done:
            return None
        return line_task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


class WatchServe:
    """Protocol service over an injected synchronous or asynchronous backend."""

    def __init__(self, province, args, *, backend=None, instance=None):
        self.province = province
        self.args = args
        self.backend = backend
        self.instance = Path(instance or getattr(province, "instance", lambda: Path(args.out_dir).parent)())
        self.out_dir = Path(args.out_dir).expanduser().resolve()
        self.out_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.closed = False
        self._signal_requested = False
        self._fatal_reason = None
        self._lock = asyncio.Lock()
        self._close_event = asyncio.Event()

    def install_signal_handlers(self):
        def handler(_signum, _frame):
            self._signal_requested = True
            # The owning event loop performs the orderly close.  Calling an
            # async backend here would race an in-flight look and release the
            # worker lock before its request has settled.
            self._close_event.set()
        signal.signal(signal.SIGTERM, handler)
        if hasattr(signal, "SIGINT"):
            signal.signal(signal.SIGINT, handler)

    def _store_body(self, reply: dict) -> dict:
        """Copy a backend body into the private handoff directory, if present."""
        body = reply.pop("_body", None)
        if body is None:
            return reply
        if isinstance(body, str):
            body = body.encode()
        if not isinstance(body, (bytes, bytearray)) or len(body) > BODY_LIMIT:
            reply["outcome"], reply["reason"] = "unknown", "watch_body_invalid"
            return reply
        raw = bytes(body)
        digest = hashlib.sha256(raw).hexdigest()
        path = self.out_dir / f"{digest}.json"
        temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        temporary.write_bytes(raw)
        os.chmod(temporary, 0o600)
        temporary.replace(path)
        reply.update(body_path=path.name, body_sha256=digest, extension=reply.get("extension", ".json"))
        return reply

    def _block(self, result: dict):
        callback = getattr(self.backend, "block", None)
        if result.get("block") and callback is not None:
            callback(result.get("reason") or "watch_protection", result)
        if result.get("block"):
            # Let the protocol loop perform one orderly close after emitting
            # this reply.  Closing from inside the response handler can release
            # the browser owner while the gate still has callbacks in flight.
            self._signal_requested = True
            self._close_event.set()

    def _handle_reply(self, message: dict, reply: dict, started_at: float) -> dict:
        finished_at = time.time()
        result = classify_reply({**reply, "id": message.get("id")})
        result.setdefault("started_at", started_at)
        result.setdefault("finished_at", finished_at)
        result = self._store_body(result)
        self._block(result)
        if result.get("outcome") == "unknown" and not result.get("block"):
            # Unknown responses are never retried by the child.  End this
            # borrowing session explicitly so the coordinator can review it.
            self._fatal_reason = "watch_unknown"
            self._close_event.set()
        return result

    @property
    def fatal_reason(self):
        return self._fatal_reason

    def fatal_reply(self, reason: str, category: str = "unknown", *, cause=None) -> dict:
        """Return the terminal wire event used when the browser is unusable."""
        self._signal_requested = True
        reply = {"schema": SCHEMA, "fatal": str(reason)[:200], "category": category}
        if cause:
            reply["reason"] = str(cause)[:200]
        return reply

    async def _handle_async(self, message: dict, awaitable, started_at: float):
        reply = await awaitable
        return self._handle_reply(message, reply, started_at)

    def handle(self, message: dict):
        if self.closed:
            return {"error": "watch_closed"}
        op = message.get("op") if isinstance(message, dict) else None
        if op == "look":
            if message.get("page", 1) != 1:
                return {"id": message.get("id"), "outcome": "failed", "sent": False,
                        "category": "local", "reason": "jilin_watch_page_one_only", "block": False}
            if self.backend is None:
                raise RuntimeError("watch_backend_missing")
            started_at = time.time()
            value = self.backend.look({**message, "page": 1})
            if _maybe_await(value):
                return self._handle_async(message, value, started_at)
            return self._handle_reply(message, value, started_at)
        if op == "check":
            if self.backend is None:
                return {"session": "unknown", "page": "missing", "detail": "backend_missing"}
            return self.backend.check()
        if op == "close":
            return self.close()
        return {"error": "watch_operation_invalid", "op": op}

    def close(self):
        if self.closed:
            return {"closed": True}
        self.closed = True
        if self.backend is None:
            return {"closed": True}
        result = self.backend.close()
        if _maybe_await(result):
            async def finish():
                await result
                return {"closed": True}
            return finish()
        return {"closed": True}


def _worker_lock_path(province, args) -> Path:
    instance = Path(getattr(province, "instance", lambda: Path(args.out_dir).parent)())
    return instance / "state" / ".worker.lock"


@contextmanager
def _direct_locks(province, args):
    """Acquire both PMOS locks without waiting; release them on every exit."""
    from .browser.observation import province_owner
    lock = _worker_lock_path(province, args)
    if not lock.is_file() or lock.is_symlink():
        raise ValueError("worker_lock_missing")
    descriptor = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("worker_lock_held") from None
        owner = province_owner("jilin") if not isinstance(province, str) else nullcontext()
        with owner:
            yield descriptor
    finally:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)


def serve_stdio(province, args, *, backend_factory=None, stdin=None, stdout=None) -> int:
    """Run the synchronous JSONL protocol, primarily for offline fixtures.

    A real child uses :func:`run`; this helper still performs the non-blocking
    worker-lock check before constructing a backend, which makes it useful for
    protocol tests and safe startup refusal.
    """
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    # Offline callers pass a real temporary Province or a string.  The latter
    # is accepted only for protocol fixtures; production always uses run().
    close_reply = None
    try:
        lock_context = _direct_locks(province, args)
        with lock_context:
            backend = backend_factory() if backend_factory is not None else None
            service = WatchServe(province, args, backend=backend)
            service.install_signal_handlers()
            for line in stdin:
                fatal = getattr(service, "fatal_reason", None)
                if (getattr(service, "closed", False) is True or getattr(service, "_signal_requested", False) is True
                        or isinstance(fatal, str) and fatal):
                    break
                if not line.strip():
                    continue
                try:
                    message = json.loads(line)
                    if not isinstance(message, dict):
                        raise ValueError("request_not_object")
                    reply = service.handle(message)
                    if _maybe_await(reply):
                        reply = asyncio.run(reply)
                    if not (isinstance(message, dict) and message.get("op") == "close"):
                        stdout.write(_json_line(reply) + "\n")
                        stdout.flush()
                    if isinstance(service.fatal_reason, str) and service.fatal_reason:
                        stdout.write(_json_line(service.fatal_reply(service.fatal_reason, "unknown")) + "\n")
                        stdout.flush()
                        break
                    if message.get("op") == "close":
                        close_reply = reply
                        break
                except (ValueError, TypeError, json.JSONDecodeError) as exc:
                    stdout.write(_json_line({"error": type(exc).__name__ + ":" + str(exc)[:120]}) + "\n")
                    stdout.flush()
            if not getattr(service, "closed", False):
                reply = service.close()
                if _maybe_await(reply):
                    reply = asyncio.run(reply)
                close_reply = reply
        if close_reply is not None:
            # The real service writes this after CDP/ownership cleanup; keep
            # the fixture's wire ordering identical.
            stdout.write(_json_line(close_reply) + "\n")
            stdout.flush()
    except (OSError, RuntimeError, ValueError, Fault) as exc:
        reason = "worker_lock_held" if str(exc) == "province_browser_already_owned" else str(exc)
        stdout.write(_json_line(_refused(reason)) + "\n")
        stdout.flush()
        return 2
    return 0


class _ProductionWatchBackend:
    def __init__(self, province, args, engine, page, gate, navigation, playwright):
        self.province, self.args, self.engine = province, args, engine
        self.page, self.gate, self.navigation, self.playwright = page, gate, navigation, playwright
        self._fatal_reason = None

    @property
    def fatal(self):
        return self._fatal_reason

    async def _wait_spacing(self, lane):
        if reason := _gate_close_reason(self.gate):
            return reason
        delay = self.engine.spacing_wait("watch", lane)
        if delay and not self.gate.user_stop.is_set():
            limit = self.engine.policy.interval(lane) + 0.05
            tasks = [asyncio.create_task(event.wait()) for event in (self.gate.stopped, self.gate.user_stop)]
            try:
                await asyncio.wait(tasks, timeout=min(delay + 0.01, limit), return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        return _gate_close_reason(self.gate) or ("production_interrupted" if self.gate.user_stop.is_set() else None)

    def _default_reset_failed(self, reply):
        reason = production.JILIN_WATCH_DEFAULT_RESET_UNVERIFIED
        if not _gate_close_reason(self.gate):
            self.gate.stop(reason, block=False)
        reply.pop("_body", None)
        return {**reply, "outcome": "failed", "category": "local", "reason": reason}

    def _finish_default_reset(self, dataset, reset_plan, reply):
        reply["sent"] = self.gate.target_sent
        if reply["outcome"] in ("success", "empty"):
            if not reply["sent"] or _gate_close_reason(self.gate) or self.engine.state.blocked():
                return self._default_reset_failed(reply)
            try:
                filter_trials.reset_default(self.engine, dataset, reset_plan)
            except (OSError, ValueError):
                return self._default_reset_failed(reply)
            reply["default_reset"] = True
        elif (reply["outcome"] == "failed" and reply["reason"] not in production.DEFERRED
              and not classify_reply(reply)["block"]):
            return self._default_reset_failed(reply)
        return reply

    async def look(self, message):
        dataset, period = message.get("dataset"), message.get("period")
        if not isinstance(dataset, str) or not isinstance(period, str) or message.get("page", 1) != 1:
            return {"sent": False, "outcome": "failed", "reason": "jilin_watch_request_invalid"}
        if self.engine.state.blocked():
            return {"sent": False, "outcome": "failed", "reason": "province_blocked"}
        spec = self.province.datasets().get(dataset)
        if (not _watch_spec_allowed(spec)
                or self.engine.ledger._is_retired(dataset)):
            return {"sent": False, "outcome": "failed", "reason": "jilin_watch_dataset_unavailable"}
        try:
            request, sized, reset_plan = production.jilin_watch_page_request(self.engine, spec, period)
        except Fault as fault:
            reply = {"sent": False, "outcome": "failed", "category": "local", "reason": fault.code}
            if fault.code == production.JILIN_WATCH_DEFAULT_RESET_UNVERIFIED:
                return self._default_reset_failed(reply)
            return reply
        lane = request["_production_lane"]
        if reason := await self._wait_spacing(lane):
            return {"sent": False, "outcome": "failed", "category": "local", "reason": reason}
        previous = self.engine.ledger.last_attempt("watch")
        started_at = self.engine.clock()
        decoder = partial(production.jilin_watch_default_response, sized, period) if reset_plan is not None else None
        try:
            result = await self.engine.request("watch", request, sized.response, dataset=dataset, period=period,
                                               lane=lane, response_decoder=decoder)
        except Fault as fault:
            reply = {"sent": not fault.unsent, "outcome": "unknown" if fault.category == "network" else "failed",
                     "http_status": fault.http_status, "business_status": fault.business_status,
                     "category": fault.category, "reason": fault.code, "message": fault.detail.get("message")}
        except DriverLost:
            self._fatal_reason = "driver_lost"
            reply = {"sent": True, "outcome": "unknown", "category": "unknown", "reason": "driver_lost"}
        else:
            try:
                payload = json.loads(result.response.body)
                pagination = spec.request["pagination"]
                rows = get_path(payload, pagination["records"])
                decoded = {"records": len(rows) if isinstance(rows, list) else 0,
                           "total": get_path(payload, pagination["total"])}
            except (ValueError, TypeError):
                decoded = {}
            reply = {"sent": True, "outcome": "empty" if result.outcome.result == "empty" else "success",
                     "http_status": result.response.status, "business_status": result.outcome.business_status,
                     "decoded": decoded, "leaf_default": None,
                     "leaf_default_reason": "production_gate_does_not_expose_default_query_fact",
                     "_body": result.response.body, "extension": result.outcome.extension}
        finished_at = self.engine.clock()
        attempt = self.engine.ledger.last_attempt("watch")
        if (attempt is not None and (previous is None or attempt["id"] > previous["id"])
                and (attempt["dataset"], attempt["period"], attempt["scope"]) == (dataset, period, "")):
            reply["attempt_id"] = attempt["id"]
            started_at = attempt["started_at"]
            if attempt["finished_at"] is not None:
                finished_at = attempt["finished_at"]
            if reset_plan is not None:
                reply = self._finish_default_reset(dataset, reset_plan, reply)
        elif reply["outcome"] in ("failed", "unknown"):
            reply["sent"] = False
        return {**reply, "started_at": started_at, "finished_at": finished_at}

    async def check(self):
        if self.page.is_closed():
            self._fatal_reason = "page_missing"
            return {"session": "unknown", "page": "missing", "detail": "page_closed"}
        try:
            parsed = urlsplit(self.page.url)
            if f"{parsed.scheme}://{parsed.netloc}" != self.province.origin:
                return {"session": "auth_expired", "page": "ready", "detail": "page_left_origin"}
            routes = self.province.browser_config().get("login_routes", ["#/outNet", "#/login", "/login", "/signin"])
            current = (parsed.path.lower(), "#" + parsed.fragment.split("?", 1)[0].lower())
            if any(value == str(route).lower() or value.startswith(str(route).lower().rstrip("/") + "/")
                       for value in current for route in routes):
                return {"session": "auth_expired", "page": "ready", "detail": "login_route"}
            from .browser.session import visible_logout
            reason = await visible_logout(self.page)
            if reason:
                return {"session": "auth_expired", "page": "ready", "detail": reason}
        except Exception as exc:
            return {"session": "unknown", "page": "unknown", "detail": type(exc).__name__}
        return {"session": "logged_in", "page": "ready"}

    async def close(self):
        try:
            await asyncio.wait_for(self.gate.wait_idle(), timeout=60)
        except asyncio.TimeoutError:
            # The outer gate context will mark the still-active request as
            # unknown; do not release the owner lock while it is in flight.
            self.gate.stop("watch_close_timeout", block=False)
        finally:
            pass

    def block(self, reason, _result):
        # Only protection categories reach this callback.
        category = (_result or {}).get("category", "unknown")
        if not self.engine.state.blocked():
            self.engine.state.block(reason, category=category, keepalive_allowed=False)


class _WatchProductionLog(ProductionLog):
    """Production request facts for a watch run, without a collection handoff."""

    def _business(self, record):
        db, now = self.ledger.db, self.ledger.clock()
        key = (self.run, record["sequence"])
        event, outcome = record["event"], record.get("outcome")
        reason = record.get("reason")
        try:
            db.execute("BEGIN IMMEDIATE")
            if event == "business_request":
                db.execute("UPDATE production_budget SET used=used+1")
                db.execute("INSERT INTO production_requests VALUES(?,?,?,?,NULL,1,'pending',?,?,NULL,NULL)",
                           (*key, self.attempt, now, record["method"], record["path"]))
            elif event == "business_aborted":
                db.execute("INSERT INTO production_requests VALUES(?,?,?,?,?,0,'not_sent',?,?,NULL,?)",
                           (*key, self.attempt, now, now, record.get("method"), record.get("path"), reason))
            else:
                charged = int(outcome != "unavailable")
                changed = db.execute(
                    "UPDATE production_requests SET ended_at=?,charged=?,outcome=?,http_status=?,reason=? "
                    "WHERE run=? AND sequence=? AND outcome='pending'",
                    (now, charged, outcome, record.get("http_status"), reason, *key))
                if changed.rowcount != 1:
                    raise ValueError("watch_production_request_fact_missing")
                if not charged:
                    db.execute("UPDATE production_budget SET used=MAX(0,used-1)")
                elif record.get("http_status") is not None:
                    db.execute("DELETE FROM production_retry")
            db.execute("COMMIT")
        except Exception:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise ValueError("watch_production_request_ledger_write_failed") from None


async def _run_production(province: Province, args) -> int:
    instance = province.instance()
    state = StateStore(instance / "state")
    blocked = state.blocked()
    if blocked:
        print(_json_line({"schema": SCHEMA, "ready": False, "refused": "blocked:" + str(blocked.get("reason", "unknown"))}), flush=True)
        return 2
    if not (0.2 <= float(args.response_interval) < float("inf")):
        raise ValueError("watch_response_interval_invalid")
    from .browser.observation import province_owner
    from .cli import _production_page, _stop_event
    from .production import ProductionGate, ProductionTransport
    from .browser.sampling import ComponentSampler, guard_browser
    from .browser.jilin_navigation import JilinNavigation
    policy = replace(province.policy, response_interval_seconds=float(args.response_interval))
    province = replace(province, policy=policy)
    playwright = page = engine = gate = None
    close_reply = None
    exit_code = 0
    with province_owner("jilin"):
        try:
            engine = Engine(province, None, instance=instance, account_alias="jilin-watch", watch_mode=True)
            try:
                engine.acquire()
            except RuntimeError:
                print(_json_line({"schema": SCHEMA, "ready": False, "refused": "worker_lock_held"}), flush=True)
                return 2
            playwright, page = await _production_page(province)
            initialize_accounting(engine.ledger)
            log = _WatchProductionLog(engine.ledger, uuid.uuid4().hex)
            paths = frozenset(s.request.get("path") for s in province.datasets().values() if s.request.get("path"))
            from .recon import _background_paths, _telemetry_paths
            gate = ProductionGate(page, engine, log, _stop_event(), dataset_paths=paths,
                                  background_paths=_background_paths(province), telemetry_paths=_telemetry_paths(province))
            protection = PROTECTION_REASONS
            def watch_block(reason):
                category = _protection_category(reason)
                if category is not None:
                    self_state = engine.state
                    self_state.block(reason, category=category, keepalive_allowed=False)
            gate._block = watch_block
            original_stop = gate.stop
            def watch_stop(reason, *, block=True, source="page_guard", complete_failure=False):
                return original_stop(reason, block=block and reason in protection, source=source, complete_failure=complete_failure)
            gate.stop = watch_stop
            native = ComponentSampler(page, province, gate)
            navigation = JilinNavigation(page, province, gate)
            native.select_frame = navigation.ensure_frame
            native.before_call = navigation.prepare_filters
            engine.transport = ProductionTransport(native, gate, navigation)
            backend = _ProductionWatchBackend(province, args, engine, page, gate, navigation, playwright)
            service = WatchServe(province, args, backend=backend, instance=instance)
            service.install_signal_handlers()
            # A watch must never announce readiness for a stale/login page.
            # This is a read-only check and deliberately does not attempt a
            # login or navigation.
            session = await backend.check()
            if session.get("page") == "missing":
                print(_json_line(_refused("page_missing")), flush=True)
                return 2
            if session.get("session") != "logged_in":
                print(_json_line(_refused("auth_expired")), flush=True)
                return 2
            release, commit = _release_identity(province)
            async with guard_browser(page, gate), gate:
                print(_json_line({"schema": SCHEMA, "ready": True, "pid": os.getpid(), "release": release,
                                  "commit": commit, "_production_page": "existing_unique_work_page"}), flush=True)
                while not service.closed:
                    if reason := _gate_close_reason(gate):
                        print(_json_line(service.fatal_reply("watch_gate_closed", "local", cause=reason)), flush=True)
                        exit_code = 1
                        break
                    if service._signal_requested:
                        break
                    line = await _readline_or_close(service, gate)
                    if _gate_close_reason(gate):
                        continue
                    if not line:
                        break
                    if not line.strip():
                        continue
                    try:
                        message = json.loads(line)
                        if not isinstance(message, dict):
                            raise ValueError("request_not_object")
                        reply = service.handle(message)
                        if _maybe_await(reply):
                            reply = await reply
                        if message.get("op") == "close":
                            close_reply = reply
                        else:
                            print(_json_line(reply), flush=True)
                            if (message.get("op") == "look" and not _gate_close_reason(gate)
                                    and (reply.get("block") or reply.get("reason") == "province_blocked")):
                                gate.stop(reply["reason"], block=False)
                    except (ValueError, TypeError) as exc:
                        print(_json_line({"error": type(exc).__name__ + ":" + str(exc)[:120]}), flush=True)
                    if _gate_close_reason(gate):
                        continue
                    if backend.fatal or service.fatal_reason:
                        reason, category = ((backend.fatal, "driver") if backend.fatal else (service.fatal_reason, "unknown"))
                        print(_json_line(service.fatal_reply(reason, category)), flush=True)
                        exit_code = 1
                        break
                if not service.closed:
                    reply = service.close()
                    if _maybe_await(reply):
                        reply = await reply
                    close_reply = reply
        finally:
            # Disconnect CDP before releasing either ownership lock.  This
            # prevents the collector from taking the lock while callbacks from
            # the borrowed page are still attached.
            if playwright is not None:
                with suppress(Exception):
                    await playwright.stop()
            if engine is not None and engine._lock_fd is not None:
                engine.release()
    # The province owner is released by the surrounding context before this
    # reply is emitted. A new borrower can therefore observe the closed event
    # only after both ownership locks are actually free.
    if close_reply is not None:
        print(_json_line(close_reply), flush=True)
    return exit_code


def run(province: Province, args) -> int:
    """CLI entry point.  It is intentionally the only production launcher."""
    try:
        return asyncio.run(_run_production(province, args))
    except (OSError, RuntimeError, ValueError, Fault) as exc:
        # Startup refusals are part of the JSONL contract; do not force the
        # parent listener to scrape stderr for a lock/auth/page reason.
        reason = "worker_lock_held" if str(exc) == "province_browser_already_owned" else str(exc)
        print(_json_line(_refused(reason)), flush=True)
        return 2


__all__ = ["SCHEMA", "WatchServe", "classify_reply", "serve_stdio", "run"]
