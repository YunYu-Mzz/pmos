"""Tests for R33 Batch 4: ``collect-triggered --revision`` and ``--no-settle-empty``."""
from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from pmos import cli, triggered
from pmos.archive import Archive
from pmos.engine import Engine, task_identity
from pmos.faults import Fault
from pmos.ledger import Ledger
from pmos.periods import today
from pmos.queue_compat import QueueContext, import_shadow
from pmos.state import StateStore
from pmos.validate import Response

from helpers import Clock, FakeTransport, TempDir, dataset, make_province
from test_collect_triggered import valid_budget_payload, write_budget_file

TODAY = today().isoformat()
VALID_HANDOFF_ID = "ho-20261202T091500-1a2b3c4d"
VALID_HANDOFF_ID_2 = "ho-20261202T092000-2b3c4d5e"
VALID_HANDOFF_ID_3 = "ho-20261202T092500-3c4d5e6f"
VALID_APPROVAL = "用户授权R33改数重采与截止试采（测试策略v1）"

TESTS_DIR = Path(__file__).resolve().parent
PMOS_ROOT = TESTS_DIR.parent

CONTRACT_SCHEMA = "pmos-collect-triggered/1"
CONTRACT_REQUIRED = frozenset({"schema", "handoff_id", "outcome", "requests_used", "items_collected"})
CONTRACT_ALLOWED = CONTRACT_REQUIRED | frozenset({"block_category", "reason"})
CONTRACT_OUTCOMES = frozenset({
    "collected",
    "already_collected",
    "not_yet_published",
    "partial_budget_cap",
    "blocked",
    "failed",
    "refused",
})
CONTRACT_ZERO_EXIT = frozenset({"collected", "already_collected", "not_yet_published", "partial_budget_cap"})
CONTRACT_CODE_RE = re.compile(r"[a-z][a-z0-9_:.-]{0,79}")


def _reject_nan(token: str):
    raise ValueError(f"non-finite: {token}")


def parse_r33_stdout(stdout_text: str, expected_handoff_id: str, returncode: int) -> dict:
    """Validate stdout last non-empty line and exit code for R33 outcomes without extra keys."""
    lines = [ln.strip() for ln in stdout_text.encode("utf-8")[-65536:].splitlines() if ln.strip()]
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
    if parsed["outcome"] in CONTRACT_ZERO_EXIT:
        assert returncode == 0, f"expected exit 0 for {parsed['outcome']}, got {returncode}"
    else:
        assert returncode != 0, f"expected non-zero exit for {parsed['outcome']}, got 0"
    return parsed


def json_ok(rows: list[dict]) -> Response:
    payload = json.dumps({"status": 0, "data": rows}, ensure_ascii=False).encode("utf-8")
    return Response(200, "application/json", payload)


def json_empty() -> Response:
    return Response(200, "application/json", b'{"status":0,"data":[]}')


def _daily_json_dataset(ds_id: str = "daily_json", **overrides) -> dict:
    base = {
        **dataset(ds_id, status="enabled", start="2026-10-01"),
        "response": {"kind": "json"},
    }
    base.update(overrides)
    return base


class _R33BaseTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = TempDir()
        self.addCleanup(self.tmp.cleanup)
        self.data = self.tmp.path / "data"
        self.data.mkdir(parents=True)
        patcher = patch.dict(os.environ, {"PMOS_DATA": str(self.data)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.budget_path = write_budget_file(self.tmp.path / "shared_budget.json", valid_budget_payload())

        scoped_spec = {
            **_daily_json_dataset("scoped_ds"),
            "scopes": [{"unit": "U1"}, {"unit": "U2"}],
            "request": {
                "transport": "fetch",
                "method": "POST",
                "path": "/px-test/scoped_ds",
                "body": {"date": "{date}", "unit": "{scope[unit]}"},
            },
        }
        paginated_spec = {
            **_daily_json_dataset("paginated_ds"),
            "request": {
                "transport": "fetch",
                "method": "POST",
                "path": "/px-test/paginated_ds",
                "body": {"date": "{date}", "pageNum": 1, "pageSize": 50},
                "pagination": {
                    "page": "body.pageNum",
                    "size": "body.pageSize",
                    "records": "data.records",
                    "total": "data.total",
                    "page_size": 50,
                    "max_pages": 10,
                },
            },
        }
        documents_spec = {
            **_daily_json_dataset("documents_ds"),
            "period": {"kind": "snapshot"},
            "request": {
                "transport": "fetch",
                "method": "POST",
                "path": "/px-test/documents_ds",
                "body": {"pageNum": 1, "pageSize": 20},
                "pagination": {
                    "page": "body.pageNum",
                    "size": "body.pageSize",
                    "records": "data.records",
                    "total": "data.total",
                    "page_size": 20,
                    "max_pages": 10,
                },
            },
            "documents": {
                "fields": {"id": "guid", "title": "title", "published": "operateDate"},
                "attachments": {"path": "attachment", "id": "id", "name": "name"},
                "download": {
                    "transport": "fetch",
                    "method": "GET",
                    "path": "/px-test/download/{record_id}",
                },
                "download_response": {"kind": "document"},
            },
        }
        monthly_spec = {
            **_daily_json_dataset("monthly_ds"),
            "period": {"kind": "month", "start": "2026-01", "end": "today"},
            "request": {
                "transport": "fetch",
                "method": "POST",
                "path": "/px-test/monthly_ds",
                "body": {"month": "{month}"},
            },
        }
        self.province = make_province(
            self.tmp.path,
            [
                _daily_json_dataset("daily_json"),
                scoped_spec,
                paginated_spec,
                documents_spec,
                monthly_spec,
            ],
            policy={"response_interval_seconds": 1, "max_consecutive_empty": 2},
        )
        self.clock = Clock()
        self.mono_value = 1000.0

    def _monotonic(self) -> float:
        return self.mono_value

    def _base_kwargs(self, **overrides) -> dict:
        kwargs = {
            "dataset": "daily_json",
            "period": TODAY,
            "handoff_id": VALID_HANDOFF_ID,
            "max_requests": 5,
            "deadline_seconds": 60,
            "shared_budget_file": str(self.budget_path),
            "approval": VALID_APPROVAL,
            "monotonic": self._monotonic,
        }
        kwargs.update(overrides)
        return kwargs

    def _make_runtime(
        self,
        responses: list,
        *,
        check_session=None,
        events: list[str] | None = None,
    ):
        transport = FakeTransport(clock=self.clock)
        transport.queue = list(responses)
        log = events if events is not None else []

        class FakePlaywright:
            async def stop(self) -> None:
                log.append("playwright.stop")

        async def fake_browser(_province):
            log.append("browser.attach")
            return FakePlaywright(), transport, check_session, None

        clock = self.clock

        class ClockedEngine(Engine):
            def __init__(self, prov, tr, chk=None, **kw):
                super().__init__(prov, tr, chk, clock=clock, **kw)

            def release(self) -> None:
                super().release()
                log.append("release_lock")

        return transport, fake_browser, ClockedEngine, log

    def _open_ledger(self) -> Ledger:
        return Ledger(self.province.instance() / "ledger.sqlite3")

    def _dump_ledger_state(self) -> dict:
        ledger = self._open_ledger()
        try:
            return {
                "tasks": [dict(r) for r in ledger.db.execute("SELECT * FROM tasks ORDER BY dataset, period, scope")],
                "attempts": [dict(r) for r in ledger.db.execute("SELECT * FROM attempts ORDER BY id")],
                "released": [dict(r) for r in ledger.db.execute("SELECT * FROM released_attempts ORDER BY attempt_id")],
                "legacy": [dict(r) for r in ledger.db.execute("SELECT * FROM legacy_records ORDER BY legacy_key")],
            }
        finally:
            ledger.close()

    async def _seed_and_collect_initial(self, response: Response) -> dict:
        _, fake_browser, engine_cls, _ = self._make_runtime([response])
        result, code = await triggered.run_triggered(
            self.province,
            **self._base_kwargs(
                handoff_id="ho-20261202T080000-00000001",
                browser_fn=fake_browser,
                engine_cls=engine_cls,
            ),
        )
        self.assertEqual(code, 0)
        self.assertEqual(result["outcome"], "collected")
        self.clock.advance(5.0)
        return result


class R33ValidationTests(_R33BaseTest):
    async def test_both_flags_together_refused_before_lock(self):
        lock_called = False
        browser_called = False

        def fail_lock(_instance):
            nonlocal lock_called
            lock_called = True
            raise AssertionError("lock_fn must not be called")

        async def fail_browser(_prov):
            nonlocal browser_called
            browser_called = True
            raise AssertionError("browser_fn must not be called")

        result, code = await triggered.run_triggered(
            self.province,
            **self._base_kwargs(
                revision=True,
                no_settle_empty=True,
                lock_fn=fail_lock,
                browser_fn=fail_browser,
            ),
        )
        self.assertEqual(code, 1)
        self.assertEqual(result["outcome"], "refused")
        self.assertEqual(result["reason"], "revision_with_no_settle_empty")
        self.assertFalse(lock_called)
        self.assertFalse(browser_called)
        self.assertLessEqual(set(result.keys()), CONTRACT_ALLOWED)

    async def test_flag_unsupported_datasets_refused_before_lock(self):
        unsupported = [
            ("scoped_ds", TODAY),
            ("paginated_ds", TODAY),
            ("documents_ds", "snapshot"),
            ("monthly_ds", "2026-10"),
        ]
        for ds_id, period in unsupported:
            for flag_kwargs in ({"revision": True}, {"no_settle_empty": True}):
                with self.subTest(dataset=ds_id, flags=flag_kwargs):
                    lock_called = False
                    browser_called = False

                    def fail_lock(_instance):
                        nonlocal lock_called
                        lock_called = True
                        raise AssertionError("lock_fn must not be called")

                    async def fail_browser(_prov):
                        nonlocal browser_called
                        browser_called = True
                        raise AssertionError("browser_fn must not be called")

                    result, code = await triggered.run_triggered(
                        self.province,
                        **self._base_kwargs(
                            dataset=ds_id,
                            period=period,
                            lock_fn=fail_lock,
                            browser_fn=fail_browser,
                            **flag_kwargs,
                        ),
                    )
                    self.assertEqual(code, 1)
                    self.assertEqual(result["outcome"], "refused")
                    self.assertEqual(result["reason"], "flag_unsupported_dataset")
                    self.assertFalse(lock_called)
                    self.assertFalse(browser_called)

    def test_default_no_flags_validation_and_cli_argv_unchanged(self):
        for ds_id, period in (
            ("scoped_ds", TODAY),
            ("paginated_ds", TODAY),
            ("documents_ds", "snapshot"),
            ("monthly_ds", "2026-10"),
        ):
            spec, err = triggered.validate_triggered_args(
                self.province,
                dataset=ds_id,
                period=period,
                handoff_id=VALID_HANDOFF_ID,
                max_requests=5,
                deadline_seconds=60,
                shared_budget_file=str(self.budget_path),
                approval=VALID_APPROVAL,
            )
            self.assertIsNone(err)
            self.assertIsNotNone(spec)
            self.assertEqual(spec.id, ds_id)

        captured = {}

        def fake_cmd(prov, args):
            captured["province"] = prov.id
            captured["revision"] = args.revision
            captured["no_settle_empty"] = args.no_settle_empty
            return 0

        with patch.object(cli, "cmd_collect_triggered", side_effect=fake_cmd):
            rc = cli.main([
                "shanxi",
                "collect-triggered",
                "--dataset", "queryMarketClearingRT",
                "--period", TODAY,
                "--handoff-id", VALID_HANDOFF_ID,
                "--max-requests", "3",
                "--deadline-seconds", "60",
                "--shared-budget-file", str(self.budget_path),
                "--approval", VALID_APPROVAL,
            ])
        self.assertEqual(rc, 0)
        self.assertEqual(captured, {"province": "shanxi", "revision": False, "no_settle_empty": False})


class R33RevisionTests(_R33BaseTest):
    async def test_revision_saved_recollects_and_keeps_old_artifact_and_history(self):
        await self._seed_and_collect_initial(json_ok([{"v": 1}]))

        archive = Archive(self.province.instance() / "original", self.province.id)
        old_records = archive.records("daily_json")
        self.assertEqual(len(old_records), 1)
        old_sha = old_records[0]["sha256"]
        old_path = archive.root / old_records[0]["path"]
        self.assertTrue(old_path.is_file())

        ledger = self._open_ledger()
        try:
            old_attempts = [r["id"] for r in ledger.db.execute("SELECT id FROM attempts ORDER BY id")]
            self.assertEqual(len(old_attempts), 1)
            old_attempt_id = old_attempts[0]
        finally:
            ledger.close()

        transport, fake_browser, engine_cls, events = self._make_runtime([json_ok([{"v": 2}])])
        result, code = await triggered.run_triggered(
            self.province,
            **self._base_kwargs(
                revision=True,
                browser_fn=fake_browser,
                engine_cls=engine_cls,
            ),
        )
        self.assertEqual(code, 0)
        self.assertEqual(result, {
            "schema": CONTRACT_SCHEMA,
            "handoff_id": VALID_HANDOFF_ID,
            "outcome": "collected",
            "requests_used": 1,
            "items_collected": 1,
        })
        self.assertEqual(len(transport.sent), 1)
        self.assertEqual(events, ["browser.attach", "playwright.stop", "release_lock"])

        new_records = archive.records("daily_json")
        self.assertEqual(len(new_records), 2)
        new_sha = new_records[1]["sha256"]
        self.assertNotEqual(new_sha, old_sha)
        self.assertTrue(old_path.is_file(), "old original artifact must stay on disk")
        self.assertTrue(archive.verify(old_records[0]))
        self.assertTrue(archive.verify(new_records[1]))

        ledger = self._open_ledger()
        try:
            task = ledger.task("daily_json", TODAY, "")
            self.assertEqual(task["status"], "saved")
            self.assertEqual(task["artifact_sha256"], new_sha)

            released = list(ledger.db.execute("SELECT attempt_id, approval FROM released_attempts ORDER BY attempt_id"))
            self.assertEqual([(r["attempt_id"], r["approval"]) for r in released], [(old_attempt_id, VALID_APPROVAL)])

            attempts = list(ledger.db.execute("SELECT id, outcome FROM attempts ORDER BY id"))
            self.assertEqual([(r["id"], r["outcome"]) for r in attempts], [(old_attempt_id, "success"), (2, "success")])
        finally:
            ledger.close()

    async def test_revision_empty_to_nonempty_collects(self):
        await self._seed_and_collect_initial(json_empty())
        ledger = self._open_ledger()
        try:
            task = ledger.task("daily_json", TODAY, "")
            self.assertEqual(task["status"], "empty")
        finally:
            ledger.close()

        _, fake_browser, engine_cls, _ = self._make_runtime([json_ok([{"v": 99}])])
        result, code = await triggered.run_triggered(
            self.province,
            **self._base_kwargs(
                revision=True,
                browser_fn=fake_browser,
                engine_cls=engine_cls,
            ),
        )
        self.assertEqual(code, 0)
        self.assertEqual(result["outcome"], "collected")
        self.assertEqual(result["requests_used"], 1)
        self.assertEqual(result["items_collected"], 1)

        ledger = self._open_ledger()
        try:
            task = ledger.task("daily_json", TODAY, "")
            self.assertEqual(task["status"], "saved")
            self.assertIsNotNone(task["artifact_sha256"])
            released = [r["attempt_id"] for r in ledger.db.execute("SELECT attempt_id FROM released_attempts")]
            self.assertEqual(released, [1])
        finally:
            ledger.close()

    async def test_revision_empty_response_restores_previous_saved_task(self):
        await self._seed_and_collect_initial(json_ok([{"v": 1}]))

        ledger = self._open_ledger()
        try:
            ledger._write(
                "UPDATE tasks SET reason=? WHERE dataset=? AND period=? AND scope=''",
                ("original_reason_v1", "daily_json", TODAY),
            )
            orig_task = dict(ledger.task("daily_json", TODAY, ""))
        finally:
            ledger.close()

        _, fake_browser, engine_cls, _ = self._make_runtime([json_empty()])
        result, code = await triggered.run_triggered(
            self.province,
            **self._base_kwargs(
                revision=True,
                browser_fn=fake_browser,
                engine_cls=engine_cls,
            ),
        )
        self.assertEqual(code, 0)
        self.assertEqual(result, {
            "schema": CONTRACT_SCHEMA,
            "handoff_id": VALID_HANDOFF_ID,
            "outcome": "already_collected",
            "requests_used": 1,
            "items_collected": 0,
            "reason": "revision_empty_kept_previous",
        })

        ledger = self._open_ledger()
        try:
            task = ledger.task("daily_json", TODAY, "")
            self.assertEqual(task["status"], "saved")
            self.assertEqual(task["reason"], "original_reason_v1")
            self.assertEqual(task["artifact_sha256"], orig_task["artifact_sha256"])
            spec = self.province.datasets()["daily_json"]
            self.assertEqual(
                triggered.scope_collection_status(ledger, self.province.id, "offline-default", spec, TODAY, ""),
                "collected",
            )
            released = [r["attempt_id"] for r in ledger.db.execute("SELECT attempt_id FROM released_attempts")]
            self.assertEqual(released, [1])
            attempts = [(r["id"], r["outcome"]) for r in ledger.db.execute("SELECT id, outcome FROM attempts ORDER BY id")]
            self.assertEqual(attempts, [(1, "success"), (2, "empty")])
        finally:
            ledger.close()

    async def test_revision_network_fault_restores_previous_task(self):
        await self._seed_and_collect_initial(json_ok([{"v": 1}]))
        ledger = self._open_ledger()
        try:
            ledger._write(
                "UPDATE tasks SET reason=? WHERE dataset=? AND period=? AND scope=''",
                ("saved_before_net_err", "daily_json", TODAY),
            )
            orig_sha = ledger.task("daily_json", TODAY, "")["artifact_sha256"]
        finally:
            ledger.close()

        _, fake_browser, engine_cls, _ = self._make_runtime([Fault("timeout", "network")])
        result, code = await triggered.run_triggered(
            self.province,
            **self._base_kwargs(
                revision=True,
                browser_fn=fake_browser,
                engine_cls=engine_cls,
            ),
        )
        self.assertEqual(code, 1)
        self.assertEqual(result["outcome"], "blocked")
        self.assertEqual(result["block_category"], "network")
        self.assertEqual(result["reason"], "timeout")
        self.assertEqual(result["requests_used"], 1)
        self.assertEqual(result["items_collected"], 0)

        ledger = self._open_ledger()
        try:
            task = ledger.task("daily_json", TODAY, "")
            self.assertEqual(task["status"], "saved")
            self.assertEqual(task["reason"], "saved_before_net_err")
            self.assertEqual(task["artifact_sha256"], orig_sha)
            spec = self.province.datasets()["daily_json"]
            self.assertEqual(
                triggered.scope_collection_status(ledger, self.province.id, "offline-default", spec, TODAY, ""),
                "collected",
            )
        finally:
            ledger.close()

    async def test_revision_site_data_fault_returns_failed_and_restores_previous_task(self):
        await self._seed_and_collect_initial(json_ok([{"v": 1}]))
        ledger = self._open_ledger()
        try:
            ledger._write(
                "UPDATE tasks SET reason=? WHERE dataset=? AND period=? AND scope=''",
                ("saved_before_site_data_err", "daily_json", TODAY),
            )
            orig_sha = ledger.task("daily_json", TODAY, "")["artifact_sha256"]
        finally:
            ledger.close()

        _, fake_browser, engine_cls, _ = self._make_runtime([Fault("bad_payload", "site_data")])
        result, code = await triggered.run_triggered(
            self.province,
            **self._base_kwargs(
                revision=True,
                browser_fn=fake_browser,
                engine_cls=engine_cls,
            ),
        )
        self.assertEqual(code, 1)
        self.assertEqual(result["outcome"], "failed")
        self.assertEqual(result["reason"], "bad_payload")
        self.assertEqual(result["requests_used"], 1)
        self.assertEqual(result["items_collected"], 0)

        ledger = self._open_ledger()
        try:
            task = ledger.task("daily_json", TODAY, "")
            self.assertEqual(task["status"], "saved")
            self.assertEqual(task["reason"], "saved_before_site_data_err")
            self.assertEqual(task["artifact_sha256"], orig_sha)
            spec = self.province.datasets()["daily_json"]
            self.assertEqual(
                triggered.scope_collection_status(ledger, self.province.id, "offline-default", spec, TODAY, ""),
                "collected",
            )
        finally:
            ledger.close()

    async def test_revision_auth_loss_after_release_restores_previous_task(self):
        await self._seed_and_collect_initial(json_ok([{"v": 1}]))
        ledger = self._open_ledger()
        try:
            orig_sha = ledger.task("daily_json", TODAY, "")["artifact_sha256"]
        finally:
            ledger.close()

        # First check_session passes (release happens); 401 response during request triggers auth block.
        async def ok_session():
            return None

        _, fake_browser, engine_cls, _ = self._make_runtime(
            [Response(401, "application/json", b'{"status":401}')],
            check_session=ok_session,
        )
        result, code = await triggered.run_triggered(
            self.province,
            **self._base_kwargs(
                revision=True,
                browser_fn=fake_browser,
                engine_cls=engine_cls,
            ),
        )
        self.assertEqual(code, 1)
        self.assertEqual(result["outcome"], "blocked")
        self.assertEqual(result["block_category"], "auth")
        self.assertEqual(result["reason"], "auth_expired")

        ledger = self._open_ledger()
        try:
            task = ledger.task("daily_json", TODAY, "")
            self.assertEqual(task["status"], "saved")
            self.assertIsNone(task["reason"])
            self.assertEqual(task["artifact_sha256"], orig_sha)
            spec = self.province.datasets()["daily_json"]
            self.assertEqual(
                triggered.scope_collection_status(ledger, self.province.id, "offline-default", spec, TODAY, ""),
                "collected",
            )
        finally:
            ledger.close()

    async def test_revision_auth_loss_before_release_does_not_release(self):
        await self._seed_and_collect_initial(json_ok([{"v": 1}]))
        before = self._dump_ledger_state()

        async def broken_session():
            return Fault("session_expired", "auth")

        _, fake_browser, engine_cls, _ = self._make_runtime(
            [json_ok([{"v": 2}])],
            check_session=broken_session,
        )
        result, code = await triggered.run_triggered(
            self.province,
            **self._base_kwargs(
                revision=True,
                browser_fn=fake_browser,
                engine_cls=engine_cls,
            ),
        )
        self.assertEqual(code, 1)
        self.assertEqual(result["outcome"], "blocked")
        self.assertEqual(result["block_category"], "auth")
        self.assertEqual(self._dump_ledger_state(), before)

    async def test_revision_deadline_or_cap_zero_requests_restores_previous_task(self):
        await self._seed_and_collect_initial(json_ok([{"v": 1}]))
        ledger = self._open_ledger()
        try:
            orig_sha = ledger.task("daily_json", TODAY, "")["artifact_sha256"]
        finally:
            ledger.close()

        # Case 1: deadline reached before sending any request.
        ticks = iter([1000.0, 1050.0, 1050.0, 1050.0])
        transport, fake_browser, engine_cls, _ = self._make_runtime([json_ok([{"v": 2}])])
        result, code = await triggered.run_triggered(
            self.province,
            **self._base_kwargs(
                revision=True,
                deadline_seconds=60,
                monotonic=lambda: next(ticks, 1050.0),
                browser_fn=fake_browser,
                engine_cls=engine_cls,
            ),
        )
        self.assertEqual(code, 0)
        self.assertEqual(result["outcome"], "partial_budget_cap")
        self.assertEqual(result["reason"], "deadline_reached")
        self.assertEqual(result["requests_used"], 0)
        self.assertEqual(transport.sent, [])

        ledger = self._open_ledger()
        try:
            task = ledger.task("daily_json", TODAY, "")
            self.assertEqual(task["status"], "saved")
            self.assertEqual(task["artifact_sha256"], orig_sha)
        finally:
            ledger.close()

        # Case 2: request cap is 0 inside collector (0 requests sent).
        transport2, fake_browser2, engine_cls2, _ = self._make_runtime([json_ok([{"v": 3}])])

        def zero_room_gate(prov, spec, period, budget_file, *, revision=False):
            gate = triggered.check_triggered_gates(prov, spec, period, budget_file, revision=revision)
            self.assertTrue(gate["allowed"])
            gate["budget"] = {**gate["budget"], "pmos_requests_1h": 40, "hourly_total_cap": 60, "watch_reserve_per_hour": 20}
            return gate

        result2, code2 = await triggered.run_triggered(
            self.province,
            **self._base_kwargs(
                handoff_id=VALID_HANDOFF_ID_2,
                revision=True,
                gate_fn=zero_room_gate,
                browser_fn=fake_browser2,
                engine_cls=engine_cls2,
            ),
        )
        self.assertEqual(code2, 0)
        self.assertEqual(result2["outcome"], "partial_budget_cap")
        self.assertEqual(result2["reason"], "request_cap")
        self.assertEqual(result2["requests_used"], 0)
        self.assertEqual(transport2.sent, [])

        ledger = self._open_ledger()
        try:
            task = ledger.task("daily_json", TODAY, "")
            self.assertEqual(task["status"], "saved")
            self.assertEqual(task["artifact_sha256"], orig_sha)
        finally:
            ledger.close()

    async def test_revision_cancel_restores_previous_task_and_settles_inflight(self):
        await self._seed_and_collect_initial(json_ok([{"v": 1}]))
        ledger = self._open_ledger()
        try:
            orig_sha = ledger.task("daily_json", TODAY, "")["artifact_sha256"]
        finally:
            ledger.close()

        started = asyncio.Event()
        events: list[str] = []

        class BlockingTransport:
            def ready(self, _request):
                return True

            async def send(self, _request):
                started.set()
                await asyncio.sleep(60)

        class FakePlaywright:
            async def stop(self) -> None:
                events.append("playwright.stop")

        async def fake_browser(_prov):
            events.append("browser.attach")
            return FakePlaywright(), BlockingTransport(), None, None

        clock = self.clock

        class ClockedEngine(Engine):
            def __init__(self, prov, tr, chk=None, **kw):
                super().__init__(prov, tr, chk, clock=clock, **kw)

            def release(self) -> None:
                super().release()
                events.append("release_lock")

        task = asyncio.create_task(triggered.run_triggered(
            self.province,
            **self._base_kwargs(
                revision=True,
                browser_fn=fake_browser,
                engine_cls=ClockedEngine,
            ),
        ))
        await asyncio.wait_for(started.wait(), timeout=5.0)
        task.cancel()
        result, code = await task
        self.assertEqual(code, 1)
        self.assertEqual(result["outcome"], "failed")
        self.assertEqual(result["reason"], "interrupted")
        self.assertEqual(events, ["browser.attach", "playwright.stop", "release_lock"])

        ledger = self._open_ledger()
        try:
            self.assertEqual(ledger.unsettled(), [])
            row = ledger.task("daily_json", TODAY, "")
            self.assertEqual(row["status"], "saved")
            self.assertEqual(row["artifact_sha256"], orig_sha)
        finally:
            ledger.close()

    async def test_revision_legacy_only_and_skipped_refused_without_modifying_ledger(self):
        # Case 1: legacy_records only (no tasks row).
        spec = self.province.datasets()["daily_json"]
        ledger = self._open_ledger()
        try:
            identity = task_identity(self.province.id, "acct-r33", spec, TODAY, "")
            with patch("pmos.queue_compat.PROVINCES", {"liaoning", "anhui", "shanxi", self.province.id}):
                import_shadow(
                    ledger,
                    [],
                    QueueContext(self.province.id, "acct-r33"),
                    source_id="queue",
                    snapshot_sha256="a" * 64,
                )
            ledger.grant_handoff({
                "version": 1,
                "province": self.province.id,
                "account_alias": "acct-r33",
                "legacy_owner": {"stopped_evidence": "test"},
                "snapshots": [{"source_id": "queue", "snapshot_sha256": "a" * 64}],
                "scope": ["daily_json"],
                "request_budget": 100,
                "code_sha": "test",
                "approval": "test",
                "session": {},
                "seeding": "legacy_pending_only",
            })
            ledger.import_late_legacy("manifest:legacy", "b" * 64, [("legacy-daily-1", identity)], "fixture approval")
        finally:
            ledger.close()

        before_legacy = self._dump_ledger_state()
        browser_called = False

        async def fail_browser(_prov):
            nonlocal browser_called
            browser_called = True
            raise AssertionError("browser must not be called")

        result, code = await triggered.run_triggered(
            self.province,
            **self._base_kwargs(revision=True, browser_fn=fail_browser),
        )
        self.assertEqual(code, 1)
        self.assertEqual(result["outcome"], "refused")
        self.assertEqual(result["reason"], "revision_not_pmos_collected")
        self.assertFalse(browser_called)
        self.assertEqual(self._dump_ledger_state(), before_legacy)

        # Case 2: skipped task row.
        other_period = "2026-10-02"
        ledger = self._open_ledger()
        try:
            ledger.seed("daily_json", [other_period], "")
            ledger.settle_task("daily_json", other_period, "skipped", reason="superseded")
        finally:
            ledger.close()

        before_skipped = self._dump_ledger_state()
        result2, code2 = await triggered.run_triggered(
            self.province,
            **self._base_kwargs(period=other_period, revision=True, browser_fn=fail_browser),
        )
        self.assertEqual(code2, 1)
        self.assertEqual(result2["outcome"], "refused")
        self.assertEqual(result2["reason"], "revision_not_pmos_collected")
        self.assertFalse(browser_called)
        self.assertEqual(self._dump_ledger_state(), before_skipped)

    async def test_revision_pending_period_collects_without_releasing(self):
        ledger = self._open_ledger()
        try:
            ledger.seed("daily_json", [TODAY], "")
        finally:
            ledger.close()

        transport, fake_browser, engine_cls, _ = self._make_runtime([json_ok([{"v": 7}])])
        result, code = await triggered.run_triggered(
            self.province,
            **self._base_kwargs(
                revision=True,
                browser_fn=fake_browser,
                engine_cls=engine_cls,
            ),
        )
        self.assertEqual(code, 0)
        self.assertEqual(result["outcome"], "collected")
        self.assertEqual(result["requests_used"], 1)
        self.assertEqual(result["items_collected"], 1)
        self.assertEqual(len(transport.sent), 1)

        ledger = self._open_ledger()
        try:
            self.assertEqual(ledger.task("daily_json", TODAY, "")["status"], "saved")
            released = list(ledger.db.execute("SELECT * FROM released_attempts"))
            self.assertEqual(released, [])
        finally:
            ledger.close()

    async def test_revision_release_verify_failure_rolls_back_completely(self):
        await self._seed_and_collect_initial(json_ok([{"v": 1}]))

        # Inject a legacy_records consumed entry for the same identity so verify_pending sees 'collected' -> rollback.
        spec = self.province.datasets()["daily_json"]
        identity = task_identity(self.province.id, "offline-default", spec, TODAY, "")
        ledger = self._open_ledger()
        try:
            ledger.db.execute("BEGIN IMMEDIATE")
            ledger.db.execute(
                "INSERT INTO legacy_records VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    "queue",
                    "c" * 64,
                    "legacy-conflict-1",
                    identity.key,
                    json.dumps(identity.document(), ensure_ascii=False),
                    "saved",
                    1,
                    "[]",
                    "d" * 64,
                ),
            )
            ledger.db.execute("COMMIT")
        finally:
            ledger.close()

        before = self._dump_ledger_state()
        transport, fake_browser, engine_cls, events = self._make_runtime([json_ok([{"v": 2}])])
        result, code = await triggered.run_triggered(
            self.province,
            **self._base_kwargs(
                revision=True,
                browser_fn=fake_browser,
                engine_cls=engine_cls,
            ),
        )
        self.assertEqual(code, 1)
        self.assertEqual(result["outcome"], "refused")
        self.assertEqual(result["reason"], "revision_release_failed")
        self.assertEqual(result["requests_used"], 0)
        self.assertEqual(result["items_collected"], 0)
        self.assertEqual(transport.sent, [])
        self.assertEqual(events, ["browser.attach", "playwright.stop", "release_lock"])
        self.assertEqual(self._dump_ledger_state(), before)

    async def test_without_revision_already_collected_still_skips_browser(self):
        await self._seed_and_collect_initial(json_ok([{"v": 1}]))
        browser_called = False

        async def fail_browser(_prov):
            nonlocal browser_called
            browser_called = True
            raise AssertionError("browser must not be called")

        result, code = await triggered.run_triggered(
            self.province,
            **self._base_kwargs(browser_fn=fail_browser),
        )
        self.assertEqual(code, 0)
        self.assertEqual(result["outcome"], "already_collected")
        self.assertFalse(browser_called)


class R33RevisionReviewFixTests(_R33BaseTest):
    """Supervisor review of 779a0d97: revision empties never pause the dataset, failed revisions can be retried."""

    async def _revision(self, handoff_id: str, response) -> tuple[dict, int]:
        _, fake_browser, engine_cls, _ = self._make_runtime([response])
        result = await triggered.run_triggered(
            self.province,
            **self._base_kwargs(
                handoff_id=handoff_id,
                revision=True,
                browser_fn=fake_browser,
                engine_cls=engine_cls,
            ),
        )
        self.clock.advance(5.0)
        return result

    async def test_two_empty_revisions_do_not_count_empty_streak_or_hold_dataset(self):
        await self._seed_and_collect_initial(json_ok([{"v": 1}]))
        state = StateStore(self.province.instance() / "state")
        streak_before = state.read("empty_streaks", {}).get("daily_json", 0)

        for hid in (VALID_HANDOFF_ID, VALID_HANDOFF_ID_2):
            result, code = await self._revision(hid, json_empty())
            self.assertEqual(code, 0)
            self.assertEqual((result["outcome"], result.get("reason")),
                             ("already_collected", "revision_empty_kept_previous"))

        self.assertEqual(state.read("empty_streaks", {}).get("daily_json", 0), streak_before)
        self.assertEqual(state.read("dataset_holds", {}), {})
        ledger = self._open_ledger()
        try:
            self.assertEqual(ledger.task("daily_json", TODAY, "")["status"], "saved")
        finally:
            ledger.close()

        # A third revision still reaches the site and saves the new version.
        result, code = await self._revision(VALID_HANDOFF_ID_3, json_ok([{"v": 2}]))
        self.assertEqual((code, result["outcome"], result["items_collected"]), (0, "collected", 1))

    async def test_unanswered_revision_does_not_block_the_next_revision(self):
        await self._seed_and_collect_initial(json_ok([{"v": 1}]))

        # A network timeout leaves an unreleased ``unknown`` attempt and blocks the province.
        result, code = await self._revision(VALID_HANDOFF_ID, Fault("timeout", "network"))
        self.assertEqual((code, result["outcome"]), (1, "blocked"))
        ledger = self._open_ledger()
        try:
            self.assertEqual(ledger.task("daily_json", TODAY, "")["status"], "saved")
            unknown = [r["id"] for r in ledger.db.execute(
                "SELECT id FROM attempts WHERE outcome='unknown'"
                " AND id NOT IN (SELECT attempt_id FROM released_attempts)")]
            self.assertEqual(len(unknown), 1)
        finally:
            ledger.close()
        # The operator acknowledges the network block.
        state = StateStore(self.province.instance() / "state")
        state.clear_block(state.blocked()["reason"])

        result, code = await self._revision(VALID_HANDOFF_ID_2, json_ok([{"v": 2}]))
        self.assertEqual((code, result["outcome"], result["items_collected"]), (0, "collected", 1))
        ledger = self._open_ledger()
        try:
            self.assertEqual(ledger.task("daily_json", TODAY, "")["status"], "saved")
            unreleased = ledger.db.execute(
                "SELECT COUNT(*) FROM attempts WHERE outcome IN ('success','empty','failed','unknown')"
                " AND id NOT IN (SELECT attempt_id FROM released_attempts)").fetchone()[0]
            self.assertEqual(unreleased, 1)  # only the new success
        finally:
            ledger.close()


class R33NoSettleEmptyTests(_R33BaseTest):
    async def test_no_settle_empty_keeps_pending_releases_attempt_and_no_streak(self):
        _, fake_browser, engine_cls, _ = self._make_runtime([json_empty()])
        result, code = await triggered.run_triggered(
            self.province,
            **self._base_kwargs(
                no_settle_empty=True,
                browser_fn=fake_browser,
                engine_cls=engine_cls,
            ),
        )
        self.assertEqual(code, 0)
        self.assertEqual(result, {
            "schema": CONTRACT_SCHEMA,
            "handoff_id": VALID_HANDOFF_ID,
            "outcome": "not_yet_published",
            "requests_used": 1,
            "items_collected": 0,
        })

        state = StateStore(self.province.instance() / "state")
        self.assertEqual(state.read("empty_streaks", {}), {})
        self.assertEqual(state.read("dataset_holds", {}), {})

        ledger = self._open_ledger()
        try:
            task = ledger.task("daily_json", TODAY, "")
            self.assertIsNotNone(task)
            self.assertEqual(task["status"], "pending")
            self.assertEqual(task["reason"], "not_yet_published")

            attempts = list(ledger.db.execute("SELECT id, outcome FROM attempts ORDER BY id"))
            self.assertEqual([(r["id"], r["outcome"]) for r in attempts], [(1, "empty")])

            released = list(ledger.db.execute("SELECT attempt_id, approval FROM released_attempts ORDER BY attempt_id"))
            self.assertEqual(
                [(r["attempt_id"], r["approval"]) for r in released],
                [(1, f"not_yet_published:{VALID_HANDOFF_ID}")],
            )
            spec = self.province.datasets()["daily_json"]
            self.assertEqual(
                triggered.scope_collection_status(ledger, self.province.id, "offline-default", spec, TODAY, ""),
                "pending",
            )
        finally:
            ledger.close()

        # Raw empty response is still archived under responses/.
        resp_archive = Archive(self.province.instance() / "responses", self.province.id)
        self.assertEqual(len(resp_archive.records("daily_json")), 1)

    async def test_no_settle_empty_two_consecutive_empties_no_hold_and_third_sends(self):
        for idx, hid in enumerate((VALID_HANDOFF_ID, VALID_HANDOFF_ID_2), 1):
            _, fake_browser, engine_cls, _ = self._make_runtime([json_empty()])
            result, code = await triggered.run_triggered(
                self.province,
                **self._base_kwargs(
                    handoff_id=hid,
                    no_settle_empty=True,
                    browser_fn=fake_browser,
                    engine_cls=engine_cls,
                ),
            )
            self.assertEqual(code, 0, f"trial {idx} failed")
            self.assertEqual(result["outcome"], "not_yet_published")
            self.clock.advance(5.0)

        state = StateStore(self.province.instance() / "state")
        self.assertEqual(state.read("empty_streaks", {}), {})
        self.assertEqual(state.read("dataset_holds", {}), {})

        transport3, fake_browser3, engine_cls3, _ = self._make_runtime([json_empty()])
        result3, code3 = await triggered.run_triggered(
            self.province,
            **self._base_kwargs(
                handoff_id=VALID_HANDOFF_ID_3,
                no_settle_empty=True,
                browser_fn=fake_browser3,
                engine_cls=engine_cls3,
            ),
        )
        self.assertEqual(code3, 0)
        self.assertEqual(result3["outcome"], "not_yet_published")
        self.assertEqual(result3["requests_used"], 1)
        self.assertEqual(len(transport3.sent), 1)

    async def test_no_settle_empty_subsequent_nonempty_saves_normally(self):
        _, fake_browser1, engine_cls1, _ = self._make_runtime([json_empty()])
        r1, c1 = await triggered.run_triggered(
            self.province,
            **self._base_kwargs(
                handoff_id=VALID_HANDOFF_ID,
                no_settle_empty=True,
                browser_fn=fake_browser1,
                engine_cls=engine_cls1,
            ),
        )
        self.assertEqual((r1["outcome"], c1), ("not_yet_published", 0))
        self.clock.advance(5.0)

        _, fake_browser2, engine_cls2, _ = self._make_runtime([json_ok([{"published": True}])])
        r2, c2 = await triggered.run_triggered(
            self.province,
            **self._base_kwargs(
                handoff_id=VALID_HANDOFF_ID_2,
                no_settle_empty=True,
                browser_fn=fake_browser2,
                engine_cls=engine_cls2,
            ),
        )
        self.assertEqual(c2, 0)
        self.assertEqual(r2["outcome"], "collected")
        self.assertEqual(r2["requests_used"], 1)
        self.assertEqual(r2["items_collected"], 1)

        ledger = self._open_ledger()
        try:
            task = ledger.task("daily_json", TODAY, "")
            self.assertEqual(task["status"], "saved")
            self.assertIsNotNone(task["artifact_sha256"])
        finally:
            ledger.close()

    async def test_without_no_settle_empty_settles_empty_and_increments_streak(self):
        _, fake_browser, engine_cls, _ = self._make_runtime([json_empty()])
        result, code = await triggered.run_triggered(
            self.province,
            **self._base_kwargs(
                browser_fn=fake_browser,
                engine_cls=engine_cls,
            ),
        )
        self.assertEqual(code, 0)
        self.assertEqual(result["outcome"], "collected")
        self.assertEqual(result["requests_used"], 1)
        self.assertEqual(result["items_collected"], 0)

        state = StateStore(self.province.instance() / "state")
        self.assertEqual(state.read("empty_streaks", {}).get("daily_json"), 1)

        ledger = self._open_ledger()
        try:
            task = ledger.task("daily_json", TODAY, "")
            self.assertEqual(task["status"], "empty")
            self.assertEqual(task["reason"], "verified_empty_response")
            released = list(ledger.db.execute("SELECT * FROM released_attempts"))
            self.assertEqual(released, [])
        finally:
            ledger.close()

    async def test_no_settle_empty_sigterm_within_grace_still_releases(self):
        started = asyncio.Event()
        release_send = asyncio.Event()
        events: list[str] = []

        class ControlledTransport:
            def ready(self, _request):
                return True

            async def send(self, _request):
                started.set()
                await release_send.wait()
                return json_empty()

        class FakePlaywright:
            async def stop(self) -> None:
                events.append("playwright.stop")

        async def fake_browser(_prov):
            events.append("browser.attach")
            return FakePlaywright(), ControlledTransport(), None, None

        clock = self.clock

        class ClockedEngine(Engine):
            def __init__(self, prov, tr, chk=None, **kw):
                super().__init__(prov, tr, chk, clock=clock, **kw)

            def release(self) -> None:
                super().release()
                events.append("release_lock")

        # Install real SIGTERM signal onto our own loop task via _StopController.
        run_task = asyncio.create_task(triggered.run_triggered(
            self.province,
            **self._base_kwargs(
                no_settle_empty=True,
                browser_fn=fake_browser,
                engine_cls=ClockedEngine,
            ),
        ))
        await asyncio.wait_for(started.wait(), timeout=5.0)
        # Deliver first SIGTERM while request is in flight, then let request finish within grace.
        os.kill(os.getpid(), __import__("signal").SIGTERM)
        await asyncio.sleep(0.05)
        release_send.set()
        result, code = await asyncio.wait_for(run_task, timeout=5.0)

        self.assertEqual(code, 0)
        self.assertEqual(result["outcome"], "not_yet_published")
        self.assertEqual(result["requests_used"], 1)
        self.assertEqual(result["items_collected"], 0)
        self.assertEqual(events, ["browser.attach", "playwright.stop", "release_lock"])

        ledger = self._open_ledger()
        try:
            task = ledger.task("daily_json", TODAY, "")
            self.assertEqual(task["status"], "pending")
            self.assertEqual(task["reason"], "not_yet_published")
            released = list(ledger.db.execute("SELECT attempt_id, approval FROM released_attempts"))
            self.assertEqual(
                [(r["attempt_id"], r["approval"]) for r in released],
                [(1, f"not_yet_published:{VALID_HANDOFF_ID}")],
            )
            spec = self.province.datasets()["daily_json"]
            self.assertEqual(
                triggered.scope_collection_status(ledger, self.province.id, "offline-default", spec, TODAY, ""),
                "pending",
            )
        finally:
            ledger.close()


class R33SubprocessE2ETests(unittest.TestCase):
    def setUp(self):
        self.tmp = TempDir()
        self.addCleanup(self.tmp.cleanup)
        self.data = self.tmp.path / "pmos_data"
        self.data.mkdir(parents=True)
        self.budget_path = write_budget_file(self.tmp.path / "shared_budget.json", valid_budget_payload())
        self.shim_dir = self.tmp.path / "e2e_shim"
        self.shim_dir.mkdir(parents=True)
        self._grant_shanxi_handoff()

    def _grant_shanxi_handoff(self) -> None:
        instance = self.data / "shanxi"
        instance.mkdir(parents=True, exist_ok=True)
        ledger = Ledger(instance / "ledger.sqlite3")
        try:
            with patch("pmos.queue_compat.PROVINCES", {"liaoning", "anhui", "shanxi"}):
                import_shadow(
                    ledger,
                    [],
                    QueueContext("shanxi", "sx-acct"),
                    source_id="queue",
                    snapshot_sha256="a" * 64,
                )
            ledger.grant_handoff({
                "version": 1,
                "province": "shanxi",
                "account_alias": "sx-acct",
                "legacy_owner": {"stopped_evidence": "r33-e2e"},
                "snapshots": [{"source_id": "queue", "snapshot_sha256": "a" * 64}],
                "scope": ["disclosure_renewable_curve", "queryMarketClearingRT"],
                "request_budget": 100,
                "code_sha": "r33-e2e",
                "approval": "r33-e2e",
                "session": {},
                "seeding": "legacy_pending_only",
            })
        finally:
            ledger.close()

    def _write_browser_shim(self, response_payload: dict) -> None:
        shim = (
            "import json\n"
            "from pmos import cli\n"
            "from pmos.validate import Response\n"
            f"_BODY = {json.dumps(response_payload, ensure_ascii=False)!r}.encode('utf-8')\n"
            "class _FakeTransport:\n"
            "    def ready(self, _req): return True\n"
            "    async def send(self, _req):\n"
            "        return Response(200, 'application/json', _BODY)\n"
            "class _FakePlaywright:\n"
            "    async def stop(self): pass\n"
            "async def _fake_browser(_prov, *, record=False):\n"
            "    return _FakePlaywright(), _FakeTransport(), None, None\n"
            "cli._browser = _fake_browser\n"
        )
        (self.shim_dir / "sitecustomize.py").write_text(shim, encoding="utf-8")

    def _run_cli(
        self,
        *,
        dataset: str = "disclosure_renewable_curve",
        handoff_id: str = VALID_HANDOFF_ID,
        extra_flags: list[str] | None = None,
        use_shim: bool = True,
    ) -> tuple[dict, int, str]:
        py_path = f"{self.shim_dir}{os.pathsep}{PMOS_ROOT}" if use_shim else str(PMOS_ROOT)
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": os.environ.get("HOME", str(self.tmp.path)),
            "PMOS_DATA": str(self.data),
            "PYTHONPATH": py_path,
            "PYTHONDONTWRITEBYTECODE": "1",
            "LC_ALL": "C.UTF-8",
        }
        cmd = [
            sys.executable,
            "-B",
            "-m",
            "pmos",
            "shanxi",
            "collect-triggered",
            "--dataset", dataset,
            "--period", TODAY,
            "--handoff-id", handoff_id,
            "--max-requests", "3",
            "--deadline-seconds", "120",
            "--shared-budget-file", str(self.budget_path),
            "--approval", VALID_APPROVAL,
            *(extra_flags or []),
        ]
        completed = subprocess.run(
            cmd,
            cwd=str(PMOS_ROOT),
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=20,
        )
        parsed = parse_r33_stdout(completed.stdout, handoff_id, completed.returncode)
        return parsed, completed.returncode, completed.stderr

    def test_subprocess_e2e_no_settle_empty(self):
        self._write_browser_shim({"status": 0, "data": []})
        parsed, code, stderr = self._run_cli(
            handoff_id=VALID_HANDOFF_ID,
            extra_flags=["--no-settle-empty"],
        )
        self.assertEqual(code, 0, f"stderr={stderr!r}")
        self.assertEqual(parsed, {
            "schema": CONTRACT_SCHEMA,
            "handoff_id": VALID_HANDOFF_ID,
            "outcome": "not_yet_published",
            "requests_used": 1,
            "items_collected": 0,
        })
        ledger = Ledger(self.data / "shanxi" / "ledger.sqlite3")
        try:
            task = ledger.task("disclosure_renewable_curve", TODAY, "")
            self.assertEqual(task["status"], "pending")
            self.assertEqual(task["reason"], "not_yet_published")
            released = list(ledger.db.execute("SELECT attempt_id, approval FROM released_attempts"))
            self.assertEqual([(r["attempt_id"], r["approval"]) for r in released], [(1, f"not_yet_published:{VALID_HANDOFF_ID}")])
        finally:
            ledger.close()

    def test_subprocess_e2e_revision(self):
        # Initial collection (v1).
        self._write_browser_shim({"status": 0, "data": [{"mw": 100}]})
        p1, c1, err1 = self._run_cli(handoff_id=VALID_HANDOFF_ID)
        self.assertEqual((p1["outcome"], c1), ("collected", 0), f"stderr={err1!r}")

        ledger = Ledger(self.data / "shanxi" / "ledger.sqlite3")
        try:
            old_sha = ledger.task("disclosure_renewable_curve", TODAY, "")["artifact_sha256"]
            # Move finished_at back slightly so second subprocess does not sleep for lane spacing.
            ledger._write("UPDATE attempts SET started_at=started_at-60, finished_at=finished_at-60")
        finally:
            ledger.close()

        # Revision collection (v2).
        self._write_browser_shim({"status": 0, "data": [{"mw": 125}]})
        p2, c2, err2 = self._run_cli(
            handoff_id=VALID_HANDOFF_ID_2,
            extra_flags=["--revision"],
        )
        self.assertEqual(c2, 0, f"stderr={err2!r}")
        self.assertEqual(p2, {
            "schema": CONTRACT_SCHEMA,
            "handoff_id": VALID_HANDOFF_ID_2,
            "outcome": "collected",
            "requests_used": 1,
            "items_collected": 1,
        })

        ledger = Ledger(self.data / "shanxi" / "ledger.sqlite3")
        try:
            task = ledger.task("disclosure_renewable_curve", TODAY, "")
            self.assertEqual(task["status"], "saved")
            self.assertNotEqual(task["artifact_sha256"], old_sha)
            released = list(ledger.db.execute("SELECT attempt_id, approval FROM released_attempts"))
            self.assertEqual([(r["attempt_id"], r["approval"]) for r in released], [(1, VALID_APPROVAL)])
        finally:
            ledger.close()

        archive = Archive(self.data / "shanxi" / "original", "shanxi")
        records = archive.records("disclosure_renewable_curve")
        self.assertEqual(len(records), 2)
        self.assertTrue(all(archive.verify(r) for r in records))

    def test_subprocess_e2e_both_flags_refused_without_shim(self):
        parsed, code, _ = self._run_cli(
            handoff_id=VALID_HANDOFF_ID,
            extra_flags=["--revision", "--no-settle-empty"],
            use_shim=False,
        )
        self.assertEqual(code, 1)
        self.assertEqual(parsed, {
            "schema": CONTRACT_SCHEMA,
            "handoff_id": VALID_HANDOFF_ID,
            "outcome": "refused",
            "requests_used": 0,
            "items_collected": 0,
            "reason": "revision_with_no_settle_empty",
        })


if __name__ == "__main__":
    unittest.main()
