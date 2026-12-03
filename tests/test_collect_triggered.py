"""Tests for P-H1: ``pmos <province> collect-triggered``."""
from __future__ import annotations

import asyncio
import contextlib
import fcntl
import io
import json
import os
import re
import subprocess
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from pmos import cli, triggered
from pmos.engine import Engine, acquire_worker_lock, task_identity
from pmos.faults import Fault
from pmos.ledger import Ledger
from pmos.periods import today
from pmos.province import Province
from pmos.queue_compat import QueueContext, import_shadow
from pmos.state import StateStore
from pmos.validate import Response

from helpers import Clock, FakeTransport, TempDir, dataset, excel, make_province

TODAY = today().isoformat()
VALID_HANDOFF_ID = "ho-20261202T081503-1a2b3c4d"
VALID_APPROVAL = "用户授权监听触发单次采集交接（测试策略v1）"

# Independent copy of HANDOFF_W_P_CONTRACT.md stdout parsing rules (no fleet import).
CONTRACT_SCHEMA = "pmos-collect-triggered/1"
CONTRACT_REQUIRED = frozenset({"schema", "handoff_id", "outcome", "requests_used", "items_collected"})
CONTRACT_ALLOWED = CONTRACT_REQUIRED | frozenset({"block_category", "reason"})
CONTRACT_OUTCOMES = frozenset({
    "collected",
    "already_collected",
    "partial_budget_cap",
    "blocked",
    "failed",
    "refused",
})
CONTRACT_CODE_RE = re.compile(r"[a-z][a-z0-9_:.-]{0,79}")


def _reject_nan(token: str):
    raise ValueError(f"non-finite: {token}")


def parse_contract_stdout(stdout_text: str, expected_handoff_id: str, returncode: int) -> dict:
    """Validate stdout last non-empty line and exit code strictly per HANDOFF_W_P_CONTRACT.md."""
    raw_bytes = stdout_text.encode("utf-8")
    tail = raw_bytes[-65536:]
    lines = [ln.strip() for ln in tail.splitlines() if ln.strip()]
    assert lines, "stdout must contain at least one non-empty line"
    parsed = json.loads(lines[-1].decode("utf-8", "strict"), parse_constant=_reject_nan)
    assert type(parsed) is dict, f"last line must be JSON object, got {type(parsed)}"
    keys = set(parsed.keys())
    assert CONTRACT_REQUIRED <= keys <= CONTRACT_ALLOWED, f"unexpected keys: {keys}"
    assert parsed["schema"] == CONTRACT_SCHEMA
    assert parsed["handoff_id"] == expected_handoff_id
    assert parsed["outcome"] in CONTRACT_OUTCOMES
    assert type(parsed["requests_used"]) is int and 0 <= parsed["requests_used"] <= 2**63 - 1
    assert type(parsed["items_collected"]) is int and 0 <= parsed["items_collected"] <= 2**63 - 1
    if "block_category" in parsed and parsed["block_category"] is not None:
        assert type(parsed["block_category"]) is str and CONTRACT_CODE_RE.fullmatch(parsed["block_category"])
    if "reason" in parsed and parsed["reason"] is not None:
        assert type(parsed["reason"]) is str and CONTRACT_CODE_RE.fullmatch(parsed["reason"])
    if parsed["outcome"] in ("collected", "already_collected", "partial_budget_cap"):
        assert returncode == 0, f"expected exit 0 for {parsed['outcome']}, got {returncode}"
    else:
        assert returncode != 0, f"expected non-zero exit for {parsed['outcome']}, got 0"
    return parsed


def is_lock_held(lock_path: Path) -> bool:
    """Probe whether ``.worker.lock`` is currently flock-held (using a fresh descriptor)."""
    if not lock_path.exists():
        return False
    fd = os.open(lock_path, os.O_RDWR)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def valid_budget_payload(**overrides) -> dict:
    payload = {
        "schema": "fleet-shared-budget/1",
        "at": 1_796_170_503.25,
        "pmos_requests_1h": 4,
        "watch_requests_1h": 12,
        "last_pmos_request_at": 1_796_169_900.0,
        "hourly_total_cap": 60,
        "watch_reserve_per_hour": 20,
    }
    payload.update(overrides)
    return payload


def write_budget_file(path: Path, content: dict | str | bytes, *, mode: int = 0o600) -> Path:
    if isinstance(content, dict):
        raw = (json.dumps(content, ensure_ascii=False) + "\n").encode("utf-8")
    elif isinstance(content, str):
        raw = content.encode("utf-8")
    else:
        raw = content
    path.write_bytes(raw)
    os.chmod(path, mode)
    return path


class _BaseTriggeredTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = TempDir()
        self.addCleanup(self.tmp.cleanup)
        self.data = self.tmp.path / "data"
        self.data.mkdir(parents=True)
        patcher = patch.dict(os.environ, {"PMOS_DATA": str(self.data)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.budget_path = write_budget_file(self.tmp.path / "shared_budget.json", valid_budget_payload())
        self.scoped_spec = {
            **dataset("scoped_report", status="enabled", start="2026-10-01"),
            "scopes": [{"unit": "U1"}, {"unit": "U2"}],
            "request": {
                "transport": "fetch",
                "method": "POST",
                "path": "/px-test/scoped_report",
                "body": {"date": "{date}", "unit": "{scope[unit]}"},
            },
        }
        self.scoped3_spec = {
            **dataset("scoped3_report", status="enabled", start="2026-10-01"),
            "scopes": [{"unit": "U1"}, {"unit": "U2"}, {"unit": "U3"}],
            "request": {
                "transport": "fetch",
                "method": "POST",
                "path": "/px-test/scoped3_report",
                "body": {"date": "{date}", "unit": "{scope[unit]}"},
            },
        }
        self.province = make_province(
            self.tmp.path,
            [
                dataset("load", status="enabled", start="2026-10-01"),
                dataset("cand_ds", status="candidate", start="2026-10-01"),
                dataset("denied_ds", status="denied", start="2026-10-01"),
                dataset("retired_ds", status="retired", start="2026-10-01"),
                dataset("verified_ds", status="verified", start="2026-10-01"),
                dataset("sampled_ds", status="sampled", start="2026-10-01"),
                self.scoped_spec,
                self.scoped3_spec,
            ],
            policy={"response_interval_seconds": 1},
        )

    def _base_kwargs(self, **overrides) -> dict:
        kwargs = {
            "dataset": "load",
            "period": TODAY,
            "handoff_id": VALID_HANDOFF_ID,
            "max_requests": 5,
            "deadline_seconds": 90,
            "shared_budget_file": str(self.budget_path),
            "approval": VALID_APPROVAL,
        }
        kwargs.update(overrides)
        return kwargs

    def _grant_handoff(
        self,
        *,
        province_id: str = "testland",
        account_alias: str = "acct",
        scope: list[str] | None = None,
        budget: int | None = 10,
        legacy_rows: list | None = None,
    ) -> None:
        instance = self.data / province_id
        instance.mkdir(parents=True, exist_ok=True)
        ledger = Ledger(instance / "ledger.sqlite3")
        try:
            with patch("pmos.queue_compat.PROVINCES", {province_id, "liaoning", "anhui", "shanxi"}):
                import_shadow(
                    ledger,
                    legacy_rows or [],
                    QueueContext(province_id, account_alias),
                    source_id="queue",
                    snapshot_sha256="a" * 64,
                )
            ledger.grant_handoff({
                "version": 1,
                "province": province_id,
                "account_alias": account_alias,
                "legacy_owner": {"stopped_evidence": "fixture"},
                "snapshots": [{"source_id": "queue", "snapshot_sha256": "a" * 64}],
                "scope": scope or ["load", "verified_ds", "sampled_ds", "scoped_report"],
                "request_budget": budget,
                "code_sha": "c",
                "approval": "fixture",
                "session": {},
                "seeding": "legacy_pending_only",
            })
        finally:
            ledger.close()


class ArgumentValidationTests(_BaseTriggeredTest):
    async def test_valid_arguments_and_regex_positive_cases(self):
        for good_period in (TODAY, "2026-12", "2026", "2026_W01", "a.b-c_1"):
            spec, err = triggered.validate_triggered_args(self.province, **self._base_kwargs(period=good_period))
            self.assertIsNone(err, f"period {good_period!r} should pass")
            self.assertIsNotNone(spec)

        for good_hid in (
            "ho-20261202T081503-abcdef",
            "ho-20261202T081503-0123456789abcdef",
        ):
            spec, err = triggered.validate_triggered_args(self.province, **self._base_kwargs(handoff_id=good_hid))
            self.assertIsNone(err, f"handoff_id {good_hid!r} should pass")
            self.assertIsNotNone(spec)

    async def test_invalid_arguments_refuse_without_browser(self):
        cases = [
            ("unknown_dataset", {"dataset": "no_such_dataset"}),
            ("unknown_dataset", {"dataset": "../bad"}),
            ("dataset_not_enabled", {"dataset": "cand_ds"}),
            ("dataset_not_enabled", {"dataset": "denied_ds"}),
            ("dataset_not_enabled", {"dataset": "retired_ds"}),
            ("invalid_period", {"period": ""}),
            ("invalid_period", {"period": "../2026-12-01"}),
            ("invalid_period", {"period": "2026..12"}),
            ("invalid_period", {"period": "2026 12 01"}),
            ("invalid_period", {"period": "2026/12/01"}),
            ("invalid_period", {"period": "a" * 33}),
            ("invalid_handoff_id", {"handoff_id": "bad-id"}),
            ("invalid_handoff_id", {"handoff_id": "ho-20261202T081503-12345"}),  # 5 hex chars
            ("invalid_handoff_id", {"handoff_id": "ho-20261202T081503-1234567890abcdef0"}),  # 17 hex chars
            ("invalid_handoff_id", {"handoff_id": "ho-20261202T081503-ABCDEF"}),  # uppercase
            ("invalid_handoff_id", {"handoff_id": "ho-20261202-1a2b3c4d"}),
            ("approval_required", {"approval": ""}),
            ("approval_required", {"approval": "   \t\n "}),
            ("invalid_max_requests", {"max_requests": 0}),
            ("invalid_max_requests", {"max_requests": -3}),
            ("invalid_max_requests", {"max_requests": True}),
            ("invalid_deadline_seconds", {"deadline_seconds": 0}),
            ("invalid_deadline_seconds", {"deadline_seconds": -10}),
            ("invalid_deadline_seconds", {"deadline_seconds": False}),
            ("budget_unreadable", {"shared_budget_file": "   "}),
        ]
        for expected_reason, overrides in cases:
            with self.subTest(expected_reason=expected_reason, overrides=overrides):
                browser_called = False

                async def fail_browser(_prov):
                    nonlocal browser_called
                    browser_called = True
                    raise AssertionError("must not attach browser")

                res, code = await triggered.run_triggered(
                    self.province,
                    **self._base_kwargs(**overrides),
                    browser_fn=fail_browser,
                )
                self.assertFalse(browser_called)
                self.assertEqual(res["outcome"], "refused")
                self.assertEqual(res["reason"], expected_reason)
                self.assertNotEqual(code, 0)
                line = triggered.format_result_line(res)
                parsed = parse_contract_stdout(line, str(overrides.get("handoff_id", VALID_HANDOFF_ID)), code)
                self.assertEqual(parsed["reason"], expected_reason)

    def test_cli_required_flags_and_allowlist(self):
        base_argv = [
            "shanxi",
            "collect-triggered",
            "--dataset", "queryMarketClearingRT",
            "--period", TODAY,
            "--handoff-id", VALID_HANDOFF_ID,
            "--max-requests", "3",
            "--deadline-seconds", "60",
            "--shared-budget-file", str(self.budget_path),
            "--approval", VALID_APPROVAL,
        ]
        # Missing any required flag fails argparse with exit code 2.
        required_flags = (
            "--dataset",
            "--period",
            "--handoff-id",
            "--max-requests",
            "--deadline-seconds",
            "--shared-budget-file",
            "--approval",
        )
        for flag in required_flags:
            with self.subTest(missing=flag):
                idx = base_argv.index(flag)
                trimmed = base_argv[:idx] + base_argv[idx + 2 :]
                with contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as ctx:
                        cli.main(trimmed)
                self.assertEqual(ctx.exception.code, 2)

        # Non-integer --max-requests fails argparse.
        bad_int = list(base_argv)
        bad_int[bad_int.index("--max-requests") + 1] = "not-an-int"
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                cli.main(bad_int)
        self.assertEqual(ctx.exception.code, 2)

        # Existing disabled commands in offline release remain disabled.
        for blocked_cmd in (["shanxi", "run"], ["shanxi", "capture"], ["shanxi", "enable", "queryMarketClearingRT"]):
            buf = io.StringIO()
            with contextlib.redirect_stderr(buf):
                rc = cli.main(blocked_cmd)
            self.assertEqual(rc, 2)
            self.assertIn("offline_release_live_actions_disabled", buf.getvalue())

        # collect-triggered is in allowlist and reaches validation/gates (not disabled error).
        out = io.StringIO()
        err = io.StringIO()
        with patch("pmos.cli._browser", side_effect=AssertionError("must not attach")):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = cli.main(base_argv)
        self.assertNotIn("offline_release_live_actions_disabled", err.getvalue())
        # Shanxi has no handoff in temp PMOS_DATA and queryMarketClearingRT is status=verified (not enabled).
        parsed = parse_contract_stdout(out.getvalue(), VALID_HANDOFF_ID, rc)
        self.assertEqual((parsed["outcome"], parsed["reason"]), ("refused", "dataset_not_enabled"))


class OrderingAndLockTests(_BaseTriggeredTest):
    async def test_strict_order_lock_gates_browser_collect_detach_unlock(self):
        events: list[str] = []
        lock_path = self.province.instance() / "state" / ".worker.lock"

        def tracked_lock(instance: Path) -> int:
            events.append("acquire_lock")
            fd = acquire_worker_lock(instance)
            self.assertTrue(is_lock_held(lock_path), "lock must be held immediately after acquire")
            return fd

        def tracked_gates(province, spec, period, budget_file):
            events.append("check_gates")
            self.assertTrue(is_lock_held(lock_path), "lock must be held during gates")
            return triggered.check_triggered_gates(province, spec, period, budget_file)

        class FakePlaywright:
            async def stop(self_pw):
                # Iron law: lock MUST still be held while detaching browser.
                self.assertTrue(is_lock_held(lock_path), "lock must still be held during playwright.stop()")
                events.append("browser_detach")

        async def fake_browser(_province):
            self.assertTrue(is_lock_held(lock_path), "lock must already be held before browser attach")
            events.append("browser_attach")
            return FakePlaywright(), FakeTransport(Clock()), None, None

        class TrackedEngine(Engine):
            def release(self_eng) -> None:
                super().release()
                self.assertFalse(is_lock_held(lock_path), "lock must be released after Engine.release()")
                events.append("release_lock")

        async def fake_collect(engine: Engine, spec, period: str, **_kwargs):
            self.assertTrue(is_lock_held(lock_path), "lock must be held during collect")
            # Engine received lock_fd: calling acquire() again must NOT self-conflict.
            engine.acquire()
            self.assertEqual(spec.id, "load")
            self.assertEqual(period, TODAY)
            events.append("collect")
            return {"outcome": "collected", "requests_used": 2, "items_collected": 1}

        result, code = await triggered.run_triggered(
            self.province,
            **self._base_kwargs(),
            browser_fn=fake_browser,
            engine_cls=TrackedEngine,
            collect_fn=fake_collect,
            lock_fn=tracked_lock,
            gate_fn=tracked_gates,
        )
        self.assertEqual(
            events,
            ["acquire_lock", "check_gates", "browser_attach", "collect", "browser_detach", "release_lock"],
        )
        self.assertFalse(is_lock_held(lock_path), "lock must not leak after run_triggered returns")
        parsed = parse_contract_stdout(triggered.format_result_line(result), VALID_HANDOFF_ID, code)
        self.assertEqual((parsed["outcome"], parsed["requests_used"], parsed["items_collected"]), ("collected", 2, 1))

    async def test_real_subprocess_lock_conflict_refuses_without_browser(self):
        state_dir = self.province.instance() / "state"
        state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock_path = state_dir / ".worker.lock"
        ready_file = self.tmp.path / "holder.ready"

        holder_script = (
            "import fcntl, os, sys, time\n"
            "fd = os.open(sys.argv[1], os.O_CREAT | os.O_RDWR, 0o600)\n"
            "fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
            "open(sys.argv[2], 'w', encoding='utf-8').write('locked')\n"
            "sys.stdin.read()\n"
        )
        holder = subprocess.Popen(
            [sys.executable, "-c", holder_script, str(lock_path), str(ready_file)],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            deadline = asyncio.get_running_loop().time() + 5.0
            while not ready_file.exists():
                if asyncio.get_running_loop().time() > deadline:
                    raise AssertionError("lock holder subprocess did not become ready")
                await asyncio.sleep(0.02)

            browser_called = False

            async def fail_browser(_prov):
                nonlocal browser_called
                browser_called = True
                raise AssertionError("must not attach browser on lock conflict")

            result, code = await triggered.run_triggered(
                self.province,
                **self._base_kwargs(),
                browser_fn=fail_browser,
            )
            self.assertFalse(browser_called)
            parsed = parse_contract_stdout(triggered.format_result_line(result), VALID_HANDOFF_ID, code)
            self.assertEqual((parsed["outcome"], parsed["reason"]), ("refused", "lock_conflict"))
            self.assertEqual((parsed["requests_used"], parsed["items_collected"]), (0, 0))
        finally:
            if holder.stdin is not None:
                holder.stdin.close()
            holder.wait(timeout=5)

        # Once the external process exits, the lock is free and a subsequent run succeeds.
        class DummyPlaywright:
            async def stop(self):
                pass

        async def ok_browser(_prov):
            return DummyPlaywright(), FakeTransport(Clock()), None, None

        async def ok_collect(_engine, _spec, _period, **_kwargs):
            return {"outcome": "collected", "requests_used": 1, "items_collected": 1}

        result2, code2 = await triggered.run_triggered(
            self.province,
            **self._base_kwargs(),
            browser_fn=ok_browser,
            collect_fn=ok_collect,
        )
        parsed2 = parse_contract_stdout(triggered.format_result_line(result2), VALID_HANDOFF_ID, code2)
        self.assertEqual(parsed2["outcome"], "collected")

    def test_real_cli_subprocess_lock_conflict_e2e(self):
        state_dir = self.data / "shanxi" / "state"
        state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock_path = state_dir / ".worker.lock"
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            pmos_root = Path(__file__).resolve().parents[1]
            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": os.environ.get("HOME", str(self.tmp.path)),
                "PMOS_DATA": str(self.data),
                "PYTHONPATH": str(pmos_root),
                "PYTHONDONTWRITEBYTECODE": "1",
                "LC_ALL": "C.UTF-8",
            }
            proc = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "pmos",
                    "shanxi",
                    "collect-triggered",
                    "--dataset", "queryMarketClearingRT",
                    "--period", TODAY,
                    "--handoff-id", VALID_HANDOFF_ID,
                    "--max-requests", "3",
                    "--deadline-seconds", "60",
                    "--shared-budget-file", str(self.budget_path),
                    "--approval", VALID_APPROVAL,
                ],
                cwd=str(pmos_root),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=15,
                check=False,
            )
            parsed = parse_contract_stdout(proc.stdout, VALID_HANDOFF_ID, proc.returncode)
            self.assertEqual((parsed["outcome"], parsed["reason"]), ("refused", "lock_conflict"))
            self.assertEqual((parsed["requests_used"], parsed["items_collected"]), (0, 0))
        finally:
            os.close(fd)

    async def test_exception_in_collector_still_detaches_browser_before_releasing_lock(self):
        events: list[str] = []
        lock_path = self.province.instance() / "state" / ".worker.lock"

        class FakePlaywright:
            async def stop(self_pw):
                self.assertTrue(is_lock_held(lock_path), "lock must remain held during detach after exception")
                events.append("browser_detach")

        async def fake_browser(_prov):
            events.append("browser_attach")
            return FakePlaywright(), FakeTransport(Clock()), None, None

        class TrackedEngine(Engine):
            def release(self_eng) -> None:
                super().release()
                self.assertFalse(is_lock_held(lock_path))
                events.append("release_lock")

        async def failing_collect(_engine, _spec, _period, **_kwargs):
            events.append("collect_raises")
            raise RuntimeError("simulated crash")

        result, code = await triggered.run_triggered(
            self.province,
            **self._base_kwargs(),
            browser_fn=fake_browser,
            engine_cls=TrackedEngine,
            collect_fn=failing_collect,
        )
        self.assertEqual(events, ["browser_attach", "collect_raises", "browser_detach", "release_lock"])
        self.assertFalse(is_lock_held(lock_path))
        parsed = parse_contract_stdout(triggered.format_result_line(result), VALID_HANDOFF_ID, code)
        self.assertEqual((parsed["outcome"], parsed["reason"]), ("failed", "collect_failed"))

    async def test_fault_and_cancel_in_collector_preserve_detach_then_unlock_order(self):
        for exc_factory, expected_reason in (
            (lambda: Fault("site_timeout", "network"), "site_timeout"),
            (lambda: asyncio.CancelledError(), "interrupted"),
        ):
            with self.subTest(expected_reason=expected_reason):
                events: list[str] = []
                lock_path = self.province.instance() / "state" / ".worker.lock"

                class FakePlaywright:
                    async def stop(self_pw):
                        self.assertTrue(is_lock_held(lock_path))
                        events.append("browser_detach")

                async def fake_browser(_prov):
                    events.append("browser_attach")
                    return FakePlaywright(), FakeTransport(Clock()), None, None

                class TrackedEngine(Engine):
                    def release(self_eng) -> None:
                        super().release()
                        events.append("release_lock")

                async def raising_collect(_engine, _spec, _period, **_kwargs):
                    events.append("collect")
                    raise exc_factory()

                result, code = await triggered.run_triggered(
                    self.province,
                    **self._base_kwargs(),
                    browser_fn=fake_browser,
                    engine_cls=TrackedEngine,
                    collect_fn=raising_collect,
                )
                self.assertEqual(events, ["browser_attach", "collect", "browser_detach", "release_lock"])
                self.assertFalse(is_lock_held(lock_path))
                parsed = parse_contract_stdout(triggered.format_result_line(result), VALID_HANDOFF_ID, code)
                self.assertEqual((parsed["outcome"], parsed["reason"]), ("failed", expected_reason))

    async def test_engine_init_failure_still_detaches_browser_then_releases_lock(self):
        events: list[str] = []
        lock_path = self.province.instance() / "state" / ".worker.lock"

        class FakePlaywright:
            async def stop(self_pw):
                self.assertTrue(is_lock_held(lock_path))
                events.append("browser_detach")

        async def fake_browser(_prov):
            events.append("browser_attach")
            return FakePlaywright(), FakeTransport(Clock()), None, None

        def broken_engine(*_args, **_kwargs):
            events.append("engine_init_fail")
            raise RuntimeError("sqlite open error")

        result, code = await triggered.run_triggered(
            self.province,
            **self._base_kwargs(),
            browser_fn=fake_browser,
            engine_cls=broken_engine,
        )
        self.assertEqual(events, ["browser_attach", "engine_init_fail", "browser_detach"])
        self.assertFalse(is_lock_held(lock_path))
        parsed = parse_contract_stdout(triggered.format_result_line(result), VALID_HANDOFF_ID, code)
        self.assertEqual((parsed["outcome"], parsed["reason"]), ("failed", "collect_failed"))


class PreBrowserGateTests(_BaseTriggeredTest):
    async def _run_expecting_no_browser(self, **overrides) -> tuple[dict, int]:
        browser_called = False

        async def fail_browser(_prov):
            nonlocal browser_called
            browser_called = True
            raise AssertionError("must not attach browser when blocked by gate")

        result, code = await triggered.run_triggered(
            self.province,
            **self._base_kwargs(**overrides),
            browser_fn=fail_browser,
        )
        self.assertFalse(browser_called)
        lock_path = self.province.instance() / "state" / ".worker.lock"
        self.assertFalse(is_lock_held(lock_path), "lock must be released after gate refusal")
        return result, code

    async def test_block_json_refuses_before_browser(self):
        StateStore(self.province.instance() / "state").block("auth_expired", category="auth")
        result, code = await self._run_expecting_no_browser()
        parsed = parse_contract_stdout(triggered.format_result_line(result), VALID_HANDOFF_ID, code)
        self.assertEqual((parsed["outcome"], parsed["reason"]), ("refused", "pmos_blocked"))

        # Even a corrupted block.json file still fails closed as pmos_blocked.
        (self.province.instance() / "state" / "block.json").write_text("{corrupt", encoding="utf-8")
        result2, code2 = await self._run_expecting_no_browser()
        parsed2 = parse_contract_stdout(triggered.format_result_line(result2), VALID_HANDOFF_ID, code2)
        self.assertEqual((parsed2["outcome"], parsed2["reason"]), ("refused", "pmos_blocked"))

    async def test_dispatch_blocker_legacy_shadow_without_handoff(self):
        instance = self.province.instance()
        instance.mkdir(parents=True, exist_ok=True)
        ledger = Ledger(instance / "ledger.sqlite3")
        try:
            with patch("pmos.queue_compat.PROVINCES", {"testland", "liaoning", "anhui", "shanxi"}):
                import_shadow(
                    ledger,
                    [],
                    QueueContext("testland", "acct"),
                    source_id="queue",
                    snapshot_sha256="a" * 64,
                )
        finally:
            ledger.close()

        result, code = await self._run_expecting_no_browser()
        parsed = parse_contract_stdout(triggered.format_result_line(result), VALID_HANDOFF_ID, code)
        self.assertEqual((parsed["outcome"], parsed["reason"]), ("refused", "legacy_shadow_requires_owner_handoff"))

    async def test_dispatch_blocker_handoff_budget_exhausted(self):
        self._grant_handoff(budget=1)
        ledger = Ledger(self.province.instance() / "ledger.sqlite3")
        try:
            attempt = ledger.begin("keepalive", "load", "2026-10-01")
            ledger.finish(attempt, "success", http_status=200)
        finally:
            ledger.close()

        result, code = await self._run_expecting_no_browser()
        parsed = parse_contract_stdout(triggered.format_result_line(result), VALID_HANDOFF_ID, code)
        self.assertEqual((parsed["outcome"], parsed["reason"]), ("refused", "handoff_request_budget_exhausted"))

    async def test_handoff_scope_and_status_gates(self):
        # Without handoff, verified/sampled datasets are refused.
        for ds_name in ("verified_ds", "sampled_ds"):
            res, code = await self._run_expecting_no_browser(dataset=ds_name)
            parsed = parse_contract_stdout(triggered.format_result_line(res), VALID_HANDOFF_ID, code)
            self.assertEqual((parsed["outcome"], parsed["reason"]), ("refused", "dataset_not_enabled"))

        # With handoff, datasets outside handoff scope are refused before browser.
        self._grant_handoff(scope=["verified_ds"])
        res2, code2 = await self._run_expecting_no_browser(dataset="sampled_ds")
        parsed2 = parse_contract_stdout(triggered.format_result_line(res2), VALID_HANDOFF_ID, code2)
        self.assertEqual((parsed2["outcome"], parsed2["reason"]), ("refused", "dataset_outside_handoff_scope"))

        # With handoff, verified dataset inside scope passes gates and reaches collect.
        class DummyPlaywright:
            async def stop(self):
                pass

        async def ok_browser(_prov):
            return DummyPlaywright(), FakeTransport(Clock()), None, None

        async def ok_collect(engine: Engine, spec, _period, **_kwargs):
            self.assertEqual(engine.account_alias, "acct")
            self.assertEqual(spec.id, "verified_ds")
            return {"outcome": "collected", "requests_used": 1, "items_collected": 1}

        res3, code3 = await triggered.run_triggered(
            self.province,
            **self._base_kwargs(dataset="verified_ds"),
            browser_fn=ok_browser,
            collect_fn=ok_collect,
        )
        parsed3 = parse_contract_stdout(triggered.format_result_line(res3), VALID_HANDOFF_ID, code3)
        self.assertEqual(parsed3["outcome"], "collected")

    async def test_already_collected_saved_task_skips_browser(self):
        ledger = Ledger(self.province.instance() / "ledger.sqlite3")
        try:
            ledger.mark_existing("load", TODAY, "f" * 64)
        finally:
            ledger.close()

        res, code = await self._run_expecting_no_browser(dataset="load", period=TODAY)
        parsed = parse_contract_stdout(triggered.format_result_line(res), VALID_HANDOFF_ID, code)
        self.assertEqual(parsed["outcome"], "already_collected")
        self.assertEqual((parsed["requests_used"], parsed["items_collected"]), (0, 0))

    async def test_already_collected_legacy_tombstone_skips_browser(self):
        self._grant_handoff(account_alias="acct", scope=["load", "verified_ds", "scoped_report"])
        spec = self.province.datasets()["verified_ds"]
        ident = task_identity("testland", "acct", spec, "2026-11-15", "")
        ledger = Ledger(self.province.instance() / "ledger.sqlite3")
        try:
            ledger.import_late_legacy("manifest:legacy", "b" * 64, [("legacy-key-1", ident)], "fixture approval")
        finally:
            ledger.close()

        res, code = await self._run_expecting_no_browser(dataset="verified_ds", period="2026-11-15")
        parsed = parse_contract_stdout(triggered.format_result_line(res), VALID_HANDOFF_ID, code)
        self.assertEqual(parsed["outcome"], "already_collected")

    async def test_failed_task_is_refused_not_already_collected(self):
        ledger = Ledger(self.province.instance() / "ledger.sqlite3")
        try:
            ledger.seed("load", [TODAY])
            ledger.settle_task("load", TODAY, "failed", reason="isolated:site_error")
        finally:
            ledger.close()

        res, code = await self._run_expecting_no_browser(dataset="load", period=TODAY)
        parsed = parse_contract_stdout(triggered.format_result_line(res), VALID_HANDOFF_ID, code)
        self.assertEqual((parsed["outcome"], parsed["reason"]), ("refused", "pmos_task_failed"))

    async def test_already_collected_scoped_dataset_requires_all_scopes(self):
        spec = self.province.datasets()["scoped_report"]
        scope_keys = [key for key, _ in spec.scope_items()]
        self.assertEqual(len(scope_keys), 2)

        # Only 1 of 2 scopes saved -> NOT already_collected; browser attach & collect proceed.
        ledger = Ledger(self.province.instance() / "ledger.sqlite3")
        try:
            ledger.mark_existing("scoped_report", TODAY, "1" * 64, scope=scope_keys[0])
        finally:
            ledger.close()

        clock = Clock()
        transport = FakeTransport(clock, default=excel())

        class DummyPlaywright:
            async def stop(self):
                pass

        async def fake_browser(_prov):
            return DummyPlaywright(), transport, None, None

        res, code = await triggered.run_triggered(
            self.province,
            **self._base_kwargs(dataset="scoped_report", period=TODAY),
            browser_fn=fake_browser,
            collect_fn=triggered.collect_triggered_item,
        )
        parsed = parse_contract_stdout(triggered.format_result_line(res), VALID_HANDOFF_ID, code)
        self.assertEqual((parsed["outcome"], parsed["requests_used"], parsed["items_collected"]), ("collected", 1, 1))
        self.assertEqual(len(transport.sent), 1)
        self.assertEqual(transport.sent[0]["body"]["unit"], "U2")

        # Now both scopes are saved -> already_collected without attaching browser.
        res2, code2 = await self._run_expecting_no_browser(dataset="scoped_report", period=TODAY)
        parsed2 = parse_contract_stdout(triggered.format_result_line(res2), VALID_HANDOFF_ID, code2)
        self.assertEqual(parsed2["outcome"], "already_collected")

    async def test_unsettled_and_stop_all_refuse_before_browser(self):
        ledger = Ledger(self.province.instance() / "ledger.sqlite3")
        try:
            ledger.begin("collect", "load", "2026-10-05")
        finally:
            ledger.close()

        res, code = await self._run_expecting_no_browser()
        parsed = parse_contract_stdout(triggered.format_result_line(res), VALID_HANDOFF_ID, code)
        self.assertEqual((parsed["outcome"], parsed["reason"]), ("refused", "unsettled_attempt"))

        # Clear unsettled attempt and set stop_all.
        ledger = Ledger(self.province.instance() / "ledger.sqlite3")
        try:
            ledger.finish(1, "unknown", reason="interrupted")
        finally:
            ledger.close()
        StateStore(self.province.instance() / "state").set_control(stop_all=True)
        res2, code2 = await self._run_expecting_no_browser()
        parsed2 = parse_contract_stdout(triggered.format_result_line(res2), VALID_HANDOFF_ID, code2)
        self.assertEqual((parsed2["outcome"], parsed2["reason"]), ("refused", "stop_all_requested"))

    async def test_shared_budget_file_validation_refuses_before_browser(self):
        bad_files: list[tuple[str, Path]] = []

        bad_files.append(("missing", self.tmp.path / "does_not_exist.json"))

        symlink_path = self.tmp.path / "budget_link.json"
        os.symlink(self.budget_path, symlink_path)
        bad_files.append(("symlink", symlink_path))

        bad_files.append(("world_writable", write_budget_file(self.tmp.path / "b_mode.json", valid_budget_payload(), mode=0o666)))
        bad_files.append(("bad_json", write_budget_file(self.tmp.path / "b_json.json", "{not json")))
        bad_files.append(("nan_json", write_budget_file(self.tmp.path / "b_nan.json", '{"schema":"fleet-shared-budget/1","at":NaN,"pmos_requests_1h":0,"watch_requests_1h":0,"last_pmos_request_at":null,"hourly_total_cap":10,"watch_reserve_per_hour":2}')))

        missing_key = valid_budget_payload()
        del missing_key["watch_reserve_per_hour"]
        bad_files.append(("missing_key", write_budget_file(self.tmp.path / "b_missing_key.json", missing_key)))

        extra_key = valid_budget_payload(extra=1)
        bad_files.append(("extra_key", write_budget_file(self.tmp.path / "b_extra_key.json", extra_key)))

        bad_files.append(("wrong_schema", write_budget_file(self.tmp.path / "b_schema.json", valid_budget_payload(schema="wrong/1"))))
        bad_files.append(("bool_count", write_budget_file(self.tmp.path / "b_bool.json", valid_budget_payload(pmos_requests_1h=True))))
        bad_files.append(("neg_count", write_budget_file(self.tmp.path / "b_neg.json", valid_budget_payload(watch_requests_1h=-1))))
        bad_files.append(("reserve_ge_cap", write_budget_file(self.tmp.path / "b_cap.json", valid_budget_payload(hourly_total_cap=20, watch_reserve_per_hour=20))))
        bad_files.append(("too_large", write_budget_file(self.tmp.path / "b_large.json", b" " * 17000)))

        for label, bad_path in bad_files:
            with self.subTest(case=label):
                res, code = await self._run_expecting_no_browser(shared_budget_file=str(bad_path))
                parsed = parse_contract_stdout(triggered.format_result_line(res), VALID_HANDOFF_ID, code)
                self.assertEqual((parsed["outcome"], parsed["reason"]), ("refused", "budget_unreadable"))


class DefaultCollectorAndOutputFormatTests(_BaseTriggeredTest):
    async def test_default_collector_runs_engine_collect_and_counts_requests_and_items(self):
        clock = Clock()
        transport = FakeTransport(clock, default=excel())

        class DummyPlaywright:
            async def stop(self):
                pass

        async def fake_browser(_prov):
            return DummyPlaywright(), transport, None, None

        res, code = await triggered.run_triggered(
            self.province,
            **self._base_kwargs(dataset="load", period=TODAY),
            browser_fn=fake_browser,
            collect_fn=triggered.collect_triggered_item,
        )
        parsed = parse_contract_stdout(triggered.format_result_line(res), VALID_HANDOFF_ID, code)
        self.assertEqual((parsed["outcome"], parsed["requests_used"], parsed["items_collected"]), ("collected", 1, 1))
        self.assertEqual(len(transport.sent), 1)
        self.assertEqual(transport.sent[0]["body"], {"date": TODAY})

        # Verify durable ledger state: saved task, no pending attempts.
        ledger = Ledger(self.province.instance() / "ledger.sqlite3")
        try:
            self.assertEqual(ledger.unsettled(), [])
            row = ledger.task("load", TODAY, "")
            self.assertIsNotNone(row)
            self.assertEqual(row["status"], "saved")
        finally:
            ledger.close()

        # Re-running the same item hits already_collected without browser attach.
        res2, code2 = await triggered.run_triggered(
            self.province,
            **self._base_kwargs(dataset="load", period=TODAY),
            browser_fn=lambda _p: (_ for _ in ()).throw(AssertionError("must not attach")),
        )
        parsed2 = parse_contract_stdout(triggered.format_result_line(res2), VALID_HANDOFF_ID, code2)
        self.assertEqual(parsed2["outcome"], "already_collected")

    async def test_default_collector_collects_all_scopes_with_spacing_wait(self):
        clock = Clock()
        transport = FakeTransport(clock, default=excel())

        class DummyPlaywright:
            async def stop(self):
                pass

        async def fake_browser(_prov):
            return DummyPlaywright(), transport, None, None

        async def fast_sleep(seconds: float) -> None:
            clock.advance(seconds)

        def clocked_engine(*args, **kwargs):
            return Engine(*args, clock=clock, **kwargs)

        async def collect_with_fast_sleep(engine, spec, period, **kwargs):
            return await triggered.collect_triggered_item(
                engine, spec, period, sleep_fn=fast_sleep, **kwargs
            )

        res, code = await triggered.run_triggered(
            self.province,
            **self._base_kwargs(dataset="scoped_report", period=TODAY),
            browser_fn=fake_browser,
            engine_cls=clocked_engine,
            collect_fn=collect_with_fast_sleep,
        )
        parsed = parse_contract_stdout(triggered.format_result_line(res), VALID_HANDOFF_ID, code)
        self.assertEqual((parsed["outcome"], parsed["requests_used"], parsed["items_collected"]), ("collected", 2, 2))
        self.assertEqual([req["body"]["unit"] for req in transport.sent], ["U1", "U2"])

    def test_cli_stdout_last_line_with_preceding_logs_matches_contract(self):
        self._grant_handoff(province_id="shanxi", scope=["queryMarketClearingRT"], budget=5)
        events: list[str] = []

        class DummyPlaywright:
            async def stop(self):
                events.append("detach")

        async def fake_browser(_prov):
            events.append("attach")
            return DummyPlaywright(), FakeTransport(Clock()), None, None

        async def noisy_collect(_engine, spec, period, **_kwargs):
            print("progress log line 1: starting", flush=True)
            print(f"progress log line 2: {spec.id} {period}", flush=True)
            events.append("collect")
            return {"outcome": "collected", "requests_used": 3, "items_collected": 1}

        argv = [
            "shanxi",
            "collect-triggered",
            "--dataset", "queryMarketClearingRT",
            "--period", TODAY,
            "--handoff-id", VALID_HANDOFF_ID,
            "--max-requests", "5",
            "--deadline-seconds", "120",
            "--shared-budget-file", str(self.budget_path),
            "--approval", VALID_APPROVAL,
        ]
        out = io.StringIO()
        with patch("pmos.cli._browser", fake_browser), patch("pmos.cli._collect_triggered_item", noisy_collect):
            with contextlib.redirect_stdout(out):
                rc = cli.main(argv)

        self.assertEqual(events, ["attach", "collect", "detach"])
        stdout_text = out.getvalue()
        self.assertIn("progress log line 1", stdout_text)
        parsed = parse_contract_stdout(stdout_text, VALID_HANDOFF_ID, rc)
        self.assertEqual(parsed, {
            "schema": "pmos-collect-triggered/1",
            "handoff_id": VALID_HANDOFF_ID,
            "outcome": "collected",
            "requests_used": 3,
            "items_collected": 1,
        })

    def test_outcome_exit_codes_and_optional_fields(self):
        for outcome, expected_zero in (
            ("collected", True),
            ("already_collected", True),
            ("partial_budget_cap", True),
            ("blocked", False),
            ("failed", False),
            ("refused", False),
        ):
            code = triggered.exit_code_for_outcome(outcome)
            self.assertEqual(code == 0, expected_zero)
            kwargs = {}
            if outcome == "blocked":
                kwargs["block_category"] = "auth"
                kwargs["reason"] = "login_expired"
            elif outcome == "partial_budget_cap":
                kwargs["reason"] = "request_cap"
            elif outcome in ("failed", "refused"):
                kwargs["reason"] = "lock_conflict"
            res = triggered.build_result(VALID_HANDOFF_ID, outcome, 1, 1 if outcome == "collected" else 0, **kwargs)
            parsed = parse_contract_stdout(triggered.format_result_line(res), VALID_HANDOFF_ID, code)
            self.assertEqual(parsed["outcome"], outcome)


class FakePlaywrightHarness:
    """Offline fake Playwright / Browser / Context / Page for testing real ``cli._browser``."""

    def __init__(
        self,
        *,
        page_urls: list[str],
        lock_path: Path,
        events: list[str],
        tab_ops: list[str],
        connect_error: Exception | None = None,
        reset_frames_error: Exception | None = None,
    ):
        self.lock_path = lock_path
        self.events = events
        self.tab_ops = tab_ops
        self.connect_error = connect_error
        self.reset_frames_error = reset_frames_error
        self.stopped = False
        self.lock_held_at_stop: bool | None = None
        self.connect_urls: list[str] = []

        harness = self

        class FakePage:
            def __init__(self, url: str, context):
                self.url = url
                self.context = context
                self.frames: list = []
                self.eval_calls: list[str] = []

            async def evaluate(self, script, *_args):
                self.eval_calls.append(script)
                if harness.reset_frames_error is not None:
                    raise harness.reset_frames_error
                return 0

            async def close(self):
                harness.tab_ops.append("page.close")

            def is_closed(self):
                return False

        class FakeContext:
            def __init__(self):
                self.pages = [FakePage(url, self) for url in page_urls]
                self.listeners: list = []

            def on(self, event, listener):
                self.listeners.append((event, listener))

            def remove_listener(self, event, listener):
                self.listeners.remove((event, listener))

            async def new_page(self):
                harness.tab_ops.append("context.new_page")
                raise AssertionError("context.new_page must not be called")

            async def new_cdp_session(self, _page):
                harness.tab_ops.append("context.new_cdp_session")
                raise AssertionError("context.new_cdp_session must not be called")

        class FakeBrowser:
            def __init__(self):
                self.contexts = [FakeContext()]

            async def new_page(self):
                harness.tab_ops.append("browser.new_page")
                raise AssertionError("browser.new_page must not be called")

            async def new_context(self):
                harness.tab_ops.append("browser.new_context")
                raise AssertionError("browser.new_context must not be called")

            async def close(self):
                harness.tab_ops.append("browser.close")
                raise AssertionError("browser.close must not be called")

            def is_connected(self):
                return True

        class FakeChromium:
            async def connect_over_cdp(self, url: str):
                harness.connect_urls.append(url)
                harness.events.append("connect_over_cdp")
                if harness.connect_error is not None:
                    raise harness.connect_error
                return FakeBrowser()

        class FakePlaywrightInstance:
            def __init__(self):
                self.chromium = FakeChromium()

            async def stop(self):
                harness.stopped = True
                harness.lock_held_at_stop = is_lock_held(harness.lock_path)
                harness.events.append("playwright.stop")

        class FakeAsyncPlaywrightStarter:
            async def start(self):
                harness.events.append("playwright.start")
                return FakePlaywrightInstance()

        self._starter = FakeAsyncPlaywrightStarter()

    def make_modules(self) -> dict[str, types.ModuleType]:
        pkg = types.ModuleType("playwright")
        async_api = types.ModuleType("playwright.async_api")
        async_api.async_playwright = lambda: self._starter
        pkg.async_api = async_api
        return {"playwright": pkg, "playwright.async_api": async_api}


class CapsAndDeadlineTests(_BaseTriggeredTest):
    def _make_runtime(self, *, clock: Clock, monotonic_clock: Clock):
        transport = FakeTransport(clock, default=excel())

        class DummyPlaywright:
            async def stop(self):
                pass

        async def fake_browser(_prov):
            return DummyPlaywright(), transport, None, None

        async def fast_sleep(seconds: float) -> None:
            clock.advance(seconds)
            monotonic_clock.advance(seconds)

        def clocked_engine(*args, **kwargs):
            return Engine(*args, clock=clock, **kwargs)

        async def collect_with_fast_sleep(engine, spec, period, **kwargs):
            return await triggered.collect_triggered_item(
                engine, spec, period, sleep_fn=fast_sleep, **kwargs
            )

        return transport, fake_browser, clocked_engine, collect_with_fast_sleep

    async def test_request_cap_stops_at_max_requests_and_leaves_remaining_scope_pending(self):
        clock = Clock()
        mono = Clock(1000.0)
        transport, fake_browser, clocked_engine, collect_fn = self._make_runtime(clock=clock, monotonic_clock=mono)

        res, code = await triggered.run_triggered(
            self.province,
            **self._base_kwargs(dataset="scoped3_report", period=TODAY, max_requests=2, deadline_seconds=120),
            browser_fn=fake_browser,
            engine_cls=clocked_engine,
            collect_fn=collect_fn,
            monotonic=mono,
        )
        parsed = parse_contract_stdout(triggered.format_result_line(res), VALID_HANDOFF_ID, code)
        self.assertEqual(parsed["outcome"], "partial_budget_cap")
        self.assertEqual(parsed["reason"], "request_cap")
        self.assertEqual(parsed["requests_used"], 2)
        self.assertEqual(parsed["items_collected"], 2)
        self.assertEqual(code, 0)
        self.assertEqual([req["body"]["unit"] for req in transport.sent], ["U1", "U2"])

        spec = self.province.datasets()["scoped3_report"]
        keys = [k for k, _ in spec.scope_items()]
        ledger = Ledger(self.province.instance() / "ledger.sqlite3")
        try:
            self.assertEqual(ledger.unsettled(), [])
            self.assertEqual(ledger.task("scoped3_report", TODAY, keys[0])["status"], "saved")
            self.assertEqual(ledger.task("scoped3_report", TODAY, keys[1])["status"], "saved")
            third = ledger.task("scoped3_report", TODAY, keys[2])
            self.assertIsNotNone(third)
            self.assertEqual(third["status"], "pending")
        finally:
            ledger.close()

    async def test_room_smaller_than_max_requests_and_watch_above_reserve(self):
        # hourly_total_cap=50, pmos=18, watch=30 > reserve=20 => room = 50 - 18 - max(30, 20) = 2.
        # (Using reserve=20 instead of actual watch=30 would wrongly yield room=12.)
        tight_budget = write_budget_file(
            self.tmp.path / "tight_budget.json",
            valid_budget_payload(
                hourly_total_cap=50,
                pmos_requests_1h=18,
                watch_requests_1h=30,
                watch_reserve_per_hour=20,
            ),
        )
        clock = Clock()
        mono = Clock(1000.0)
        transport, fake_browser, clocked_engine, collect_fn = self._make_runtime(clock=clock, monotonic_clock=mono)

        res, code = await triggered.run_triggered(
            self.province,
            **self._base_kwargs(
                dataset="scoped3_report",
                period=TODAY,
                max_requests=5,
                deadline_seconds=120,
                shared_budget_file=str(tight_budget),
            ),
            browser_fn=fake_browser,
            engine_cls=clocked_engine,
            collect_fn=collect_fn,
            monotonic=mono,
        )
        parsed = parse_contract_stdout(triggered.format_result_line(res), VALID_HANDOFF_ID, code)
        self.assertEqual(
            (parsed["outcome"], parsed["reason"], parsed["requests_used"], parsed["items_collected"]),
            ("partial_budget_cap", "request_cap", 2, 2),
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(transport.sent), 2)

    async def test_room_non_positive_returns_budget_exhausted_without_browser(self):
        cases = [
            ("room_zero_by_reserve", valid_budget_payload(hourly_total_cap=60, pmos_requests_1h=40, watch_requests_1h=5, watch_reserve_per_hour=20)),
            ("room_zero_by_watch", valid_budget_payload(hourly_total_cap=60, pmos_requests_1h=25, watch_requests_1h=35, watch_reserve_per_hour=20)),
            ("room_negative", valid_budget_payload(hourly_total_cap=60, pmos_requests_1h=35, watch_requests_1h=30, watch_reserve_per_hour=20)),
        ]
        for label, payload in cases:
            with self.subTest(case=label):
                bpath = write_budget_file(self.tmp.path / f"{label}.json", payload)
                browser_called = False

                async def fail_browser(_prov):
                    nonlocal browser_called
                    browser_called = True
                    raise AssertionError("must not attach browser when room <= 0")

                res, code = await triggered.run_triggered(
                    self.province,
                    **self._base_kwargs(shared_budget_file=str(bpath)),
                    browser_fn=fail_browser,
                )
                self.assertFalse(browser_called)
                self.assertFalse(is_lock_held(self.province.instance() / "state" / ".worker.lock"))
                parsed = parse_contract_stdout(triggered.format_result_line(res), VALID_HANDOFF_ID, code)
                self.assertEqual(
                    (parsed["outcome"], parsed["reason"], parsed["requests_used"], parsed["items_collected"]),
                    ("partial_budget_cap", "budget_exhausted", 0, 0),
                )
                self.assertEqual(code, 0)

    async def test_deadline_reached_stops_before_second_request(self):
        clock = Clock()
        mono = Clock(500.0)
        transport = FakeTransport(clock, default=excel())
        orig_send = transport.send

        async def slow_send(request):
            resp = await orig_send(request)
            # First request takes 16s; with timeout=45 and deadline=60, 16 + 45 = 61 > 60.
            mono.advance(16.0)
            return resp

        transport.send = slow_send

        class DummyPlaywright:
            async def stop(self):
                pass

        async def fake_browser(_prov):
            return DummyPlaywright(), transport, None, None

        async def fast_sleep(seconds: float) -> None:
            clock.advance(seconds)
            mono.advance(seconds)

        res, code = await triggered.run_triggered(
            self.province,
            **self._base_kwargs(dataset="scoped3_report", period=TODAY, max_requests=5, deadline_seconds=60),
            browser_fn=fake_browser,
            engine_cls=lambda *a, **kw: Engine(*a, clock=clock, **kw),
            collect_fn=lambda eng, spec, period, **kw: triggered.collect_triggered_item(
                eng, spec, period, sleep_fn=fast_sleep, **kw
            ),
            monotonic=mono,
        )
        parsed = parse_contract_stdout(triggered.format_result_line(res), VALID_HANDOFF_ID, code)
        self.assertEqual(
            (parsed["outcome"], parsed["reason"], parsed["requests_used"], parsed["items_collected"]),
            ("partial_budget_cap", "deadline_reached", 1, 1),
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(transport.sent), 1)

    async def test_deadline_reached_before_first_request_is_partial_budget_cap_not_already_collected(self):
        clock = Clock()
        mono = Clock(500.0)
        transport = FakeTransport(clock, default=excel())

        class DummyPlaywright:
            async def stop(self):
                pass

        async def slow_browser(_prov):
            # Attaching browser already consumed 20s; with timeout=45 and deadline=60, 20 + 45 > 60.
            mono.advance(20.0)
            return DummyPlaywright(), transport, None, None

        res, code = await triggered.run_triggered(
            self.province,
            **self._base_kwargs(dataset="load", period=TODAY, max_requests=5, deadline_seconds=60),
            browser_fn=slow_browser,
            engine_cls=lambda *a, **kw: Engine(*a, clock=clock, **kw),
            collect_fn=triggered.collect_triggered_item,
            monotonic=mono,
        )
        parsed = parse_contract_stdout(triggered.format_result_line(res), VALID_HANDOFF_ID, code)
        self.assertEqual(
            (parsed["outcome"], parsed["reason"], parsed["requests_used"], parsed["items_collected"]),
            ("partial_budget_cap", "deadline_reached", 0, 0),
        )
        self.assertEqual(code, 0)
        self.assertEqual(transport.sent, [])

    async def test_deadline_reached_after_spacing_wait_stops_without_sending(self):
        clock = Clock()
        mono = Clock(500.0)
        transport = FakeTransport(clock, default=excel())
        orig_send = transport.send

        async def send_14s(request):
            resp = await orig_send(request)
            mono.advance(14.0)  # 14 + 45 = 59 <= 60; wait=1s -> 14 + 1 + 45 = 60 <= 60
            return resp

        transport.send = send_14s

        class DummyPlaywright:
            async def stop(self):
                pass

        async def fake_browser(_prov):
            return DummyPlaywright(), transport, None, None

        async def overrun_sleep(seconds: float) -> None:
            clock.advance(seconds)
            mono.advance(seconds + 0.5)  # Actual sleep ran slightly over -> 15.5 + 45 = 60.5 > 60

        res, code = await triggered.run_triggered(
            self.province,
            **self._base_kwargs(dataset="scoped3_report", period=TODAY, max_requests=5, deadline_seconds=60),
            browser_fn=fake_browser,
            engine_cls=lambda *a, **kw: Engine(*a, clock=clock, **kw),
            collect_fn=lambda eng, spec, period, **kw: triggered.collect_triggered_item(
                eng, spec, period, sleep_fn=overrun_sleep, **kw
            ),
            monotonic=mono,
        )
        parsed = parse_contract_stdout(triggered.format_result_line(res), VALID_HANDOFF_ID, code)
        self.assertEqual(
            (parsed["outcome"], parsed["reason"], parsed["requests_used"], parsed["items_collected"]),
            ("partial_budget_cap", "deadline_reached", 1, 1),
        )
        self.assertEqual(len(transport.sent), 1)

    async def test_deadline_too_short_refuses_before_lock_and_browser(self):
        # Default request_timeout_seconds is 45, so minimum allowed deadline is 50.
        lock_called = False
        browser_called = False

        def fail_lock(_instance):
            nonlocal lock_called
            lock_called = True
            raise AssertionError("must not acquire lock when deadline_too_short")

        async def fail_browser(_prov):
            nonlocal browser_called
            browser_called = True
            raise AssertionError("must not attach browser when deadline_too_short")

        res, code = await triggered.run_triggered(
            self.province,
            **self._base_kwargs(deadline_seconds=49),
            lock_fn=fail_lock,
            browser_fn=fail_browser,
        )
        self.assertFalse(lock_called)
        self.assertFalse(browser_called)
        parsed = parse_contract_stdout(triggered.format_result_line(res), VALID_HANDOFF_ID, code)
        self.assertEqual((parsed["outcome"], parsed["reason"]), ("refused", "deadline_too_short"))

        # Exact boundary 50 passes local validation.
        spec, err = triggered.validate_triggered_args(self.province, **self._base_kwargs(deadline_seconds=50))
        self.assertIsNone(err)
        self.assertIsNotNone(spec)


class AttachCleanupGateErrorAndShanxiTabTests(_BaseTriggeredTest):
    async def test_gate_unexpected_exception_refuses_as_state_unreadable_without_browser(self):
        browser_called = False

        async def fail_browser(_prov):
            nonlocal browser_called
            browser_called = True
            raise AssertionError("must not attach browser when gate raises")

        # Case 1: real corrupted ledger.sqlite3 triggers sqlite3.DatabaseError inside gate.
        instance = self.province.instance()
        instance.mkdir(parents=True, exist_ok=True)
        (instance / "ledger.sqlite3").write_bytes(b"not a valid sqlite database header")

        res, code = await triggered.run_triggered(
            self.province,
            **self._base_kwargs(),
            browser_fn=fail_browser,
        )
        self.assertFalse(browser_called)
        self.assertFalse(is_lock_held(instance / "state" / ".worker.lock"))
        parsed = parse_contract_stdout(triggered.format_result_line(res), VALID_HANDOFF_ID, code)
        self.assertEqual((parsed["outcome"], parsed["reason"]), ("refused", "state_unreadable"))

        # Case 2: injected gate_fn raising arbitrary RuntimeError.
        def broken_gate(*_args):
            raise RuntimeError("unexpected disk failure")

        res2, code2 = await triggered.run_triggered(
            self.province,
            **self._base_kwargs(),
            browser_fn=fail_browser,
            gate_fn=broken_gate,
        )
        self.assertFalse(browser_called)
        self.assertFalse(is_lock_held(instance / "state" / ".worker.lock"))
        parsed2 = parse_contract_stdout(triggered.format_result_line(res2), VALID_HANDOFF_ID, code2)
        self.assertEqual((parsed2["outcome"], parsed2["reason"]), ("refused", "state_unreadable"))

    async def test_attach_failure_stops_playwright_before_releasing_lock(self):
        lock_path = self.province.instance() / "state" / ".worker.lock"
        cases = [
            # 0 site pages -> AttachError("site_page_missing") -> reason preserved verbatim
            ("site_page_missing", [], None, None, "site_page_missing", None),
            # AttachError whose message doesn't match CODE_RE -> attach_failed
            ("missing_cdp_and_profile", [], None, None, "attach_failed", {"cdp_url": None, "profile_dir": None}),
            # connect_over_cdp raises arbitrary exception -> attach_failed
            ("connect_over_cdp_error", [], RuntimeError("cdp refused"), None, "attach_failed", None),
            # reset_frames fails after attach -> playwright still stopped before unlock
            ("reset_frames_error", ["https://pmos.test.sgcc.com.cn/app/#/home"], None, RuntimeError("eval boom"), "attach_failed", None),
        ]
        for label, urls, conn_err, reset_err, expected_reason, browser_override in cases:
            with self.subTest(case=label):
                events: list[str] = []
                tab_ops: list[str] = []
                harness = FakePlaywrightHarness(
                    page_urls=urls,
                    lock_path=lock_path,
                    events=events,
                    tab_ops=tab_ops,
                    connect_error=conn_err,
                    reset_frames_error=reset_err,
                )
                browser_json = self.province.instance() / "browser.json"
                if browser_override is not None:
                    browser_json.parent.mkdir(parents=True, exist_ok=True)
                    browser_json.write_text(json.dumps(browser_override), encoding="utf-8")
                elif browser_json.exists():
                    browser_json.unlink()

                orig_close = os.close
                held_lock_fd: list[int] = []

                def tracked_lock(instance: Path) -> int:
                    fd = acquire_worker_lock(instance)
                    held_lock_fd.append(fd)
                    events.append("acquire_lock")
                    return fd

                def tracked_close(fd: int):
                    if held_lock_fd and fd == held_lock_fd[-1]:
                        events.append("release_lock")
                    return orig_close(fd)

                with patch.dict(sys.modules, harness.make_modules()), \
                        patch.dict(os.environ, {"NODE_OPTIONS": "", "PMOS_DRIVER_STATE": ""}), \
                        patch("pmos.triggered.os.close", side_effect=tracked_close):
                    res, code = await triggered.run_triggered(
                        self.province,
                        **self._base_kwargs(),
                        lock_fn=tracked_lock,
                        browser_fn=cli._browser,
                        collect_fn=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("must not collect")),
                    )

                self.assertTrue(harness.stopped, "playwright.stop() must be called on attach failure")
                self.assertTrue(harness.lock_held_at_stop, "lock MUST still be held while playwright.stop() runs")
                self.assertFalse(is_lock_held(lock_path), "lock must be released after run_triggered returns")
                self.assertIn("playwright.stop", events)
                self.assertIn("release_lock", events)
                self.assertLess(events.index("acquire_lock"), events.index("playwright.start"))
                self.assertLess(events.index("playwright.stop"), events.index("release_lock"))
                parsed = parse_contract_stdout(triggered.format_result_line(res), VALID_HANDOFF_ID, code)
                self.assertEqual((parsed["outcome"], parsed["reason"]), ("failed", expected_reason))
                self.assertEqual((parsed["requests_used"], parsed["items_collected"]), (0, 0))

    async def test_shanxi_single_tab_never_opens_or_closes_pages(self):
        shanxi = Province.load("shanxi")
        self._grant_handoff(province_id="shanxi", scope=["queryMarketClearingRT"], budget=5)
        instance = shanxi.instance()
        (instance / "browser.json").write_text(json.dumps({"cdp_url": "http://127.0.0.1:9222"}), encoding="utf-8")
        lock_path = instance / "state" / ".worker.lock"

        events: list[str] = []
        tab_ops: list[str] = []
        harness = FakePlaywrightHarness(
            page_urls=[
                "about:blank",
                "https://pmos.sx.sgcc.com.cn/pxf-settlement-outnetpub/#/index",
            ],
            lock_path=lock_path,
            events=events,
            tab_ops=tab_ops,
        )

        async def fake_collect(engine: Engine, spec, period: str, **_kwargs):
            self.assertEqual(engine.province.id, "shanxi")
            self.assertEqual(spec.id, "queryMarketClearingRT")
            self.assertEqual(period, TODAY)
            events.append("collect")
            return {"outcome": "collected", "requests_used": 1, "items_collected": 1}

        with patch.dict(sys.modules, harness.make_modules()), \
                patch.dict(os.environ, {"NODE_OPTIONS": "", "PMOS_DRIVER_STATE": ""}):
            res, code = await triggered.run_triggered(
                shanxi,
                **self._base_kwargs(dataset="queryMarketClearingRT", period=TODAY),
                browser_fn=cli._browser,
                collect_fn=fake_collect,
            )

        self.assertEqual(tab_ops, [], f"shanxi must never open/close tabs or browser: {tab_ops}")
        self.assertTrue(harness.stopped)
        self.assertTrue(harness.lock_held_at_stop)
        self.assertFalse(is_lock_held(lock_path))
        self.assertEqual(events, ["playwright.start", "connect_over_cdp", "collect", "playwright.stop"])
        parsed = parse_contract_stdout(triggered.format_result_line(res), VALID_HANDOFF_ID, code)
        self.assertEqual((parsed["outcome"], parsed["requests_used"], parsed["items_collected"]), ("collected", 1, 1))

    async def test_shanxi_two_site_pages_fails_with_site_page_not_unique_and_zero_requests(self):
        shanxi = Province.load("shanxi")
        self._grant_handoff(province_id="shanxi", scope=["queryMarketClearingRT"], budget=5)
        instance = shanxi.instance()
        (instance / "browser.json").write_text(json.dumps({"cdp_url": "http://127.0.0.1:9222"}), encoding="utf-8")
        lock_path = instance / "state" / ".worker.lock"

        events: list[str] = []
        tab_ops: list[str] = []
        harness = FakePlaywrightHarness(
            page_urls=[
                "https://pmos.sx.sgcc.com.cn/pxf-settlement-outnetpub/#/page1",
                "https://pmos.sx.sgcc.com.cn/pxf-settlement-outnetpub/#/page2",
            ],
            lock_path=lock_path,
            events=events,
            tab_ops=tab_ops,
        )
        collect_called = False

        async def should_not_collect(*_args, **_kwargs):
            nonlocal collect_called
            collect_called = True
            raise AssertionError("must not collect when two site pages are open")

        with patch.dict(sys.modules, harness.make_modules()), \
                patch.dict(os.environ, {"NODE_OPTIONS": "", "PMOS_DRIVER_STATE": ""}):
            res, code = await triggered.run_triggered(
                shanxi,
                **self._base_kwargs(dataset="queryMarketClearingRT", period=TODAY),
                browser_fn=cli._browser,
                collect_fn=should_not_collect,
            )

        self.assertFalse(collect_called)
        self.assertEqual(tab_ops, [])
        self.assertTrue(harness.stopped)
        self.assertTrue(harness.lock_held_at_stop)
        self.assertFalse(is_lock_held(lock_path))
        parsed = parse_contract_stdout(triggered.format_result_line(res), VALID_HANDOFF_ID, code)
        self.assertEqual((parsed["outcome"], parsed["reason"]), ("failed", "site_page_not_unique"))
        self.assertEqual((parsed["requests_used"], parsed["items_collected"]), (0, 0))

        ledger = Ledger(instance / "ledger.sqlite3")
        try:
            self.assertEqual(ledger.db.execute("SELECT COUNT(*) FROM attempts").fetchone()[0], 0)
        finally:
            ledger.close()


def _strip_at(obj):
    if isinstance(obj, dict):
        return {k: _strip_at(v) for k, v in obj.items() if k != "at"}
    if isinstance(obj, list):
        return [_strip_at(item) for item in obj]
    return obj


def _snapshot_instance(instance: Path) -> dict:
    """Capture durable state/ and ledger facts (excluding timestamps) to compare tick() vs collect-triggered."""
    state = StateStore(instance / "state")
    ledger = Ledger(instance / "ledger.sqlite3")
    try:
        tasks = [
            (r["dataset"], r["period"], r["scope"], r["status"], r["attempts"], r["artifact_sha256"], r["reason"])
            for r in ledger.db.execute("SELECT * FROM tasks ORDER BY dataset, period, scope")
        ]
        attempts = [
            (r["kind"], r["dataset"], r["period"], r["scope"], r["outcome"], r["http_status"], r["business_status"], r["reason"])
            for r in ledger.db.execute("SELECT * FROM attempts ORDER BY id")
        ]
    finally:
        ledger.close()
    return {
        "block": _strip_at(state.read("block")),
        "dataset_holds": _strip_at(state.read("dataset_holds")),
        "isolated_items": _strip_at(state.read("isolated_items")),
        "tasks": tasks,
        "attempts": attempts,
    }


class FaultHandlingAuthAndNewGatesTests(_BaseTriggeredTest):
    async def test_auth_check_before_first_request_blocks_without_sending(self):
        lock_path = self.province.instance() / "state" / ".worker.lock"
        events: list[str] = []
        transport = FakeTransport(Clock(), default=excel())

        class FakePlaywright:
            async def stop(self_pw):
                self.assertTrue(is_lock_held(lock_path), "lock must still be held during playwright.stop()")
                events.append("browser_detach")

        async def check_session():
            events.append("check_session")
            return Fault("auth_expired", "auth")

        async def fake_browser(_prov):
            events.append("browser_attach")
            return FakePlaywright(), transport, check_session, None

        class TrackedEngine(Engine):
            def release(self_eng) -> None:
                super().release()
                self.assertFalse(is_lock_held(lock_path))
                events.append("release_lock")

        res, code = await triggered.run_triggered(
            self.province,
            **self._base_kwargs(dataset="load", period=TODAY),
            browser_fn=fake_browser,
            engine_cls=TrackedEngine,
            collect_fn=triggered.collect_triggered_item,
        )
        self.assertEqual(events, ["browser_attach", "check_session", "browser_detach", "release_lock"])
        self.assertEqual(transport.sent, [])
        parsed = parse_contract_stdout(triggered.format_result_line(res), VALID_HANDOFF_ID, code)
        self.assertEqual(
            (parsed["outcome"], parsed["block_category"], parsed["reason"], parsed["requests_used"], parsed["items_collected"]),
            ("blocked", "auth", "auth_expired", 0, 0),
        )
        block = StateStore(self.province.instance() / "state").blocked()
        self.assertIsNotNone(block)
        self.assertEqual((block["category"], block["reason"], block["keepalive_allowed"]), ("auth", "auth_expired", False))

        ledger = Ledger(self.province.instance() / "ledger.sqlite3")
        try:
            self.assertEqual(ledger.db.execute("SELECT COUNT(*) FROM attempts").fetchone()[0], 0)
        finally:
            ledger.close()

    async def test_auth_lost_on_second_scope_fault_blocks_with_accurate_counts_and_no_pending(self):
        prov = make_province(
            self.tmp.path / "auth2",
            [self.scoped3_spec],
            policy={"response_interval_seconds": 1, "isolate_items": ["network", "site_data", "unknown"]},
        )
        clock = Clock()
        mono = Clock(1000.0)
        transport = FakeTransport(clock)
        # First scope succeeds, second scope gets HTTP 500 (isolated), then check_session detects logout.
        transport.queue = [excel(), Response(500, "text/plain", b"server error")]
        logged_out = {"value": False}
        orig_send = transport.send

        async def send_and_logout(req):
            resp = await orig_send(req)
            if resp.status == 500:
                logged_out["value"] = True
            return resp

        transport.send = send_and_logout

        async def check_session():
            return Fault("auth_expired", "auth") if logged_out["value"] else None

        class DummyPlaywright:
            async def stop(self):
                pass

        async def fake_browser(_prov):
            return DummyPlaywright(), transport, check_session, None

        async def fast_sleep(seconds: float) -> None:
            clock.advance(seconds)
            mono.advance(seconds)

        res, code = await triggered.run_triggered(
            prov,
            **self._base_kwargs(dataset="scoped3_report", period=TODAY, max_requests=5, deadline_seconds=120),
            browser_fn=fake_browser,
            engine_cls=lambda *a, **kw: Engine(*a, clock=clock, **kw),
            collect_fn=lambda eng, spec, period, **kw: triggered.collect_triggered_item(
                eng, spec, period, sleep_fn=fast_sleep, **kw
            ),
            monotonic=mono,
        )
        parsed = parse_contract_stdout(triggered.format_result_line(res), VALID_HANDOFF_ID, code)
        self.assertEqual(
            (parsed["outcome"], parsed["block_category"], parsed["reason"], parsed["requests_used"], parsed["items_collected"]),
            ("blocked", "auth", "auth_expired", 2, 1),
        )
        self.assertEqual(len(transport.sent), 2, "must stop immediately and never send third scope")
        block = StateStore(prov.instance() / "state").blocked()
        self.assertIsNotNone(block)
        self.assertEqual((block["category"], block["reason"]), ("auth", "auth_expired"))

        ledger = Ledger(prov.instance() / "ledger.sqlite3")
        try:
            self.assertEqual(ledger.unsettled(), [])
        finally:
            ledger.close()

    async def test_fault_side_effects_match_tick_exactly(self):
        cases = [
            # 1. Single-item isolation (HTTP 500 with network in isolate_items)
            (
                "single_item_isolated",
                {"response_interval_seconds": 1, "isolate_items": ["network", "site_data", "unknown", "permission"]},
                Response(500, "text/plain", b"upstream error"),
                ("failed", None, "http_error", 1),
            ),
            # 2. Dataset hold on site_data (invalid workbook, isolate_items empty -> quarantined hold)
            (
                "dataset_held_site_data",
                {"response_interval_seconds": 1, "isolate_items": []},
                Response(200, "application/vnd.ms-excel", b"not-a-valid-xlsx"),
                ("failed", None, "workbook_format_unexpected", 1),
            ),
            # 3. Dataset hold on proven unsent local fault (even when isolate_items is enabled)
            (
                "dataset_held_unsent",
                {"response_interval_seconds": 1, "isolate_items": ["network", "site_data", "unknown", "permission"]},
                Fault("native_module_missing", "local", unsent=True),
                ("failed", None, "native_module_missing", 0),
            ),
            # 4. Province block on rate_limit (HTTP 429)
            (
                "province_blocked_rate_limit",
                {"response_interval_seconds": 1, "isolate_items": ["network", "site_data", "unknown", "permission"]},
                Response(429, "text/plain", b"too many requests"),
                ("blocked", "rate_limit", "rate_limited", 1),
            ),
            # 5. Province block on auth (HTTP 401)
            (
                "province_blocked_auth",
                {"response_interval_seconds": 1, "isolate_items": ["network", "site_data", "unknown", "permission"]},
                Response(401, "text/plain", b"unauthorized"),
                ("blocked", "auth", "auth_expired", 1),
            ),
        ]
        for label, policy_cfg, queued_item, expected in cases:
            with self.subTest(case=label):
                ds_def = dataset("report", status="enabled", start=TODAY)

                # Side A: run Engine.tick()
                tick_root = self.tmp.path / f"tick_{label}"
                tick_data = tick_root / "data"
                tick_prov = make_province(tick_root, [ds_def], policy=policy_cfg)
                tick_clock = Clock()
                tick_transport = FakeTransport(tick_clock)
                tick_transport.queue = [queued_item]
                with patch.dict(os.environ, {"PMOS_DATA": str(tick_data)}):
                    tick_engine = Engine(tick_prov, tick_transport, clock=tick_clock)
                    try:
                        tick_engine.state.set_control(collect=True)
                        await tick_engine.tick()
                    finally:
                        tick_engine.release()
                    tick_snap = _snapshot_instance(tick_prov.instance())

                # Side B: run collect-triggered
                trig_root = self.tmp.path / f"trig_{label}"
                trig_data = trig_root / "data"
                trig_prov = make_province(trig_root, [ds_def], policy=policy_cfg)
                trig_clock = Clock()
                trig_transport = FakeTransport(trig_clock)
                trig_transport.queue = [queued_item]

                class DummyPlaywright:
                    async def stop(self):
                        pass

                async def fake_browser(_p):
                    return DummyPlaywright(), trig_transport, None, None

                with patch.dict(os.environ, {"PMOS_DATA": str(trig_data)}):
                    res, code = await triggered.run_triggered(
                        trig_prov,
                        **self._base_kwargs(dataset="report", period=TODAY),
                        browser_fn=fake_browser,
                        engine_cls=lambda *a, **kw: Engine(*a, clock=trig_clock, **kw),
                        collect_fn=triggered.collect_triggered_item,
                    )
                    trig_snap = _snapshot_instance(trig_prov.instance())

                self.assertEqual(trig_snap, tick_snap, f"durable state/ledger mismatch for {label}")
                parsed = parse_contract_stdout(triggered.format_result_line(res), VALID_HANDOFF_ID, code)
                exp_outcome, exp_cat, exp_reason, exp_req = expected
                self.assertEqual(parsed["outcome"], exp_outcome)
                self.assertEqual(parsed.get("block_category"), exp_cat)
                self.assertEqual(parsed.get("reason"), exp_reason)
                self.assertEqual(parsed["requests_used"], exp_req)
                self.assertEqual(parsed["items_collected"], 0)

    async def test_isolated_fault_stops_remaining_scopes(self):
        prov = make_province(
            self.tmp.path / "stop_after_iso",
            [self.scoped3_spec],
            policy={"response_interval_seconds": 1, "isolate_items": ["unknown", "network"]},
        )
        clock = Clock()
        mono = Clock(1000.0)
        transport = FakeTransport(clock)
        transport.queue = [excel(), Response(500, "text/plain", b"fail"), excel()]

        class DummyPlaywright:
            async def stop(self):
                pass

        async def fast_sleep(seconds: float) -> None:
            clock.advance(seconds)
            mono.advance(seconds)

        res, code = await triggered.run_triggered(
            prov,
            **self._base_kwargs(dataset="scoped3_report", period=TODAY, max_requests=5, deadline_seconds=120),
            browser_fn=lambda _p: asyncio.sleep(0, result=(DummyPlaywright(), transport, None, None)),
            engine_cls=lambda *a, **kw: Engine(*a, clock=clock, **kw),
            collect_fn=lambda eng, spec, period, **kw: triggered.collect_triggered_item(
                eng, spec, period, sleep_fn=fast_sleep, **kw
            ),
            monotonic=mono,
        )
        parsed = parse_contract_stdout(triggered.format_result_line(res), VALID_HANDOFF_ID, code)
        self.assertEqual((parsed["outcome"], parsed["reason"], parsed["requests_used"], parsed["items_collected"]),
                         ("failed", "http_error", 2, 1))
        self.assertEqual(len(transport.sent), 2, "must not proceed to third scope after isolated fault")

    async def test_spacing_retries_once_then_succeeds_and_three_consecutive_fails(self):
        # Case 1: first collect raises spacing_not_elapsed, second succeeds.
        clock = Clock()
        mono = Clock(1000.0)
        transport = FakeTransport(clock, default=excel())
        calls = {"n": 0}

        class DummyPlaywright:
            async def stop(self):
                pass

        class SpacingOnceEngine(Engine):
            async def collect(self_eng, spec, period, scope=""):
                calls["n"] += 1
                if calls["n"] == 1:
                    raise Fault("spacing_not_elapsed", "local")
                return await super().collect(spec, period, scope)

        res, code = await triggered.run_triggered(
            self.province,
            **self._base_kwargs(dataset="load", period=TODAY),
            browser_fn=lambda _p: asyncio.sleep(0, result=(DummyPlaywright(), transport, None, None)),
            engine_cls=lambda *a, **kw: SpacingOnceEngine(*a, clock=clock, **kw),
            collect_fn=triggered.collect_triggered_item,
            monotonic=mono,
        )
        parsed = parse_contract_stdout(triggered.format_result_line(res), VALID_HANDOFF_ID, code)
        self.assertEqual(calls["n"], 2)
        self.assertEqual((parsed["outcome"], parsed["requests_used"], parsed["items_collected"]), ("collected", 1, 1))

        # Case 2: 3 consecutive spacing_not_elapsed -> failed/spacing_not_elapsed without blocking province.
        prov2_data = self.tmp.path / "spacing3_data"
        prov2 = make_province(self.tmp.path / "spacing3", [dataset("load", status="enabled", start=TODAY)],
                              policy={"response_interval_seconds": 1})
        calls2 = {"n": 0}

        class AlwaysSpacingEngine(Engine):
            async def collect(self_eng, spec, period, scope=""):
                calls2["n"] += 1
                raise Fault("spacing_not_elapsed", "local")

        with patch.dict(os.environ, {"PMOS_DATA": str(prov2_data)}):
            res2, code2 = await triggered.run_triggered(
                prov2,
                **self._base_kwargs(dataset="load", period=TODAY),
                browser_fn=lambda _p: asyncio.sleep(0, result=(DummyPlaywright(), FakeTransport(clock), None, None)),
                engine_cls=lambda *a, **kw: AlwaysSpacingEngine(*a, clock=clock, **kw),
                collect_fn=triggered.collect_triggered_item,
                monotonic=mono,
            )
            self.assertIsNone(StateStore(prov2.instance() / "state").blocked())
        parsed2 = parse_contract_stdout(triggered.format_result_line(res2), VALID_HANDOFF_ID, code2)
        self.assertEqual(calls2["n"], 3)
        self.assertEqual((parsed2["outcome"], parsed2["reason"], parsed2["requests_used"], parsed2["items_collected"]),
                         ("failed", "spacing_not_elapsed", 0, 0))

    async def test_non_fault_exception_in_engine_collect_blocks_internal_error_and_outputs_json(self):
        lock_path = self.province.instance() / "state" / ".worker.lock"
        events: list[str] = []

        class FakePlaywright:
            async def stop(self_pw):
                self.assertTrue(is_lock_held(lock_path))
                events.append("browser_detach")

        class BuggyEngine(Engine):
            async def collect(self_eng, spec, period, scope=""):
                events.append("collect_bug")
                raise KeyError("unexpected internal bug")

            def release(self_eng) -> None:
                super().release()
                self.assertFalse(is_lock_held(lock_path))
                events.append("release_lock")

        res, code = await triggered.run_triggered(
            self.province,
            **self._base_kwargs(dataset="load", period=TODAY),
            browser_fn=lambda _p: asyncio.sleep(0, result=(FakePlaywright(), FakeTransport(Clock()), None, None)),
            engine_cls=BuggyEngine,
            collect_fn=triggered.collect_triggered_item,
        )
        self.assertEqual(events, ["collect_bug", "browser_detach", "release_lock"])
        parsed = parse_contract_stdout(triggered.format_result_line(res), VALID_HANDOFF_ID, code)
        self.assertEqual(
            (parsed["outcome"], parsed["block_category"], parsed["reason"], parsed["requests_used"], parsed["items_collected"]),
            ("blocked", "local", "internal_error", 0, 0),
        )
        block = StateStore(self.province.instance() / "state").blocked()
        self.assertIsNotNone(block)
        self.assertEqual((block["category"], block["reason"], block["keepalive_allowed"]), ("local", "internal_error", False))

    async def test_new_state_gates_positive_negative_and_shapes_without_browser(self):
        state_dir = self.province.instance() / "state"
        state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock_path = state_dir / ".worker.lock"

        async def fail_browser(_prov):
            raise AssertionError("must not attach browser when refused by gate")

        class DummyPlaywright:
            async def stop(self):
                pass

        async def ok_browser(_prov):
            return DummyPlaywright(), FakeTransport(Clock()), None, None

        async def ok_collect(_eng, _spec, _period, **_kw):
            return {"outcome": "collected", "requests_used": 1, "items_collected": 1}

        def clear_state_files():
            for name in ("dataset_holds.json", "query_lapse.json", "control.json"):
                (state_dir / name).unlink(missing_ok=True)

        # 1. dataset_holds: dict & list shapes (held vs not held vs unreadable)
        refusal_cases = [
            ("holds_dict_match", "dataset_holds.json", json.dumps({"load": {"reason": "x", "status": "paused"}}), "dataset_held"),
            ("holds_list_match", "dataset_holds.json", json.dumps(["other", "load"]), "dataset_held"),
            ("holds_corrupt", "dataset_holds.json", "{bad", "state_unreadable"),
            ("holds_bad_type", "dataset_holds.json", "123", "state_unreadable"),
            # 2. query_lapse
            ("query_lapse_present", "query_lapse.json", json.dumps({"dataset": "load", "service": "px-shop"}), "query_lapse_pending"),
            ("query_lapse_corrupt", "query_lapse.json", "{bad", "state_unreadable"),
            # 3. control.json paused
            ("control_paused", "control.json", json.dumps({"collect": True, "paused": True}), "pmos_paused"),
            ("control_stop_all_wins", "control.json", json.dumps({"stop_all": True, "paused": True}), "stop_all_requested"),
            ("control_corrupt", "control.json", "{bad", "state_unreadable"),
        ]
        for label, fname, content, expected_reason in refusal_cases:
            with self.subTest(refusal=label):
                clear_state_files()
                (state_dir / fname).write_text(content, encoding="utf-8")
                res, code = await triggered.run_triggered(
                    self.province,
                    **self._base_kwargs(dataset="load", period=TODAY),
                    browser_fn=fail_browser,
                )
                self.assertFalse(is_lock_held(lock_path))
                parsed = parse_contract_stdout(triggered.format_result_line(res), VALID_HANDOFF_ID, code)
                self.assertEqual((parsed["outcome"], parsed["reason"]), ("refused", expected_reason))

        # Positive (non-blocking) cases for all three new gates
        allow_cases = [
            ("holds_dict_other", "dataset_holds.json", json.dumps({"other_ds": {"reason": "x", "status": "paused"}})),
            ("holds_list_empty_shanxi_shape", "dataset_holds.json", "[]"),
            ("holds_list_other", "dataset_holds.json", json.dumps(["other_ds"])),
            ("query_lapse_null", "query_lapse.json", "null"),
            ("control_collect_false_not_blocked", "control.json", json.dumps({"collect": False, "paused": False})),
        ]
        for label, fname, content in allow_cases:
            with self.subTest(allow=label):
                clear_state_files()
                (state_dir / fname).write_text(content, encoding="utf-8")
                res, code = await triggered.run_triggered(
                    self.province,
                    **self._base_kwargs(dataset="load", period=TODAY),
                    browser_fn=ok_browser,
                    collect_fn=ok_collect,
                )
                self.assertFalse(is_lock_held(lock_path))
                parsed = parse_contract_stdout(triggered.format_result_line(res), VALID_HANDOFF_ID, code)
                self.assertEqual(parsed["outcome"], "collected")


class SigtermSettleAndCleanupUnitTests(_BaseTriggeredTest):
    async def test_cancel_settles_only_current_run_pending_attempts(self):
        # Seed a pre-existing pending attempt (id=1) and bypass gate_fn to verify we NEVER touch id <= before_attempt_id.
        ledger = Ledger(self.province.instance() / "ledger.sqlite3")
        try:
            old_attempt = ledger.begin("collect", "load", "2026-10-01")
        finally:
            ledger.close()

        lock_path = self.province.instance() / "state" / ".worker.lock"
        events: list[str] = []

        class FakePlaywright:
            async def stop(self_pw):
                self.assertTrue(is_lock_held(lock_path))
                events.append("browser_detach")

        class TrackedEngine(Engine):
            def release(self_eng) -> None:
                super().release()
                self.assertFalse(is_lock_held(lock_path))
                events.append("release_lock")

        async def fake_collect_leaving_pending(engine: Engine, spec, period: str, **_kwargs):
            # Simulate a new in-flight attempt created during this run, then cancelled before finish.
            engine.ledger.begin("collect", spec.id, period)
            events.append("send_cancelled")
            raise asyncio.CancelledError()

        res, code = await triggered.run_triggered(
            self.province,
            **self._base_kwargs(dataset="load", period=TODAY),
            gate_fn=lambda _p, _s, _per, _bf: {
                "allowed": True,
                "outcome": None,
                "reason": None,
                "account_alias": "offline-default",
                "budget": valid_budget_payload(),
            },
            browser_fn=lambda _p: asyncio.sleep(0, result=(FakePlaywright(), FakeTransport(Clock()), None, None)),
            engine_cls=TrackedEngine,
            collect_fn=fake_collect_leaving_pending,
        )
        self.assertEqual(events, ["send_cancelled", "browser_detach", "release_lock"])
        parsed = parse_contract_stdout(triggered.format_result_line(res), VALID_HANDOFF_ID, code)
        self.assertEqual((parsed["outcome"], parsed["reason"], parsed["requests_used"], parsed["items_collected"]),
                         ("failed", "interrupted", 1, 0))

        ledger = Ledger(self.province.instance() / "ledger.sqlite3")
        try:
            rows = list(ledger.db.execute("SELECT id, period, outcome, reason FROM attempts ORDER BY id"))
            self.assertEqual(len(rows), 2)
            # Pre-existing attempt untouched
            self.assertEqual((rows[0]["id"], rows[0]["outcome"], rows[0]["reason"]), (old_attempt, "pending", None))
            # Current run's attempt settled as unknown/interrupted
            self.assertEqual((rows[1]["period"], rows[1]["outcome"], rows[1]["reason"]), (TODAY, "unknown", "interrupted"))
        finally:
            ledger.close()

    async def test_cancel_settle_failure_returns_settle_failed_and_still_detaches_then_unlocks(self):
        lock_path = self.province.instance() / "state" / ".worker.lock"
        events: list[str] = []

        class FakePlaywright:
            async def stop(self_pw):
                self.assertTrue(is_lock_held(lock_path))
                events.append("browser_detach")

        class CancellingTransport(FakeTransport):
            async def send(self_tr, request):
                raise asyncio.CancelledError()

        class BrokenSettleEngine(Engine):
            def __init__(self_eng, *args, **kwargs):
                super().__init__(*args, **kwargs)
                orig_finish = self_eng.ledger.finish

                def broken_finish(*a, **kw):
                    events.append("settle_boom")
                    raise RuntimeError("database is locked")

                self_eng.ledger.finish = broken_finish
                self_eng._orig_finish = orig_finish

            def release(self_eng) -> None:
                super().release()
                self.assertFalse(is_lock_held(lock_path))
                events.append("release_lock")

        res, code = await triggered.run_triggered(
            self.province,
            **self._base_kwargs(dataset="load", period=TODAY),
            browser_fn=lambda _p: asyncio.sleep(0, result=(FakePlaywright(), CancellingTransport(Clock()), None, None)),
            engine_cls=BrokenSettleEngine,
            collect_fn=triggered.collect_triggered_item,
        )
        self.assertEqual(events, ["settle_boom", "browser_detach", "release_lock"])
        parsed = parse_contract_stdout(triggered.format_result_line(res), VALID_HANDOFF_ID, code)
        self.assertEqual((parsed["outcome"], parsed["reason"], parsed["requests_used"], parsed["items_collected"]),
                         ("failed", "settle_failed", 1, 0))

    async def test_browser_stop_timeout_still_releases_lock(self):
        lock_path = self.province.instance() / "state" / ".worker.lock"
        events: list[str] = []

        class HangingPlaywright:
            async def stop(self_pw):
                self.assertTrue(is_lock_held(lock_path))
                events.append("browser_stop_start")
                await asyncio.sleep(60)

        class TrackedEngine(Engine):
            def release(self_eng) -> None:
                super().release()
                self.assertFalse(is_lock_held(lock_path))
                events.append("release_lock")

        with patch.object(triggered, "BROWSER_STOP_TIMEOUT_SECONDS", 0.05):
            res, code = await triggered.run_triggered(
                self.province,
                **self._base_kwargs(dataset="load", period=TODAY),
                browser_fn=lambda _p: asyncio.sleep(0, result=(HangingPlaywright(), FakeTransport(Clock(), default=excel()), None, None)),
                engine_cls=TrackedEngine,
                collect_fn=triggered.collect_triggered_item,
            )
        self.assertEqual(events, ["browser_stop_start", "release_lock"])
        self.assertFalse(is_lock_held(lock_path))
        parsed = parse_contract_stdout(triggered.format_result_line(res), VALID_HANDOFF_ID, code)
        self.assertEqual(parsed["outcome"], "collected")

    async def test_cancel_during_attach_stops_playwright_before_unlock(self):
        lock_path = self.province.instance() / "state" / ".worker.lock"
        events: list[str] = []
        tab_ops: list[str] = []
        harness = FakePlaywrightHarness(
            page_urls=["https://pmos.test.sgcc.com.cn/app/#/home"],
            lock_path=lock_path,
            events=events,
            tab_ops=tab_ops,
            connect_error=asyncio.CancelledError(),
        )
        orig_close = os.close
        held_fd: list[int] = []

        def tracked_lock(instance: Path) -> int:
            fd = acquire_worker_lock(instance)
            held_fd.append(fd)
            events.append("acquire_lock")
            return fd

        def tracked_close(fd: int):
            if held_fd and fd == held_fd[-1]:
                events.append("release_lock")
            return orig_close(fd)

        with patch.dict(sys.modules, harness.make_modules()), \
                patch.dict(os.environ, {"NODE_OPTIONS": "", "PMOS_DRIVER_STATE": ""}), \
                patch("pmos.triggered.os.close", side_effect=tracked_close):
            res, code = await triggered.run_triggered(
                self.province,
                **self._base_kwargs(dataset="load", period=TODAY),
                lock_fn=tracked_lock,
                browser_fn=cli._browser,
                collect_fn=lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("must not collect")),
            )

        self.assertTrue(harness.stopped)
        self.assertTrue(harness.lock_held_at_stop)
        self.assertFalse(is_lock_held(lock_path))
        self.assertLess(events.index("playwright.stop"), events.index("release_lock"))
        parsed = parse_contract_stdout(triggered.format_result_line(res), VALID_HANDOFF_ID, code)
        self.assertEqual((parsed["outcome"], parsed["reason"], parsed["requests_used"], parsed["items_collected"]),
                         ("failed", "interrupted", 0, 0))


if __name__ == "__main__":
    unittest.main()
