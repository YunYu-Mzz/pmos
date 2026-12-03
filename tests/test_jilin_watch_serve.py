"""Offline tests for the Jilin watch-serve protocol.

All backends in this module are fakes.  These tests never attach a browser,
send a request, or touch a production instance.
"""
from __future__ import annotations

import asyncio
import fcntl
import io
import json
import os
from contextlib import asynccontextmanager, redirect_stdout
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace

from pmos.engine import Engine
from pmos.faults import Fault
from pmos.production_accounting import initialize_accounting
from pmos.province import Province
from pmos.validate import Response

from pmos import jilin_watch_serve as watch
from observation_helpers import Page, Request as NativeRequest, Response as NativeResponse, Route


PROTECTION_CASES = [(reason, category) for category, reasons in (
    ("auth", watch.AUTH_REASONS), ("rate_limit", watch.RATE_LIMIT_REASONS), ("permission", watch.PERMISSION_REASONS))
    for reason in sorted(reasons)]


class JilinWatchReplyClassificationTests(unittest.TestCase):
    def assert_classified(self, reply, **expected):
        result = watch.classify_reply(reply)
        for key, value in expected.items():
            self.assertEqual(result.get(key), value, key)
        return result

    def test_service_unavailable_is_answered_failure_without_block(self):
        result = self.assert_classified(
            {"sent": True, "outcome": "failed", "http_status": 200, "business_status": "5030",
             "message": "该服务暂不可用，请稍后再试！"},
            outcome="failed", category="site_data", reason="site_service_unavailable",
            block=False, sent=True, business_status="5030")
        self.assertEqual(result["reason"], "site_service_unavailable")

    def test_protection_statuses_block(self):
        for status in (403, 412, 429):
            with self.subTest(status=status):
                self.assert_classified(
                    {"sent": True, "outcome": "failed", "http_status": status, "business_status": "200"},
                    outcome="failed", category="rate_limit", block=True, sent=True)

    def test_explicit_protection_reason_categories(self):
        for reason, category in PROTECTION_CASES:
            for sent in (True, False):
                with self.subTest(reason=reason, sent=sent):
                    self.assert_classified({"sent": sent, "outcome": "failed", "reason": reason},
                                           block=True, sent=sent, category=category)

    def test_unsent_target_preserves_protection_from_an_already_answered_companion(self):
        for evidence, category in (({"business_status": "401"}, "auth"),
                                   ({"message": "未授权"}, "auth"),
                                   ({"http_status": 412}, "rate_limit"),
                                   ({"business_status": "429"}, "rate_limit"),
                                   ({"business_status": "40302"}, "permission"),
                                   ({"business_status": "5030", "message": "访问频繁，服务暂不可用"}, "rate_limit")):
            with self.subTest(evidence=evidence):
                self.assert_classified({"sent": False, "outcome": "failed", **evidence},
                                       category=category, block=True, sent=False)

    def test_auth_status_and_login_page_block(self):
        self.assert_classified(
            {"sent": True, "outcome": "failed", "http_status": 401, "business_status": "401"},
            outcome="failed", category="auth", block=True, sent=True)
        self.assert_classified(
            {"sent": True, "outcome": "unknown", "http_status": 200, "login_page": True},
            outcome="unknown", category="auth", block=True, sent=True)

    def test_unknown_is_recorded_without_block(self):
        self.assert_classified(
            {"sent": True, "outcome": "unknown", "http_status": 200, "business_status": "200"},
            outcome="unknown", category="unknown", block=False, sent=True)

    def test_unsent_local_readiness_failures_do_not_block(self):
        for reason in ("jilin_menu_leaf_not_loaded", "jilin_native_date_picker_missing", "jilin_date_unselectable"):
            with self.subTest(reason=reason):
                self.assert_classified(
                    {"sent": False, "outcome": "failed", "reason": reason},
                    outcome="failed", category="local", reason=reason, block=False, sent=False)

    def test_unknown_ends_the_borrowing_session_without_a_block(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            backend = FakeWatchBackend(reply={"sent": True, "outcome": "unknown", "http_status": 200})
            (root / "state").mkdir(parents=True)
            args = type("Args", (), {"out_dir": root / "out", "response_interval": 0.2,
                                      "approval": "算了先监控吧，先不采集了"})()
            service = watch.WatchServe("jilin", args, backend=backend)
            reply = service.handle({"op": "look", "id": "w-unknown", "dataset": "JL242",
                                    "period": "2026-12-02", "page": 1})
            self.assertEqual(reply["outcome"], "unknown")
            self.assertEqual(service.fatal_reason, "watch_unknown")
            self.assertFalse(reply["block"])


class _WatchClock:
    def __init__(self):
        self.value = 1_800_000_000.0

    def __call__(self):
        return self.value

    def advance(self, seconds=1.0):
        self.value += seconds


class _WatchTransport:
    """Minimal transport that emits the same production facts as a gate."""

    def __init__(self, log, clock):
        self.log = log
        self.clock = clock
        self.sequence = 0

    async def send(self, request):
        self.sequence += 1
        sequence = self.sequence
        self.log.attempt = request["_pmos_attempt"]
        fields = {"event": "business_request", "sequence": sequence,
                  "method": "POST", "path": "/px-watch/JL242"}
        self.log.append(fields)
        self.clock.advance()
        response = Response(200, "application/json", b'{"status":0,"data":{"records":[{"v":1}],"total":1}}')
        self.log.append({"event": "business_response", "sequence": sequence,
                         "outcome": "finished", "http_status": response.status,
                         "reason": None})
        return response


class _WatchProvince(Province):
    pass


def _watch_province(root: Path) -> Province:
    directory = root / "provinces" / "jilin"
    (directory / "datasets").mkdir(parents=True)
    (directory / "datasets" / "JL242.json").write_text(json.dumps({
        "id": "JL242", "name": "夹具", "status": "enabled",
        "period": {"kind": "day", "start": "2026-01-01", "end": "today"},
        "request": {"transport": "fetch", "method": "POST", "path": "/px-watch/JL242",
                     "body": {"date": "{date}"},
                     "pagination": {"page": "page", "page_size": 20, "first_page": 1,
                                     "records": "data.records", "total": "data.total"}},
        "response": {"kind": "json"}, "source": {"menu_path": ["夹具"]}
    }, ensure_ascii=False), encoding="utf-8")
    (directory / "province.json").write_text(json.dumps({
        "id": "jilin", "name": "吉林夹具", "origin": "https://offline.jilin.invalid",
        "policy": {"response_interval_seconds": 0.2, "request_timeout_seconds": 45,
                    "renew_after_idle_seconds": 120, "probe_after_idle_seconds": 60},
        "browser": {}, "session": {}
    }, ensure_ascii=False), encoding="utf-8")
    return Province.load("jilin", root / "provinces")


class FakeWatchBackend:
    def __init__(self, *, reply=None):
        self.reply = reply or {"sent": True, "outcome": "success", "http_status": 200,
                               "business_status": "200", "records": [], "total": 0}
        self.closed = False
        self.requests = []

    def look(self, message):
        self.requests.append(message)
        return {"id": message.get("id"), **self.reply}

    def check(self):
        return {"session": "logged_in", "page": "ready"}

    def close(self):
        self.closed = True
        return {"closed": True}


class JilinWatchServeTests(unittest.TestCase):
    def make_args(self, root: Path):
        (root / "state").mkdir(parents=True, exist_ok=True)
        (root / "state" / ".worker.lock").touch()
        return type("Args", (), {"out_dir": root / "out", "response_interval": 0.2,
                                  "approval": "算了先监控吧，先不采集了"})()

    def test_stdio_is_serial_and_does_not_write_collection_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            backend = FakeWatchBackend(reply={"sent": True, "outcome": "success", "http_status": 200,
                                               "business_status": "200", "records": [{"value": 1}], "total": 1})
            stdin = io.StringIO(json.dumps({"op": "look", "id": "w-1", "dataset": "JL242",
                                             "period": "2026-12-02", "page": 1}) + "\n"
                                + json.dumps({"op": "close"}) + "\n")
            stdout = io.StringIO()
            with patch.object(watch, "WatchServe", autospec=True) as service_type:
                service = service_type.return_value
                service.handle.side_effect = [backend.look({"id": "w-1", "dataset": "JL242",
                                                             "period": "2026-12-02", "page": 1}),
                                              {"closed": True}]
                service.close.return_value = {"closed": True}
                watch.serve_stdio("jilin", self.make_args(root), backend_factory=lambda: backend,
                                  stdin=stdin, stdout=stdout)
            messages = [json.loads(line) for line in stdout.getvalue().splitlines() if line.strip()]
            self.assertEqual([message.get("closed") for message in messages[-1:]], [True])
            self.assertFalse((root / "tasks").exists())
            self.assertFalse((root / "original").exists())
            self.assertFalse((root / "records").exists())

    def test_handle_unknown_does_not_create_block_or_collection_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            backend = FakeWatchBackend(reply={"sent": True, "outcome": "unknown", "http_status": 200,
                                               "business_status": "200"})
            service = watch.WatchServe("jilin", self.make_args(root), backend=backend)
            reply = service.handle({"op": "look", "id": "w-2", "dataset": "JL242",
                                    "period": "2026-12-02", "page": 1})
            self.assertEqual(reply["outcome"], "unknown")
            self.assertFalse(reply.get("block", False))
            self.assertFalse((root / "state" / "block.json").exists())
            self.assertFalse((root / "tasks").exists())
            self.assertFalse((root / "original").exists())

    def test_close_releases_backend(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            backend = FakeWatchBackend()
            service = watch.WatchServe("jilin", self.make_args(root), backend=backend)
            self.assertEqual(service.close(), {"closed": True})
            self.assertTrue(backend.closed)

    def test_stdin_eof_closes_backend_without_block(self):
        """Parent death (EOF) follows the same orderly close path."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            backend = FakeWatchBackend()
            output = io.StringIO()
            watch.serve_stdio("jilin", self.make_args(root), backend_factory=lambda: backend,
                              stdin=io.StringIO(), stdout=output)
            self.assertTrue(backend.closed)
            self.assertFalse((root / "state" / "block.json").exists())

    def test_sigterm_handler_closes_backend(self):
        """SIGTERM is handled by the protocol owner rather than writing a block."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            backend = FakeWatchBackend()
            captured = {}

            def install(signum, handler):
                captured[signum] = handler

            with patch.object(watch.signal, "signal", side_effect=install):
                service = watch.WatchServe("jilin", self.make_args(root), backend=backend)
                service.install_signal_handlers()
                captured[watch.signal.SIGTERM](watch.signal.SIGTERM, None)
                service.close()
            self.assertTrue(backend.closed)
            self.assertFalse((root / "state" / "block.json").exists())

    def test_lock_refusal_is_reported_without_backend(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args = self.make_args(root)
            held = open(root / "state" / ".worker.lock", "rb")
            fcntl.flock(held.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            backend_factory = unittest.mock.Mock(side_effect=AssertionError("backend must not start"))
            try:
                output = io.StringIO()
                code = watch.serve_stdio("jilin", args, backend_factory=backend_factory,
                                         stdin=io.StringIO(json.dumps({"op": "close"}) + "\n"), stdout=output)
                self.assertEqual(code, 2)
                self.assertEqual(json.loads(output.getvalue())['refused'], 'worker_lock_held')
            finally:
                fcntl.flock(held.fileno(), fcntl.LOCK_UN)
                held.close()
            backend_factory.assert_not_called()

    def test_province_owner_refusal_is_a_ready_false_wire_reply(self):
        from pmos.browser.observation import province_owner
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            province = _watch_province(root)
            args = self.make_args(root)
            owner_dir = root / "owners"
            backend_factory = unittest.mock.Mock(side_effect=AssertionError("backend must not start"))
            output = io.StringIO()
            with patch.object(watch, "_worker_lock_path", return_value=root / "state" / ".worker.lock"), \
                    patch.object(__import__("pmos.browser.observation", fromlist=["_province_lock_directory"]),
                                 "_province_lock_directory", return_value=owner_dir):
                with province_owner("jilin"):
                    code = watch.serve_stdio(province, args, backend_factory=backend_factory,
                                             stdin=io.StringIO('{"op":"close"}\n'), stdout=output)
            self.assertEqual(code, 2)
            reply = json.loads(output.getvalue())
            self.assertFalse(reply["ready"])
            self.assertEqual(reply["refused"], "worker_lock_held")
            backend_factory.assert_not_called()

    def test_engine_watch_repeats_same_day_page_without_collection_archives(self):
        """The real Engine watch path may query the same identity twice."""
        import asyncio
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            province = _watch_province(root)
            clock = _WatchClock()
            instance = root / "var"
            engine = Engine(province, None, instance=instance, clock=clock, watch_mode=True)
            initialize_accounting(engine.ledger)
            log = watch._WatchProductionLog(engine.ledger, "watch-fixture")
            transport = _WatchTransport(log, clock)
            engine.transport = transport
            engine.spacing_wait = lambda *args, **kwargs: 0
            engine.acquire()
            try:
                async def collect_twice():
                    spec = province.datasets()["JL242"]
                    for _ in range(2):
                        result = await engine.request(
                            "watch", spec.build("2026-12-02", {}), {"kind": "json"},
                            dataset="JL242", period="2026-12-02")
                        self.assertEqual(result.outcome.result, "saved")
                asyncio.run(collect_twice())
                attempts = [tuple(row) for row in engine.ledger.db.execute(
                    "SELECT kind,outcome FROM attempts ORDER BY id")]
                self.assertEqual(attempts, [("watch", "success"), ("watch", "success")])
                self.assertEqual(engine.ledger.db.execute(
                    "SELECT COUNT(*) FROM attempt_identities").fetchone()[0], 0)
                self.assertEqual(engine.ledger.db.execute(
                    "SELECT COUNT(*) FROM production_requests WHERE run=? AND charged=1 AND outcome='finished'",
                    (log.run,)).fetchone()[0], 2)
                self.assertEqual(engine.ledger.db.execute(
                    "SELECT used FROM production_budget").fetchone()[0], 2)
                evidence = (instance / "evidence" / "production_requests.jsonl").read_text(encoding="utf-8").splitlines()
                self.assertEqual([json.loads(line)["event"] for line in evidence],
                                 ["business_request", "business_response", "business_request", "business_response"])
                self.assertEqual(engine.ledger.db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 0)
                self.assertEqual(engine.ledger.db.execute("SELECT COUNT(*) FROM records").fetchone()[0], 0)
                for name in ("original", "responses", "quarantine", "samples"):
                    self.assertFalse((instance / name).exists(), name)
            finally:
                engine.release()

    def test_cli_watch_defaults_interval_to_one_without_starting_service(self):
        from pmos import cli
        captured = {}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            province = _watch_province(root)
            province_bytes = (province.directory / "province.json").read_bytes()
            with patch.object(cli, "_production_command",
                              side_effect=lambda _province, args: captured.update(vars(args))):
                self.assertEqual(cli.main(["jilin", "watch-serve", "--approval", "停采集先监听",
                                           "--out-dir", str(root / "out")]), 0)
            self.assertEqual(captured["response_interval"], 1.0)
            self.assertEqual((province.directory / "province.json").read_bytes(), province_bytes)

    def test_block_and_interval_refusals_happen_before_browser_attach(self):
        import asyncio
        from contextlib import redirect_stdout
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            province = _watch_province(root)
            data_root = root / "data"
            state = data_root / "jilin" / "state"
            state.mkdir(parents=True)
            (state / "block.json").write_text('{"reason":"watch_block"}', encoding="utf-8")
            args = SimpleNamespace(out_dir=root / "watch-out", response_interval=1.0)
            output = io.StringIO()
            with patch.dict(os.environ, {"PMOS_DATA": str(data_root)}), redirect_stdout(output):
                code = asyncio.run(watch._run_production(province, args))
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(output.getvalue())["refused"], "blocked:watch_block")
            (state / "block.json").unlink()
            args.response_interval = 0.1
            output = io.StringIO()
            with patch.dict(os.environ, {"PMOS_DATA": str(data_root)}), redirect_stdout(output):
                code = watch.run(province, args)
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(output.getvalue())["refused"], "watch_response_interval_invalid")

    def test_backend_check_distinguishes_login_and_missing_page(self):
        import asyncio
        class Page:
            def __init__(self, url, closed=False):
                self.url, self.closed = url, closed
            def is_closed(self):
                return self.closed

        province = SimpleNamespace(origin="https://offline.jilin.invalid",
                                   browser_config=lambda: {"login_routes": ["#/login"]})
        backend = object.__new__(watch._ProductionWatchBackend)
        backend.province = province
        backend.page = Page("https://offline.jilin.invalid/#/login")
        self.assertEqual(asyncio.run(backend.check())["session"], "auth_expired")
        backend.page = Page("https://offline.jilin.invalid/#/home", closed=True)
        self.assertEqual(asyncio.run(backend.check())["page"], "missing")

    def test_startup_auth_and_page_refusals_release_worker_and_province_locks(self):
        """Readiness failures happen after attach but before either lock leaks."""
        import asyncio
        from contextlib import asynccontextmanager, redirect_stdout
        from pmos import browser, browser as browser_package, cli, production

        class FakePlaywright:
            async def stop(self):
                return None

        class FakePage:
            url = "https://offline.jilin.invalid/#/home"

        class FakeGate:
            def __init__(self, *args, **kwargs):
                self._block = lambda reason: None

            def stop(self, *args, **kwargs):
                return None

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

        class FakeNavigation:
            def __init__(self, *args, **kwargs):
                pass

            async def ensure_frame(self, *_args, **_kwargs):
                return None

            async def prepare_filters(self, *_args, **_kwargs):
                return None

        class FakeBackend:
            session = None

            def __init__(self, *args, **kwargs):
                pass

            async def check(self):
                return dict(self.session)

        async def attach(_province):
            return FakePlaywright(), FakePage()

        @asynccontextmanager
        async def no_guard(*_args, **_kwargs):
            yield

        for session, refused in (({"session": "auth_expired", "page": "ready"}, "auth_expired"),
                                 ({"session": "unknown", "page": "missing"}, "page_missing")):
            with self.subTest(refused=refused), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                province = _watch_province(root)
                data_root = root / "data"
                args = SimpleNamespace(out_dir=root / "watch-out", response_interval=0.2)
                FakeBackend.session = session
                output = io.StringIO()
                with patch.dict(os.environ, {"PMOS_DATA": str(data_root)}), \
                        patch.object(browser.observation, "_province_lock_directory", return_value=root / "owners"), \
                        patch.object(cli, "_production_page", side_effect=attach), \
                        patch.object(production, "ProductionGate", FakeGate), \
                        patch.object(production, "ProductionTransport"), \
                        patch.object(browser_package.sampling, "ComponentSampler", lambda *args: SimpleNamespace()), \
                        patch.object(browser_package.jilin_navigation, "JilinNavigation", FakeNavigation), \
                        patch.object(browser_package.sampling, "guard_browser", no_guard), \
                        patch.object(watch, "_ProductionWatchBackend", FakeBackend), \
                        patch.object(watch.signal, "signal", return_value=None), \
                        redirect_stdout(output):
                    code = watch.run(province, args)
                self.assertEqual(code, 2)
                reply = json.loads(output.getvalue().splitlines()[0])
                self.assertEqual(reply["refused"], refused)

                worker_lock = data_root / "jilin" / "state" / ".worker.lock"
                with worker_lock.open("rb") as descriptor:
                    fcntl.flock(descriptor.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(descriptor.fileno(), fcntl.LOCK_UN)
                with patch.object(browser.observation, "_province_lock_directory", return_value=root / "owners"):
                    with browser.observation.province_owner("jilin"):
                        pass

    def assert_gate_exit(self, reason, *, category="local", gate_flag="closed", expected_block=None):
        from pmos import browser, cli, production

        calls = []

        class FakePlaywright:
            async def stop(self):
                self.assert_owners_held()
                calls.append("cdp_disconnected")

        class FakePage:
            url = "https://offline.jilin.invalid/#/home"

            def is_closed(self):
                return False

        class FakeGate:
            def __init__(self, *args, **kwargs):
                self.closed = False
                self.refusal = None
                self.blocked = False
                self.reason = None
                self.stopped = asyncio.Event()
                self.user_stop = asyncio.Event()

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def wait_idle(self):
                calls.append("drained")

            def stop(self, reason, *, block=True, **kwargs):
                self.closed = True
                self.blocked = block
                self.reason = reason
                self.stopped.set()
                if block:
                    self._block(reason)

        class FakeBackend(watch._ProductionWatchBackend):
            async def check(self):
                return {"session": "logged_in", "page": "ready"}

            async def look(self, message):
                calls.append(message["id"])
                if reason == "province_blocked":
                    self.engine.state.block("already_blocked", category="auth")
                    return await super().look(message)
                if gate_flag == "closed":
                    self.gate.stop(reason, block=expected_block is not None)
                elif gate_flag == "refusal":
                    self.gate.refusal = reason
                elif gate_flag == "blocked":
                    self.gate.blocked, self.gate.reason = True, reason
                return {"sent": False, "outcome": "failed", "reason": reason}

        @asynccontextmanager
        async def no_guard(*args, **kwargs):
            yield

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            province = _watch_province(root)
            data_root = root / "data"
            args = SimpleNamespace(out_dir=root / "watch-out", response_interval=0.2)
            worker_lock = data_root / "jilin" / "state" / ".worker.lock"
            output = io.StringIO()
            stdin = io.StringIO("".join(json.dumps({"op": "look", "id": look_id, "dataset": "JL242",
                                                    "period": "2026-12-02", "page": 1}) + "\n"
                                        for look_id in ("first", "second")))

            def assert_owners_held():
                with worker_lock.open("rb") as descriptor, self.assertRaises(BlockingIOError):
                    fcntl.flock(descriptor.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaisesRegex(ValueError, "province_browser_already_owned"):
                    with browser.observation.province_owner("jilin"):
                        pass

            playwright = FakePlaywright()
            playwright.assert_owners_held = assert_owners_held
            with patch.dict(os.environ, {"PMOS_DATA": str(data_root)}), \
                    patch.object(browser.observation, "_province_lock_directory", return_value=root / "owners"), \
                    patch.object(cli, "_production_page", return_value=(playwright, FakePage())), \
                    patch.object(production, "ProductionGate", FakeGate), \
                    patch.object(production, "ProductionTransport"), \
                    patch.object(browser.sampling, "ComponentSampler"), \
                    patch.object(browser.jilin_navigation, "JilinNavigation"), \
                    patch.object(browser.sampling, "guard_browser", no_guard), \
                    patch.object(watch, "_ProductionWatchBackend", FakeBackend), \
                    patch.object(watch.signal, "signal", return_value=None), \
                    patch.object(watch.sys, "stdin", stdin), \
                    redirect_stdout(output):
                code = watch.run(province, args)

            self.assertEqual(code, 1)
            messages = [json.loads(line) for line in output.getvalue().splitlines() if line.strip()]
            self.assertEqual(len(messages), 4)
            self.assertTrue(messages[0]["ready"])
            self.assertEqual(messages[1]["reason"], reason)
            self.assertEqual(messages[1]["category"], category)
            self.assertFalse(messages[1]["sent"])
            self.assertEqual(messages[1]["block"], category != "local")
            self.assertEqual(messages[2], {"schema": watch.SCHEMA, "fatal": "watch_gate_closed",
                                           "category": "local", "reason": reason})
            self.assertEqual(messages[-1], {"closed": True})
            self.assertEqual(calls, ["first", "drained", "cdp_disconnected"])
            block_path = data_root / "jilin" / "state" / "block.json"
            if expected_block:
                block = json.loads(block_path.read_bytes())
                self.assertEqual((block["reason"], block["category"]), expected_block)
            else:
                self.assertFalse(block_path.exists())

            with worker_lock.open("rb") as descriptor:
                fcntl.flock(descriptor.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(descriptor.fileno(), fcntl.LOCK_UN)
            with patch.object(browser.observation, "_province_lock_directory", return_value=root / "owners"):
                with browser.observation.province_owner("jilin"):
                    pass

    def test_gate_closure_returns_fatal_after_the_look_and_releases_both_locks(self):
        for flag in ("closed", "refusal", "blocked"):
            with self.subTest(flag=flag):
                self.assert_gate_exit("sampling_data_before_call", gate_flag=flag)

    def test_protected_companion_reply_writes_block_and_child_exits(self):
        for reason, category in PROTECTION_CASES:
            with self.subTest(reason=reason):
                self.assert_gate_exit(reason, category=category, expected_block=(reason, category))
        self.assert_gate_exit("observation_business_unauthenticated", category="auth", gate_flag=None,
                              expected_block=("observation_business_unauthenticated", "auth"))

    def test_existing_province_block_after_ready_causes_fatal(self):
        self.assert_gate_exit("province_blocked", expected_block=("already_blocked", "auth"))

    def test_jl284_cancels_the_late_native_defaults_before_one_bound_query(self):
        from pmos import production
        from pmos.browser.jilin_navigation import PORTAL

        period = "2026-12-03"
        province = Province.load("jilin", Path(__file__).resolve().parents[1] / "provinces")
        spec = province.datasets()["JL284"]
        formal_path = spec.request["path"]
        init_path = production.JILIN_SPOT_PRICE_INIT_LIST

        async def run(engine, *, wrong_frame):
            page = Page()
            page.url = province.origin + PORTAL
            page.main_frame = page.page = page
            page.is_closed = lambda: False
            frame = SimpleNamespace(url=province.origin + spec.request["frame"], page=page, is_detached=lambda: False)
            initialize_accounting(engine.ledger)
            log = watch._WatchProductionLog(engine.ledger, "jl284-fixture")
            gate = production.ProductionGate(page, engine, log, asyncio.Event(), dataset_paths={formal_path, init_path},
                                             background_paths=(), telemetry_paths=())
            routes = []

            async def emit(path, date, request_frame):
                data = {"date": date}
                response = NativeResponse(payload={"code": 200, "data": {"records": [{"date": date}], "total": 1}})
                response.headers = {"content-type": "application/json"}
                request = NativeRequest(province.origin + path, body=data, response=response)
                request.frame = request_frame
                request.post_data_json = data
                route = Route(request)
                routes.append(route)
                await page.context.handler(route)

            async def invoke(native, request):
                self.assertIsNotNone(production.JilinNavigation._query_page(request))
                gate.mark_prepared_jilin_frame(frame, request)
                other_frame = SimpleNamespace(**vars(frame), sibling=True)
                await emit(init_path, "2026-12-02", other_frame if wrong_frame else frame)
                if wrong_frame:
                    return
                for _ in range(21):
                    await emit(formal_path, "2026-12-02", frame)
                if not gate.closed:
                    gate.expect(frame, request)
                    await emit(formal_path, period, frame)

            navigation = SimpleNamespace(invoke=invoke, forget_page=lambda: None)
            engine.transport = production.ProductionTransport(None, gate, navigation)
            backend = watch._ProductionWatchBackend(province, None, engine, page, gate, navigation, None)
            async with gate:
                reply = await backend.look({"dataset": "JL284", "period": period, "page": 1})
                self.assertEqual(gate.closed, wrong_frame)
            skipped = [(0, 1)] * 22
            requests = engine.ledger.db.execute(
                "SELECT outcome, charged, reason FROM production_requests ORDER BY sequence").fetchall()
            if wrong_frame:
                self.assertFalse(reply["sent"])
                self.assertEqual(reply["reason"], "sampling_data_before_call")
                self.assertEqual([tuple(row) for row in requests], [("not_sent", 0, reply["reason"])])
                self.assertEqual([(route.continue_calls, route.abort_calls) for route in routes], [(0, 1)])
            else:
                self.assertTrue(reply["sent"])
                self.assertEqual(reply["decoded"], {"records": 1, "total": 1})
                self.assertEqual([tuple(row) for row in requests],
                                 [("not_sent", 0, "production_preparation_default_not_sent")] * 22
                                 + [("finished", 1, None)])
                self.assertEqual([(route.continue_calls, route.abort_calls) for route in routes], skipped + [(1, 0)])
            self.assertFalse(engine.state.blocked())

        for wrong_frame in (False, True):
            with self.subTest(wrong_frame=wrong_frame), tempfile.TemporaryDirectory() as directory:
                engine = Engine(province, None, instance=Path(directory), watch_mode=True)
                try:
                    asyncio.run(run(engine, wrong_frame=wrong_frame))
                finally:
                    engine.release()

    def test_watch_backend_reuses_collect_assembly_for_all_65_daily_reports(self):
        from pmos import paging, production, production_jilin_filter_trial as filter_trials
        province = Province.load("jilin", Path(__file__).resolve().parents[1] / "provinces")
        specs = province.datasets()
        retired = {"JL475", "JL496", "JL500", "JL516", "JL551"}
        eligible = sorted((spec for spec in specs.values() if watch._watch_spec_allowed(spec) and spec.id not in retired),
                          key=lambda spec: spec.id)
        self.assertEqual(len(eligible), 65)
        period = "2026-12-03"
        dirty = {"JL225", "JL291", "JL296", "JL594"}
        trials = {dataset: {"dirty": True, "status": "completed"} for dataset in dirty}

        async def compare(engine, collect_engine):
            unsupported = []
            resets = []
            for spec in eligible:
                with self.subTest(dataset=spec.id):
                    try:
                        watch_request, watch_spec, reset_plan = production.jilin_watch_page_request(engine, spec, period)
                    except Fault as fault:
                        self.assertTrue(fault.unsent)
                        unsupported.append((spec.id, fault.code))
                        continue
                    sized = collect_engine._sized(spec, collect_engine._period_page_size(spec, period))
                    identity = collect_engine.task_identity(sized, period, page=1)
                    base = paging.apply(sized.build(period, {}), sized.request["pagination"], 1)
                    with patch.object(Engine, "request", new_callable=AsyncMock) as send:
                        await collect_engine.request("collect", base, sized.response, dataset=spec.id,
                                                     period=period, identity=identity, lane=spec.source.get("lane"))
                    send.assert_awaited_once()
                    kind, collect_request, collect_response_spec = send.await_args.args
                    self.assertEqual(kind, "collect")
                    self.assertEqual(watch_spec.response, collect_response_spec)
                    collect_request.pop("_jilin_in_place_list_retry", None)
                    if spec.id in dirty:
                        resets.append(spec.id)
                        self.assertEqual(reset_plan, trials[spec.id])
                        self.assertTrue(collect_request["_jilin_cold_menu_retry"])
                        self.assertTrue(collect_request["_jilin_filter_default_reset"])
                        self.assertEqual(watch_request.pop("_jilin_filter_default_absent"), ("point",))
                    else:
                        self.assertIsNone(reset_plan)
                    self.assertEqual(watch_request, collect_request)
            self.assertEqual(unsupported, [("JL237", "jilin_watch_dataset_unsupported")])
            self.assertEqual(resets, ["JL291", "JL296"])
            self.assertEqual(engine.state.read(filter_trials.TRIALS), trials)

        with tempfile.TemporaryDirectory() as directory:
            engine = Engine(province, None, instance=Path(directory) / "watch", account_alias="fixture", watch_mode=True)
            collect_engine = production.ProductionEngine(province, "fixture", None, instance=Path(directory) / "collect")
            collect_engine.transport = production.ProductionTransport(None, None, SimpleNamespace())
            try:
                engine.state.write(filter_trials.TRIALS, trials)
                collect_engine.state.write(filter_trials.TRIALS, trials)
                with patch.object(collect_engine, "_production_specs", return_value=specs), \
                        patch.object(production, "ensure_receipt", return_value={"scope": tuple(specs)}):
                    asyncio.run(compare(engine, collect_engine))
            finally:
                engine.release()
                collect_engine.release()

    def run_default_reset_look(self, dataset="JL291", *, dirty=True, extra_query=None, response_overrides=None,
                               response_date=None, empty=False, status=200, change_plan=False):
        from pmos import browser, cli, production, production_jilin_filter_trial as filter_trials
        from pmos.browser import session
        from pmos.ledger import Ledger
        from pmos.state import StateStore

        province = Province.load("jilin", Path(__file__).resolve().parents[1] / "provinces")
        period = "2026-12-03"
        spec = province.datasets()[dataset]
        path = spec.request["path"]
        page = Page()
        page.url = province.origin + browser.jilin_navigation.PORTAL
        page.main_frame = page.page = page
        page.is_closed = lambda: False
        frame = SimpleNamespace(url=province.origin + spec.request["frame"], page=page, is_detached=lambda: False)
        plans = {dataset: {"status": "completed", "result": "default_union", "dirty": dirty},
                 "JL225": {"dirty": True}}
        routes = []
        requests = []

        async def emit(body, reply, http_status):
            response = NativeResponse(status=http_status, payload=reply)
            response.headers = {"content-type": "application/json"}
            native = NativeRequest(province.origin + path, body=body, response=response)
            native.frame = frame
            native.post_data_json = body
            route = Route(native)
            routes.append(route)
            await page.context.handler(route)

        async def invoke(navigation, _native, request):
            requests.append(request)
            gate = navigation.gate
            if dirty:
                self.assertTrue(request["_jilin_cold_menu_retry"])
                self.assertTrue(request["_jilin_filter_default_reset"])
                async with gate.navigation("leaf", request):
                    await emit({"date": "2026-12-02", "point": "stale"}, {}, 200)
            rows = [] if empty else [{"date": response_date or period, "name": "示例", "value": 1}]
            payload = {"code": status, "data": {"records": rows, "total": len(rows), "current": 1, "size": 200,
                                                "pages": int(bool(rows)), **(response_overrides or {})}}
            self.assertEqual(gate.engine.state.read(filter_trials.TRIALS), plans)
            gate.expect(frame, request)
            await emit({"date": period, **(extra_query or {})}, payload, status)
            if change_plan:
                gate.engine.state.write(filter_trials.TRIALS,
                                        {**plans, dataset: {**plans[dataset], "receipt_sha256": "b" * 64}})

        @asynccontextmanager
        async def no_guard(*args, **kwargs):
            yield

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data = root / "data"
            instance = data / "jilin"
            state = StateStore(instance / "state")
            state.write(filter_trials.TRIALS, plans)
            survey_plan = {"approval": production.filter_coverage.APPROVAL, "periods": {dataset: period}}
            state.write("jilin_filter_survey_plan", survey_plan)
            args = SimpleNamespace(out_dir=root / "watch-out", response_interval=0.2)
            output = io.StringIO()
            look = {"op": "look", "id": "first", "dataset": dataset, "period": period, "page": 1}
            stdin = io.StringIO(json.dumps(look) + '\n{"op":"close"}\n')
            with patch.dict(os.environ, {"PMOS_DATA": str(data)}), \
                    patch.object(browser.observation, "_province_lock_directory", return_value=root / "owners"), \
                    patch.object(cli, "_production_page", return_value=(SimpleNamespace(stop=AsyncMock()), page)), \
                    patch.object(session, "visible_logout", new=AsyncMock(return_value=None)), \
                    patch.object(browser.sampling, "guard_browser", no_guard), \
                    patch.object(production.JilinNavigation, "invoke", invoke), \
                    patch.object(watch.signal, "signal"), patch.object(watch.sys, "stdin", stdin), \
                    redirect_stdout(output):
                code = watch.run(province, args)

            replies = [json.loads(line) for line in output.getvalue().splitlines()]
            self.assertTrue(replies[0]["ready"], replies)
            self.assertEqual(replies[-1], {"closed": True})
            self.assertEqual(len(requests), 1)
            self.assertFalse(any(requests[0].get(flag) for flag in ("_jilin_filter_survey", "_jilin_filter_proof",
                              "_jilin_day_recollect", "_jilin_in_place_list_retry", "_pmos_sampling_recheck")))
            self.assertEqual(state.read("jilin_filter_survey_plan"), survey_plan)
            self.assertFalse(any((instance / name).exists() for name in ("original", "responses", "quarantine", "samples")))
            self.assertEqual(bool(list(args.out_dir.iterdir())), "body_path" in replies[1])
            ledger = Ledger(instance / "ledger.sqlite3", read_only=True)
            try:
                for table in ("tasks", "records", "attempt_identities"):
                    self.assertEqual(ledger.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)
                attempt = ledger.last_attempt("watch")
                self.assertEqual(attempt["id"], replies[1]["attempt_id"])
                self.assertEqual(ledger.db.execute("SELECT COUNT(*) FROM attempts").fetchone()[0], 1)
                charged = ledger.db.execute("SELECT SUM(charged) FROM production_requests").fetchone()[0]
                self.assertEqual(charged, int(replies[1]["sent"]))
            finally:
                ledger.close()
            self.assertEqual([(route.continue_calls, route.abort_calls) for route in routes],
                             [(0, 1)] * int(dirty) + [(1, 0) if replies[1]["sent"] else (0, 1)])
            self.assertEqual(state.read(filter_trials.TRIALS)["JL225"], plans["JL225"])
            return code, replies, state.read(filter_trials.TRIALS)[dataset], state.blocked(), attempt

    def test_watch_verifies_and_clears_dirty_for_populated_and_empty_default_pages(self):
        for dataset, empty in (("JL291", False), ("JL296", True)):
            with self.subTest(dataset=dataset):
                code, replies, plan, block, attempt = self.run_default_reset_look(dataset, empty=empty)
                self.assertEqual((code, len(replies)), (0, 3))
                self.assertTrue(replies[1]["sent"])
                self.assertTrue(replies[1]["default_reset"])
                self.assertFalse(plan["dirty"])
                self.assertFalse(block)
                self.assertEqual(attempt["outcome"], "empty" if empty else "success")

    def test_watch_keeps_dirty_and_exits_if_request_or_response_is_unverified(self):
        cases = ({"extra_query": {"point": ""}}, {"extra_query": {"date": "2026-12-02"}},
                 {"response_overrides": {"current": 2}}, {"response_overrides": {"size": 50}},
                 {"response_overrides": {"total": 2}}, {"response_date": "2026-12-02"}, {"change_plan": True})
        for fields in cases:
            with self.subTest(fields=fields):
                code, replies, plan, block, attempt = self.run_default_reset_look(**fields)
                sent = "extra_query" not in fields
                self.assertEqual((code, len(replies)), (1, 4))
                self.assertEqual((replies[1]["sent"], replies[1]["outcome"]), (sent, "failed"))
                self.assertEqual(replies[1]["reason"], "jilin_watch_default_reset_unverified")
                self.assertNotIn("default_reset", replies[1])
                self.assertNotIn("body_path", replies[1])
                self.assertEqual(replies[2], {"schema": watch.SCHEMA, "category": "local", "fatal": "watch_gate_closed",
                                              "reason": replies[1]["reason"] if sent else "sampling_request_outside_scope"})
                self.assertTrue(plan["dirty"])
                self.assertFalse(block)
                expected = "success" if fields.get("change_plan") else "failed" if sent else "not_sent"
                self.assertEqual(attempt["outcome"], expected)

    def test_watch_keeps_dirty_and_protection_classification_on_auth_failure(self):
        code, replies, plan, block, _attempt = self.run_default_reset_look(status=401)
        self.assertEqual((code, len(replies)), (1, 4))
        self.assertTrue(plan["dirty"])
        self.assertTrue(replies[1]["sent"])
        self.assertNotIn("default_reset", replies[1])
        self.assertEqual(replies[1]["category"], "auth")
        self.assertEqual(replies[2]["fatal"], "watch_gate_closed")
        self.assertEqual(block["category"], "auth")

    def test_watch_does_not_run_default_reset_for_a_clean_report(self):
        code, replies, plan, block, attempt = self.run_default_reset_look(dirty=False, response_overrides={"current": None})
        self.assertEqual((code, len(replies)), (0, 3))
        self.assertNotIn("default_reset", replies[1])
        self.assertFalse(plan["dirty"])
        self.assertFalse(block)
        self.assertEqual(attempt["outcome"], "success")

    def test_watch_backend_replies_unsent_on_spacing_refusal_and_preserves_real_elapsed_time(self):
        from pmos import production

        class Gate:
            closed = refusal = blocked = False
            reason = None

            def __init__(self):
                self.stopped = asyncio.Event()
                self.user_stop = asyncio.Event()

        class Transport:
            async def send(self, request):
                await asyncio.sleep(0.5)
                return Response(200, "application/json", b'{"status":200,"data":{"records":[],"total":0}}')

        async def run(engine):
            backend = watch._ProductionWatchBackend(engine.province, None, engine, None, Gate(), None, None)
            look = {"dataset": "JL242", "period": "2026-12-02", "page": 1}
            first = await backend.look(look)
            second = await backend.look(look)
            with patch.object(engine, "spacing_wait", return_value=0.1):
                rejected = await backend.look(look)
            self.assertEqual(first["outcome"], "empty")
            self.assertEqual(second["outcome"], "empty")
            self.assertGreaterEqual(first["finished_at"] - first["started_at"], 0.4)
            self.assertGreaterEqual(second["started_at"] - first["finished_at"], engine.policy.interval())
            self.assertFalse(rejected["sent"])
            self.assertEqual(rejected["reason"], "spacing_not_elapsed")
            attempts = engine.ledger.db.execute("SELECT id, started_at, finished_at FROM attempts ORDER BY id").fetchall()
            self.assertEqual([tuple(row) for row in attempts],
                             [(reply["attempt_id"], reply["started_at"], reply["finished_at"]) for reply in (first, second)])

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            province = _watch_province(root)
            engine = Engine(province, Transport(), instance=root / "watch", watch_mode=True)
            try:
                with patch.object(production, "jilin_watch_page_request",
                                  return_value=({"transport": "component", "_production_lane": None},
                                                SimpleNamespace(response={"kind": "json"}), None)):
                    asyncio.run(run(engine))
            finally:
                engine.release()


if __name__ == "__main__":
    unittest.main()
