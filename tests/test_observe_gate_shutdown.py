"""Exercise teardown with synthetic routes, real ledgers and OS signals."""
import asyncio
from contextlib import closing
import json
import os
from pathlib import Path
import signal
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, PropertyMock, patch

from pmos import cli, production, sampling
from pmos.browser.transport import ObserveGate
from pmos.ledger import Ledger
from pmos.production_accounting import ProductionLog, initialize_accounting
from pmos.province import Province
from pmos.state import StateStore
from observation_helpers import Context, Page, Route
from sampling_helpers import DECODER, fake_guard, profile
from test_production import Endpoint, approve, sample, set_production


ORIGIN = "https://example.invalid"
CLEANUP_FAILED = "observation_gate_cleanup_failed"
CLEANUP_UNKNOWN = "observation_gate_cleanup_unknown"
DETAIL = "synthetic private disconnect details"


def cleanup_events(path):
    return [row for line in path.read_text().splitlines()
            if (row := json.loads(line))["event"] == CLEANUP_FAILED]


class TeardownTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def gate(self, name, **kwargs):
        return ObserveGate(Page(), ORIGIN, self.root / name, max_business_requests=4, **kwargs)

    def block(self, gate):
        return StateStore(gate.instance / "state").blocked()

    async def test_drained_gate_logs_listener_or_unroute_failure_without_block(self):
        for name, method, mock in (("listener", "remove_listener", Mock), ("unroute", "unroute", AsyncMock)):
            with self.subTest(method=method):
                gate = self.gate(name)
                async with gate:
                    await gate.handle(Route())
                    failure = mock(side_effect=ConnectionError(DETAIL))
                    setattr(gate.page.context, method, failure)
                failure.assert_called_once()
                self.assertIsNone(self.block(gate))
                (notice,) = cleanup_events(gate.log.path)
                self.assertEqual(notice["error_type"], "ConnectionError")
                self.assertNotIn(DETAIL, gate.log.path.read_text())

    async def test_unreadable_inflight_state_keeps_the_cleanup_block(self):
        gate = self.gate("unreadable")
        with patch.object(ObserveGate, "inflight", create=True, new_callable=PropertyMock,
                          side_effect=RuntimeError("synthetic unreadable count")):
            async with gate:
                gate.page.context.unroute = AsyncMock(side_effect=ConnectionError(DETAIL))
        self.assertEqual(self.block(gate)["reason"], CLEANUP_UNKNOWN)
        self.assertEqual(cleanup_events(gate.log.path), [])

    async def test_production_ledger_protects_pending_and_unknown_work_on_cleanup(self):
        for case in ("pending_attempt", "pending_companion", "unknown_companion", "unreadable", "older_reviewed_unknown"):
            with self.subTest(case=case):
                instance = self.root / case
                with closing(Ledger(instance / "ledger.sqlite3")) as ledger:
                    initialize_accounting(ledger)
                    log = ProductionLog(ledger, "current-run")
                    gate = self.gate(case, log=log)
                    async with gate:
                        gate.page.context.unroute = AsyncMock(side_effect=ConnectionError(DETAIL))
                        if case == "unreadable":
                            ledger.db.close()
                        elif case == "pending_attempt":
                            ledger.begin("collect")
                        else:
                            wire = ProductionLog(ledger, "previous-run") if case == "older_reviewed_unknown" else log
                            wire.attempt = ledger.begin("collect")
                            with patch.object(ledger, "request_budget", return_value=4):
                                wire.append({"event": "business_request", "sequence": 1,
                                             "path": "/dictionary", "method": "POST"})
                            if case != "pending_companion":
                                wire.append({"event": "business_response", "sequence": 1, "outcome": "unknown"})
                            ledger.finish(wire.attempt, "success")
                            wire.attempt = None
                    if case == "older_reviewed_unknown":
                        self.assertIsNone(self.block(gate))
                        self.assertEqual(len(cleanup_events(log.path)), 1)
                    else:
                        self.assertEqual(self.block(gate)["reason"], CLEANUP_UNKNOWN)
                        self.assertEqual(cleanup_events(log.path), [])

    async def test_sampling_ledger_protects_pending_companion_on_cleanup(self):
        instance = self.root / "sampling"
        with closing(Ledger(instance / "ledger.sqlite3")) as ledger:
            log = sampling.SamplingLog(SimpleNamespace(ledger=ledger, instance=instance), "current-session",
                                       SimpleNamespace(sha256="fixture"), 2, "合成夹具")
            gate = self.gate("sampling", log=log)
            async with gate:
                gate.page.context.unroute = AsyncMock(side_effect=ConnectionError(DETAIL))
                log.attempt = ledger.begin("sample")
                log.append({"event": "business_request", "sequence": 1, "path": "/dictionary", "method": "POST"})
                ledger.finish(log.attempt, "success")
                log.attempt = None
            self.assertEqual(self.block(gate)["reason"], CLEANUP_UNKNOWN)


class DisconnectingContext(Context):
    def __init__(self):
        super().__init__()
        self.disconnected = False
        self.armed = asyncio.Event()

    def on(self, name, callback):
        super().on(name, callback)
        if name == "requestfailed":
            self.armed.set()

    async def unroute(self, pattern, handler):
        if self.disconnected:
            raise ConnectionError(DETAIL)
        await super().unroute(pattern, handler)


async def run_accept_after_signal(root, hold_response):
    province = Province.load("jilin", root / "provinces")
    with closing(Ledger(province.instance() / "ledger.sqlite3", read_only=True)) as ledger:
        handoff = ledger.handoff()
    page = Page()
    page.context = DisconnectingContext()
    page.is_closed = lambda: page.context.disconnected
    attach = AsyncMock(return_value=(SimpleNamespace(stop=AsyncMock()), page))
    stopped = cli._stop_event()
    endpoint = None

    class Native(Endpoint):
        async def invoke(self, request):
            self.hold = hold_response
            await super().invoke(request)
            await self.routes[0][0].continued.wait()
            print("ready", flush=True)

    def make_native(*args):
        nonlocal endpoint
        endpoint = Native(*args)
        return endpoint

    async def disconnect():
        if not hold_response:
            await page.context.armed.wait()
            print("ready", flush=True)
        await stopped.wait()
        page.context.disconnected = True
        if endpoint is not None:
            for _, response in endpoint.routes:
                response.error = "synthetic connection lost while waiting for response"
                response.ended.set()

    watcher = asyncio.create_task(disconnect())
    try:
        with patch.object(production, "ComponentSampler", side_effect=make_native):
            await production.accept(province, handoff, attach=attach, stopped=stopped,
                                    decoder=DECODER, browser_guard=fake_guard)
    finally:
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)


class SignalTeardownTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.enterContext(patch.dict(os.environ, PMOS_DATA=str(self.root / "production")))
        self.province, plan = profile(self.root, pages=(2,))
        sampled = await sample(self.province, plan, self.root, total=4)
        self.assertTrue(sampled["completed_all"], sampled)
        set_production(self.province)
        approve(self.province, self.root, 4)
        self.instance = self.province.instance()
        self.state = StateStore(self.instance / "state")
        self.database = self.instance / "ledger.sqlite3"

    async def signal_child(self, signum, *, hold_response):
        code = (
            "import asyncio, sys; from pathlib import Path; "
            "from test_observe_gate_shutdown import run_accept_after_signal; "
            "asyncio.run(run_accept_after_signal(Path(sys.argv[1]), sys.argv[2] == 'hold'))"
        )
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-B", "-c", code, str(self.root), "hold" if hold_response else "idle",
            cwd=Path(__file__).resolve().parents[1], env={**os.environ, "PYTHONPATH": ".:tests"},
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            ready = await asyncio.wait_for(process.stdout.readline(), 10)
            if ready != b"ready\n":
                _, error = await asyncio.wait_for(process.communicate(), 2)
                self.fail(error.decode())
            process.send_signal(signum)
            _, error = await asyncio.wait_for(process.communicate(), 8)
            self.assertEqual(process.returncode, 0, error.decode())
        finally:
            if process.returncode is None:
                process.kill()
                await process.communicate()

    async def test_idle_sigterm_and_sigint_with_disconnect_can_restart(self):
        self.state.set_control(collect=False)
        log = self.instance / "evidence/production_requests.jsonl"
        for number, signum in enumerate((signal.SIGTERM, signal.SIGINT), 1):
            with self.subTest(signal=signum):
                await self.signal_child(signum, hold_response=False)
                self.assertFalse(self.state.path("block").exists())
                self.assertEqual(len(cleanup_events(log)), number)
                self.assertNotIn(DETAIL, log.read_text())
        with closing(Ledger(self.database, read_only=True)) as ledger:
            self.assertEqual(ledger.db.execute("SELECT COUNT(*) FROM attempts").fetchone()[0], 0)
            self.assertEqual(ledger.attempts_since_handoff(), 0)

    async def test_sigterm_after_forwarding_leaves_unknown_and_prevents_resend(self):
        await self.signal_child(signal.SIGTERM, hold_response=True)
        self.assertEqual(self.state.blocked()["reason"], "observation_unknown_request")
        with closing(Ledger(self.database, read_only=True)) as ledger:
            handoff = ledger.handoff()
            self.assertEqual([tuple(row) for row in ledger.db.execute("SELECT outcome FROM attempts")], [("unknown",)])
            self.assertEqual([tuple(row) for row in ledger.db.execute("SELECT charged,outcome FROM production_requests")],
                             [(1, "unknown")])
        page = Page()
        attach = AsyncMock(return_value=(SimpleNamespace(stop=AsyncMock()), page))
        with self.assertRaisesRegex(ValueError, "^observation_block_requires_human_review$"):
            await production.accept(self.province, handoff, attach=attach, stopped=asyncio.Event(),
                                    decoder=DECODER, browser_guard=fake_guard)
        self.assertIsNone(page.context.handler)
        with closing(Ledger(self.database, read_only=True)) as ledger:
            self.assertEqual(ledger.attempts_since_handoff(), 1)
