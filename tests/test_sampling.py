"""The sampling gate, real Engine ledger and CLI, using synthetic site traffic."""
import asyncio
from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from pmos import cli, sampling, sampling_decoders
from pmos.browser.jilin_licence_sampling import COMPREHENSIVE, PREPARATION_LIMIT, TARGET, LicenceSampleGate
from pmos.browser.observation import observation_owner
from pmos.browser.sampling import SampleGate
from pmos.browser.transport import ObserveGate
from pmos.province import Province, province_ids
from observation_helpers import Clock, Request, Route
from sampling_helpers import DECODER, browser, fake_guard, plan, profile


ACCOUNT = "fixture-account"
APPROVAL = "  合成用户批准原话  "


class LicenceGateTests(unittest.IsolatedAsyncioTestCase):
    async def test_preparation_cannot_send_the_licence_or_unreviewed_companions(self):
        origin = "https://example.invalid"
        page = SimpleNamespace()
        frame = SimpleNamespace(url=origin + COMPREHENSIVE, page=page, is_detached=lambda: False)
        page.main_frame = frame
        gate = LicenceSampleGate(page, origin, Path("fixture"), max_business_requests=PREPARATION_LIMIT + 1,
                                 interval=1, request_timeout=5, log=Mock(), dataset_paths={TARGET})
        gate.begin_operation()
        gate.select_menu({"id": "jl593"})
        gate.stage = "leaf"

        async def route(path):
            wire = Request(url=origin + path)
            wire.frame = frame
            pending = Route(wire)
            await gate._business(pending, gate.menu, 1)
            return pending

        with patch.object(ObserveGate, "_business", new_callable=AsyncMock) as send:
            self.assertEqual((await route(TARGET)).abort_calls, 1)
            self.assertEqual((await route("/px-settlement-infpubmeex/ipDisclosureApply/readingUpdate")).abort_calls, 1)
            send.assert_not_awaited()
            await route("/px-settlement-infpubquery/ipParameterConfiguration/getByCondition")
            self.assertEqual(gate.preparation_admitted, 1)
            send.assert_awaited_once()
            gate.stage = None
            gate.expect(frame, {"method": "POST", "path": TARGET})
            bound = await route(TARGET)
            self.assertIs(gate.target, bound.request)
            self.assertEqual(send.await_count, 2)
            self.assertEqual((await route(TARGET + "?unexpected=1")).abort_calls, 1)
            self.assertEqual(send.await_count, 2)


class SamplingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.data = self.root / "var"
        env = patch.dict(os.environ, PMOS_DATA=str(self.data))
        env.start()
        self.addCleanup(env.stop)
        self.province, self.plan_path = profile(self.root)
        self.selected = plan(self.province, self.plan_path)
        self.instance = self.province.instance()

    def rows(self, sql):
        with sqlite3.connect(self.instance / "ledger.sqlite3") as db:
            return db.execute(sql).fetchall()

    async def run_sample(self, *, budget=9, options=None, **kwargs):
        attach, native, driver, page = browser(self.province, **(options or {}))
        result = await sampling.run_session(
            self.province, self.selected, budget, APPROVAL, ACCOUNT, attach=attach, record_intent=Mock(),
            transport_factory=native.factory, browser_guard=fake_guard, decoder_module=DECODER,
            install_signals=False, **kwargs,
        )
        driver.stop.assert_awaited_once()
        return result, native

    async def test_selected_pages_and_companions_share_the_durable_budget_and_response_spacing(self):
        clock = Clock()
        committed = []

        def before():
            pending = self.rows("SELECT sequence,official_attempt_id FROM sampling_requests WHERE outcome='pending'")
            self.assertEqual(len(pending), 1)
            self.assertEqual(self.rows("PRAGMA synchronous"), [(2,)])
            charged, = self.rows("SELECT charged FROM sampling_sessions")[0]
            self.assertEqual(charged, len(committed) + 1)
            self.assertEqual(self.rows("SELECT outcome FROM attempts WHERE id=" + str(pending[0][1])), [("pending",)])
            committed.append((clock.now, *pending[0]))
            clock.now += 1  # synthetic time spent by the network after admission

        def make_gate(*args, **kwargs):
            return SampleGate(*args, **kwargs, clock=clock, sleep=clock.sleep)

        result, native = await self.run_sample(budget=4, options={"companion": True, "before_send": before},
                                               gate_factory=make_gate)
        self.assertTrue(result["ok"])
        self.assertTrue(result["completed_all"])
        self.assertEqual(result["reason"], "observation_budget_exhausted")
        self.assertEqual([r["page"] for r in result["completed"]], [1, 2])
        self.assertEqual(result["completed"][-1]["page_set"]["pagination"]["received_pages"], 2)
        self.assertEqual([r["args"][1] for r in native.calls], [1, 2])
        self.assertEqual([r.continue_calls for r in native.routes], [1, 1, 1, 1])
        self.assertEqual(result["requests"]["max_inflight"], 1)
        for first, second in zip(committed, committed[1:]):
            self.assertAlmostEqual(second[0] - first[0], 1.2)
        self.assertEqual(self.rows("SELECT kind,outcome FROM attempts ORDER BY id"), [("sample", "success")] * 2)
        self.assertEqual(self.rows("SELECT count(*) FROM tasks"), [(0,)])
        self.assertFalse((self.instance / "state/commands.json").exists())
        specs = self.province.datasets()
        self.assertEqual((specs["fixture"].status, specs["outside"].status), ("candidate", "candidate"))
        self.assertEqual([row["status"] for row in result["completed"]], ["sampled", "sampled"])
        manifest = [json.loads(line) for line in (self.instance / "samples/manifest.jsonl").read_text().splitlines()]
        self.assertEqual([r["official_attempt_id"] for r in manifest], [r["official_attempt_id"] for r in result["completed"]])
        self.assertEqual(self.rows("SELECT budget,charged,outcome FROM sampling_sessions"),
                         [(4, 4, "observation_budget_exhausted")])

    async def test_companion_at_budget_limit_prevents_the_target_and_the_next_page(self):
        result, native = await self.run_sample(budget=1, options={"companion": True})
        self.assertFalse(result["ok"])
        self.assertFalse(result["completed_all"])
        self.assertEqual(result["reason"], "observation_budget_exhausted")
        self.assertEqual(result["completed"], [])
        self.assertEqual([r.continue_calls for r in native.routes], [1, 0])
        self.assertEqual([r["args"][1] for r in native.calls], [1])
        self.assertEqual(self.rows("SELECT outcome FROM attempts"), [("not_sent",)])
        self.assertEqual(self.rows("SELECT charged,outcome FROM sampling_requests ORDER BY sequence"),
                         [(1, "finished"), (0, "not_sent")])
        self.assertEqual(self.province.datasets()["fixture"].status, "candidate")
        self.assertFalse((self.instance / "state/block.json").exists())

    async def test_read_only_release_preserves_sha_and_saves_lifecycle_in_instance(self):
        release = self.root / "release"
        self.province, tasks = profile(release)
        release_files = [path for path in release.rglob("*") if path.is_file()]
        checksums = release / "SHA256SUMS"
        checksums.write_text("".join(
            f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.relative_to(release)}\n"
            for path in sorted(release_files)
        ))

        def snapshot():
            return {path.relative_to(release): hashlib.sha256(path.read_bytes()).hexdigest()
                    for path in release.rglob("*") if path.is_file()}

        entries = sorted(release.rglob("*"), key=lambda path: len(path.parts), reverse=True)
        for path in [*entries, release]:
            mode = 0o500 if path.is_dir() else 0o400
            self.addCleanup(path.chmod, stat.S_IMODE(path.stat().st_mode))
            path.chmod(mode)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), mode)
        before = snapshot()
        self.selected = plan(self.province, tasks)
        result, _ = await self.run_sample(budget=2)

        self.assertTrue(result["ok"])
        self.assertTrue(result["completed_all"])
        self.assertEqual(snapshot(), before)
        self.assertFalse((self.instance / "state/block.json").exists())
        self.assertEqual(self.province.datasets()["fixture"].status, "candidate")
        self.assertEqual(self.selected.selections[0].spec.history, [])
        self.assertEqual(self.selected.selections[0].spec.status, "candidate")
        self.assertEqual(self.rows("SELECT id,outcome FROM attempts ORDER BY id"), [(1, "success"), (2, "success")])

        expected = []
        for item in result["completed"]:
            attempt = item["official_attempt_id"]
            record = json.loads((self.instance / f"samples/lifecycle/attempt_{attempt}.json").read_text())
            self.assertEqual(record["dataset"], "fixture")
            self.assertEqual(record["status"], "sampled")
            for key in ("official_attempt_id", "identity_key", "sha256"):
                self.assertEqual(record[key], item[key])
                self.assertEqual(record["note"][key], item[key])
            note = record["note"]
            self.assertTrue(note["at"])
            self.assertEqual((note["event"], note["period"], note["page"], note["result"], note["coverage"]),
                             ("sample_ok", item["period"], item["page"], "saved", "selected_page_only"))
            expected.append(record)
        script = Path(__file__).resolve().parents[1] / "tools/list_sample_lifecycle.py"
        listed = subprocess.check_output([sys.executable, "-B", str(script), str(self.instance)])
        self.assertEqual(json.loads(listed), expected)
        self.assertEqual(snapshot(), before)

    async def test_packaged_release_refuses_instance_inside_release_before_writing(self):
        release = self.root / "release"
        province, tasks = profile(release)
        (release / "RELEASE.json").write_text("{}")
        selected = plan(province, tasks)
        attach, intent = AsyncMock(), Mock()
        with patch.dict(os.environ, PMOS_DATA=str(release / "var")):
            with self.assertRaisesRegex(ValueError, "^sampling_instance_inside_release$"):
                await sampling.run_session(province, selected, 2, APPROVAL, ACCOUNT,
                                           attach=attach, record_intent=intent, decoder_module=DECODER)
        self.assertFalse((release / "var").exists())
        attach.assert_not_called()
        intent.assert_not_called()

    async def test_out_of_plan_dataset_route_is_aborted_before_dispatch(self):
        result, native = await self.run_sample(options={"outside": True})
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "sampling_request_outside_scope")
        self.assertEqual([r.continue_calls for r in native.routes], [0, 0])
        self.assertEqual(self.rows("SELECT charged FROM sampling_sessions"), [(0,)])
        self.assertFalse((self.instance / "state/block.json").exists())

    async def test_presend_companion_cancel_does_not_consume_a_budget_slot_or_stop_the_target(self):
        result, _ = await self.run_sample(options={"companion": True, "companion_cancel": True})
        self.assertTrue(result["ok"])
        self.assertEqual(result["requests"]["business"], 2)
        self.assertEqual(self.rows("SELECT charged,outcome FROM sampling_requests ORDER BY sequence"),
                         [(0, "not_sent"), (1, "finished")] * 2)
        self.assertFalse((self.instance / "state/block.json").exists())

    async def test_target_cancelled_before_send_leaves_no_charge_or_block(self):
        result, native = await self.run_sample(options={"pre_cancel": True})
        self.assertFalse(result["ok"])
        self.assertEqual(result["requests"]["business"], 0)
        self.assertEqual(self.rows("SELECT outcome FROM attempts"), [("not_sent",)])
        self.assertEqual(self.rows("SELECT charged,outcome,reason FROM sampling_requests"),
                         [(0, "not_sent", "page_cancelled_before_send")])
        self.assertFalse((self.instance / "state/block.json").exists())
        self.assertEqual(len(native.calls), 1)

    async def test_security_response_stops_all_selected_items(self):
        for status, code, reason in ((401, 0, "observation_http_401"), (403, 0, "observation_http_403"),
                                     (412, 0, "observation_http_412"), (429, 0, "observation_http_429"),
                                     (200, 40302, "observation_business_denied"),
                                     (200, 10003, "observation_business_unauthenticated")):
            with self.subTest(status=status, code=code), patch.dict(os.environ, PMOS_DATA=str(self.root / f"{status}-{code}")):
                result, native = await self.run_sample(options={"status": status, "payload_status": code})
                self.assertFalse(result["ok"])
                self.assertEqual(result["reason"], reason)
                self.assertEqual([r.continue_calls for r in native.routes], [1])
                self.assertTrue((self.province.instance() / "state/block.json").exists())

    async def test_login_page_and_captcha_stop_before_the_first_page(self):
        for flag, value, reason in (("url", "https://example.invalid/#/login", "observation_login_route"),
                                    ("flags", {"captcha": True}, "observation_captcha")):
            with self.subTest(flag=flag), patch.dict(os.environ, PMOS_DATA=str(self.root / flag)):
                attach, native, _, page = browser(self.province)
                setattr(page, flag, value)
                result = await sampling.run_session(
                    self.province, self.selected, 2, APPROVAL, ACCOUNT, attach=attach, record_intent=Mock(),
                    transport_factory=native.factory, browser_guard=fake_guard, decoder_module=DECODER, install_signals=False)
                self.assertEqual(result["reason"], reason)
                self.assertEqual(native.calls, [])
                self.assertTrue((self.province.instance() / "state/block.json").exists())

    async def test_observation_lock_and_existing_block_both_refuse_before_attach(self):
        attach, intent = AsyncMock(), Mock()
        args = (self.province, self.selected, 2, APPROVAL, ACCOUNT)
        kwargs = dict(attach=attach, record_intent=intent, decoder_module=DECODER, install_signals=False)
        with observation_owner(self.instance), self.assertRaisesRegex(ValueError, "observation_page_already_owned"):
            await sampling.run_session(*args, **kwargs)
        marker = self.instance / "state/block.json"
        marker.parent.mkdir()
        marker.write_text('{"reason":"fixture"}')
        with self.assertRaisesRegex(ValueError, "observation_block_requires_human_review"):
            await sampling.run_session(*args, **kwargs)
        self.assertEqual(marker.read_text(), '{"reason":"fixture"}')
        attach.assert_not_called()
        intent.assert_not_called()

    async def test_finished_identity_never_replays_in_a_second_session(self):
        first, _ = await self.run_sample(budget=1)
        self.assertEqual(len(first["completed"]), 1)
        attempt = first["completed"][0]["official_attempt_id"]
        (self.instance / f"samples/lifecycle/attempt_{attempt}.json").unlink()
        attach = AsyncMock()
        with self.assertRaisesRegex(ValueError, "sampling_identity_already_consumed"):
            await sampling.run_session(self.province, self.selected, 2, APPROVAL, ACCOUNT, attach=attach,
                                       record_intent=Mock(), decoder_module=DECODER, install_signals=False)
        attach.assert_not_called()
        self.assertEqual(self.rows("SELECT count(*) FROM attempts"), [(1,)])

    async def test_missing_decoder_maps_to_fixed_error_before_attach(self):
        attach = AsyncMock()
        with patch.object(sampling_decoders, "import_module", side_effect=ModuleNotFoundError) as importer:
            with self.assertRaisesRegex(ValueError, "^sampling_decoder_unavailable:jilin$"):
                await sampling.run_session(self.province, self.selected, 2, APPROVAL, ACCOUNT,
                                           attach=attach, record_intent=Mock(), install_signals=False)
        importer.assert_called_once_with("pmos.adapters.jilin")
        attach.assert_not_called()

    async def test_empty_response_leaves_candidate_and_produces_a_linked_attempt(self):
        result, _ = await self.run_sample(budget=1, options={"empty": True})
        self.assertFalse(result["ok"])
        self.assertFalse(result["completed_all"])
        self.assertEqual(result["reason"], "observation_budget_exhausted")
        self.assertEqual(self.province.datasets()["fixture"].status, "candidate")
        self.assertEqual(self.rows("SELECT outcome FROM attempts"), [("empty",)])
        self.assertTrue(result["completed"][0]["empty"])
        record = json.loads((self.instance / "samples/lifecycle/attempt_1.json").read_text())
        self.assertEqual((record["status"], record["official_attempt_id"], record["note"]["result"]),
                         ("candidate", 1, "empty"))

    async def test_kill_preserves_pending_charge_and_prevents_restart(self):
        await self.child_process(signal.SIGKILL)
        self.assertEqual(self.rows("SELECT outcome FROM attempts"), [("pending",)])
        self.assertEqual(self.rows("SELECT charged,outcome FROM sampling_requests"), [(1, "pending")])
        attach = AsyncMock()
        with self.assertRaisesRegex(ValueError, "sampling_unsettled_requires_review"):
            await sampling.run_session(self.province, self.selected, 2, APPROVAL, ACCOUNT, attach=attach,
                                       record_intent=Mock(), decoder_module=DECODER, install_signals=False)
        attach.assert_not_called()
        self.assertTrue((self.instance / "state/block.json").exists())

    async def test_sigterm_exits_foreground_with_unknown_inflight_and_no_second_page(self):
        await self.child_process(signal.SIGTERM)
        self.assertEqual(self.rows("SELECT outcome FROM attempts"), [("unknown",)])
        self.assertEqual(self.rows("SELECT charged,outcome FROM sampling_requests"), [(1, "unknown")])
        self.assertEqual(self.rows("SELECT outcome FROM sampling_sessions"), [("observation_unknown_request",)])
        self.assertTrue((self.instance / "state/block.json").exists())

    async def child_process(self, signum):
        code = """
import asyncio, sys
from pathlib import Path
from pmos.province import Province
from pmos.sampling import run_session
from sampling_helpers import DECODER, browser, fake_guard, plan
root = Path(sys.argv[1])
province = Province.load("jilin", root / "provinces")
selection = plan(province, root / "tasks.json")
attach, native, _, _ = browser(province, hold=True, before_send=lambda: (root / "ready").touch())
asyncio.run(run_session(province, selection, 2, "合成", "fixture-account", attach=attach,
                        record_intent=lambda: None, transport_factory=native.factory,
                        browser_guard=fake_guard, decoder_module=DECODER))
"""
        source = Path(__file__).resolve().parents[1]
        proc = await asyncio.create_subprocess_exec(sys.executable, "-B", "-c", code, str(self.root),
                                                    cwd=source, env={**os.environ, "PYTHONPATH": ".:tests"},
                                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            async def ready():
                while not (self.root / "ready").exists() and proc.returncode is None:
                    await asyncio.sleep(0.02)
            await asyncio.wait_for(ready(), 10)
            self.assertIsNone(proc.returncode, (await proc.stderr.read()).decode() if proc.returncode is not None else "")
            proc.send_signal(signum)
            _, error = await asyncio.wait_for(proc.communicate(), 8)
            self.assertEqual(proc.returncode, -signal.SIGKILL if signum == signal.SIGKILL else 0, error.decode())
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.communicate()


class SamplingCliTests(unittest.TestCase):
    def test_real_cli_fsyncs_operation_log_before_attach_and_projects_only_safe_fields(self):
        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()) as output:
            root = Path(directory)
            province, path = profile(root, pages=(1,))
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            attach, native, driver, page = browser(province)
            actual_fsync = os.fsync
            log_synced = []
            def sync(fd):
                actual_fsync(fd)
                log = province.instance() / "operations.jsonl"
                if log.exists() and os.fstat(fd).st_ino == log.stat().st_ino:
                    log_synced.append(True)
            async def attach_after_log(_):
                self.assertTrue(log_synced)
                row = json.loads((province.instance() / "operations.jsonl").read_text())
                self.assertEqual(row["approval"], APPROVAL)
                self.assertEqual(row["arguments"], {"tasks_sha256": digest, "max_business_requests": 1,
                                                    "account_alias": ACCOUNT})
                return driver, page
            saved_run = sampling.run_session
            async def fake_run(*args, **kwargs):
                return await saved_run(*args, **kwargs, transport_factory=native.factory, browser_guard=fake_guard,
                                        install_signals=False)
            load = Province.load
            locations = root / "provinces"
            with patch.object(cli, "PROVINCES", locations), patch.object(cli, "province_ids", lambda: province_ids(locations)), \
                    patch.object(Province, "load", side_effect=lambda pid: load(pid, locations)), \
                    patch.dict(os.environ, PMOS_DATA=str(root / "var")), patch.object(cli, "_observation_page", attach_after_log), \
                    patch.object(cli, "_adapting_code_revision", return_value=("b" * 40, "git")), \
                    patch("pmos.browser.observation._province_lock_directory", return_value=root / "owners"), \
                    patch.object(sampling, "run_session", fake_run), patch.object(os, "fsync", side_effect=sync), \
                    patch.object(sampling_decoders, "import_module", return_value=DECODER) as importer:
                code = cli.main(["jilin", "sample-session", "--tasks", str(path), "--tasks-sha256", digest,
                                 "--account-alias", ACCOUNT, "--max-business-requests", "1", "--approval", APPROVAL])
            self.assertEqual(code, 0)
            result = json.loads(output.getvalue())
            self.assertTrue(result["completed_all"])
            self.assertEqual(result["completed"][0]["status"], "sampled")
            importer.assert_called_once_with("pmos.adapters.jilin")

    def test_plan_rejects_wrong_digest_duplicate_missing_page_and_undeclared_scope(self):
        with tempfile.TemporaryDirectory() as directory:
            province, path = profile(directory, scoped=True)
            original = json.loads(path.read_text())
            with self.assertRaisesRegex(ValueError, "sampling_tasks_sha256_mismatch"):
                sampling.load_plan(province, path, "b" * 64, ACCOUNT)
            for replacement, reason in ((original["tasks"][0], "sampling_duplicate_identity"),
                                        ({**original["tasks"][1], "page": None}, "sampling_explicit_page_required"),
                                        ({**original["tasks"][1], "dimensions": {}}, "sampling_dimensions_not_declared")):
                path.write_text(json.dumps({"version": 1, "tasks": [original["tasks"][0], replacement]}))
                with self.assertRaisesRegex(ValueError, reason):
                    plan(province, path)


class OldEngineWiring(unittest.IsolatedAsyncioTestCase):
    async def test_five_old_provinces_keep_the_existing_engine_constructor(self):
        for name in ("anhui", "jibei", "liaoning", "shaanxi", "shanxi"):
            with self.subTest(province=name), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                province = SimpleNamespace(id=name, instance=lambda: Path("/unused-fixture"))
                driver = SimpleNamespace(stop=AsyncMock())
                engine = Mock(run=AsyncMock())
                transport, check_session = object(), object()
                with patch.object(cli, "_browser", AsyncMock(return_value=(driver, transport, check_session, None))), \
                        patch.object(cli, "Engine", return_value=engine) as construct, \
                        patch.object(cli, "_maintenance", return_value=[]), patch.object(cli, "_stop_event"), \
                        patch.object(cli, "Ledger"):
                    await cli._run(province)
                    construct.assert_called_once_with(province, transport, check_session)
                    construct.reset_mock()
                    await cli._accept(province, {"scope": [], "request_budget": 2, "used": 0,
                                                 "receipt_sha256": "fixture", "account_alias": ACCOUNT})
                    construct.assert_called_once_with(province, transport, check_session, account_alias=ACCOUNT)
