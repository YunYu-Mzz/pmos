"""CLI gates use temporary profiles and fake browser/worker boundaries only."""
import argparse
import asyncio
import hashlib
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from datetime import datetime
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from pmos import cli
from pmos.province import Province, province_ids


OLD_PROVINCES = ("anhui", "jibei", "liaoning", "shaanxi", "shanxi", "testland")
NEW_PROVINCES = ("heilongjiang", "tianjin")
APPROVAL = "同意本次测试采录"
CODE_SHA = "a" * 40
SOURCE_REPO = Path(cli.__file__).resolve().parents[1]
CANDIDATE_ARGS = ["1", "--id", "fixture", "--name", "Fixture", "--period", "day", "--start", "2026-11-19"]
COMMAND_ARGUMENTS = {
    "check": [], "datasets": [], "status": [], "health": [],
    "capture": ["--minutes", "0", "--approval", APPROVAL],
    "candidate": CANDIDATE_ARGS,
    "menu-tree": ["--approval", APPROVAL],
    "menu-observe": ["--menus", "m1,m2", "--max-business-requests", "2", "--approval", APPROVAL],
    "sample": ["fixture", "2026-11-19", "--wait", "0"],
    "enable": ["fixture"],
    "run": [], "start": [], "stop": [], "pause": [], "resume": [], "stop-all": [],
    "ack": ["fixture", "--approval", APPROVAL],
    "release-hold": ["fixture", "--reason", "fixture", "--approval", APPROVAL],
    "skip-lapse": ["--approval", APPROVAL],
    "settle-unknown": ["1"],
    "review-attempt": ["1", "--decision", "isolated", "--approval", APPROVAL],
    "accept": [],
    "extend-budget": ["--add", "1", "--approval", APPROVAL],
    "unlimit-budget": ["--phase", "fixture", "--approval", APPROVAL],
    "cutover-plan": ["--snapshot", "fixture.json"],
    "cutover-apply": ["--snapshot", "fixture.json", "--plan", "plan.json", "--budget", "1",
                      "--approval", APPROVAL, "--owner-evidence", "fixture", "--code-sha", CODE_SHA],
    "probe-blank": ["fixture", "--period", "2026-11-19", "--wait", "0"],
    "collect-one": ["fixture", "--wait", "0"],
    "probe-report": ["fixture", "--wait", "0"],
    "try-report": ["fixture", "2026-11-19", "--approval", APPROVAL, "--wait", "0"],
    "read-dictionary": ["fixture", "--wait", "0"],
    "probe-api-blank": ["fixture", "--period", "2026-11-19", "--wait", "0"],
    "probe-export-blank": ["fixture", "--period", "2026-11-19", "--export-path", "/fixture", "--wait", "0"],
    "release-denied": ["1", "--approval", APPROVAL],
    "release-auth-expired": ["1", "--approval", APPROVAL],
    "release-early": ["1", "--approval", APPROVAL],
    "prioritize": ["fixture"],
    "reopen-refused-bootstrap": ["fixture", "2026-11-19", "fixture", "--approval", APPROVAL],
    "review-unsent": ["1", "--approval", APPROVAL],
    "release-interrupted": ["1", "--approval", APPROVAL],
    "release-sample": ["1", "--approval", APPROVAL],
    "reopen-task": ["fixture", "2026-11-19", "--approval", APPROVAL],
    "release-stage-failure": ["1", "--approval", APPROVAL],
    "release-discovery": ["--all", "--approval", APPROVAL],
    "extend-scope": ["--plan", "plan.json", "--approval", APPROVAL],
    "backfill": ["--datasets", "fixture", "--approval", APPROVAL],
    "import-legacy-manifest": ["--manifest", "fixture.json", "--approval", APPROVAL],
}
ALLOWED_COMMANDS = {"check", "datasets", "status", "health", "capture", "candidate", "menu-tree", "menu-observe"}
SAMPLE_SESSION_ARGS = ["--tasks", "fixture.json", "--tasks-sha256", "b" * 64, "--account-alias", "fixture",
                      "--max-business-requests", "2", "--approval", APPROVAL]


class NewProvinceGate(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.profiles = self.root / "provinces"
        self.data = self.root / "instances"
        self.code = self.root / "release"
        self.code.mkdir()
        self.real_run = subprocess.run
        for pid in (*OLD_PROVINCES, *NEW_PROVINCES):
            self.profile(pid, "adapting" if pid in NEW_PROVINCES else "offline_only")
        self.profile("jilin", "sampling")
        stack = ExitStack()
        self.addCleanup(stack.close)
        original_load = Province.load
        stack.enter_context(patch.object(cli, "PROVINCES", self.profiles))
        stack.enter_context(patch.object(cli, "REPO", self.code))
        stack.enter_context(patch.object(cli, "province_ids", side_effect=lambda: province_ids(self.profiles)))
        stack.enter_context(patch.object(Province, "load", side_effect=lambda pid: original_load(pid, self.profiles)))
        stack.enter_context(patch.dict(os.environ, PMOS_DATA=str(self.data)))
        stack.enter_context(patch("pmos.browser.observation._province_lock_directory", return_value=self.root / "owners"))
        stack.enter_context(patch.object(Province, "browser_config", side_effect=AssertionError("private_config_read")))
        self.git = stack.enter_context(patch.object(cli.subprocess, "run", side_effect=lambda command, **kwargs:
                                                   SimpleNamespace(stdout="true\n" if command[-1] == "--is-inside-work-tree"
                                                                   else CODE_SHA + "\n")))
        self.capture = stack.enter_context(patch.object(cli, "_capture", new_callable=AsyncMock))
        safe_handlers = {"cmd_check", "cmd_datasets", "cmd_status", "cmd_health", "cmd_candidate"}
        self.forbidden = {}
        names = [name for name in vars(cli) if name.startswith("cmd_") and name not in safe_handlers]
        names.extend(("_browser", "_run", "_accept", "_sample_session", "acceptance_gate", "Engine", "Ledger", "StateStore"))
        for name in names:
            self.forbidden[name] = stack.enter_context(patch.object(cli, name, side_effect=AssertionError("unexpected_action:" + name)))
        stack.enter_context(patch.object(cli.adapt, "scaffold", side_effect=AssertionError("unexpected_scaffold")))

    def profile(self, pid, mode):
        directory = self.profiles / pid
        directory.mkdir(parents=True, exist_ok=True)
        value = {"id": pid, "name": "Fixture", "origin": "https://example.invalid",
                 "policy": {"response_interval_seconds": 5}}
        if mode is not None:
            value["release"] = {"mode": mode}
        (directory / "province.json").write_text(json.dumps(value), encoding="utf-8")

    def invoke(self, argv):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            try:
                code = cli.main(argv)
            except SystemExit as exc:
                code = exc.code
        return code, stdout.getvalue(), stderr.getvalue()

    def operation_path(self, pid):
        return self.data / pid / "operations.jsonl"

    def operations(self, pid):
        return [json.loads(line) for line in self.operation_path(pid).read_text(encoding="utf-8").splitlines()]

    def assert_no_actions(self):
        self.capture.assert_not_called()
        for handler in self.forbidden.values():
            handler.assert_not_called()

    def registered_commands(self, pid):
        parsers = []

        class ParserBuilt(Exception):
            pass

        def built(parser, *args, **kwargs):
            parsers.append(parser)
            raise ParserBuilt

        with patch.object(argparse.ArgumentParser, "parse_args", built), self.assertRaises(ParserBuilt):
            cli.main([])
        top = next(action for action in parsers[0]._actions if isinstance(action, argparse._SubParsersAction))
        commands = next(action for action in top.choices[pid]._actions if isinstance(action, argparse._SubParsersAction))
        return set(commands.choices)

    def test_five_provinces_and_testland_keep_the_measured_baseline_matrix(self):
        """The baseline whitelist ALREADY includes try-report/accept/backfill/ack."""
        old_commands = ("capture", "candidate", "sample", "enable", "run", "start",
                        "try-report", "accept", "backfill", "ack")
        routed = {"try-report": "cmd_try_report", "accept": "acceptance_gate",
                  "backfill": "cmd_backfill", "ack": "cmd_ack"}
        for pid in OLD_PROVINCES:
            for command in old_commands:
                with self.subTest(province=pid, command=command):
                    arguments = ["--minutes", "0"] if command == "capture" else COMMAND_ARGUMENTS[command]
                    with ExitStack() as stack:
                        stubs = {name: stack.enter_context(patch.object(cli, name, side_effect=ValueError("fixture_dispatch:" + name)))
                                 for name in routed.values()}
                        code, _, error = self.invoke([pid, command, *arguments])
                        self.assertEqual(code, 2)
                        if pid == "jibei":
                            self.assertIn("invalid choice", error)
                        elif command in routed:
                            self.assertEqual(error, "error: fixture_dispatch:" + routed[command] + "\n")
                            stubs[routed[command]].assert_called_once()
                        else:
                            self.assertEqual(error, "error: offline_release_live_actions_disabled; see docs/ACCEPTANCE.md\n")
                        for name, stub in stubs.items():
                            if pid == "jibei" or routed.get(command) != name:
                                stub.assert_not_called()
        self.assertFalse(self.data.exists())
        self.git.assert_not_called()
        self.assert_no_actions()

    def test_existing_parsers_do_not_gain_capture_approval(self):
        for pid in OLD_PROVINCES:
            with self.subTest(province=pid):
                code, _, error = self.invoke([pid, "capture", "--approval", APPROVAL])
                self.assertEqual(code, 2)
                self.assertIn("invalid choice" if pid == "jibei" else "unrecognized arguments", error)
        self.assertFalse(self.data.exists())
        self.assert_no_actions()

    def test_static_allowlist_is_exact(self):
        self.assertEqual(cli.ADAPTING_PROVINCES, frozenset(NEW_PROVINCES))
        self.assertIsInstance(cli.ADAPTING_PROVINCES, frozenset)
        self.assertEqual(cli.SAMPLING_PROVINCES, frozenset({"jilin", "heilongjiang"}))

    def test_sampling_requires_both_locks(self):
        for pid, error in (("jilin", "sampling_release_mode_required"), ("heilongjiang", "adapting_command_disabled:sample-session")):
            with self.subTest(province=pid):
                self.profile(pid, "adapting")
                code, _, stderr = self.invoke([pid, "sample-session", *SAMPLE_SESSION_ARGS])
                self.assertEqual((code, stderr), (2, f"error: {error}\n"))
                self.profile(pid, "sampling")
                self.assertIn("sample-session", self.registered_commands(pid))
                with patch.object(cli, "_sample_session", new_callable=AsyncMock) as dispatch:
                    self.assertEqual(self.invoke([pid, "sample-session", *SAMPLE_SESSION_ARGS])[0], 0)
                    self.assertEqual(dispatch.await_args.args[0].id, pid)
        self.profile("testland", "sampling")
        self.assertEqual(self.invoke(["testland", "check"])[2], "error: sampling_province_not_allowed\n")
        self.profile("tianjin", "sampling")
        self.assertEqual(self.invoke(["tianjin", "check"])[2], "error: adapting_release_mode_required\n")
        for pid in ("tianjin", *OLD_PROVINCES):
            self.assertNotIn("sample-session", self.registered_commands(pid))
        self.assertFalse(self.data.exists())

    def test_sampling_requires_explicit_positive_budget_and_nonblank_approval(self):
        for args in (SAMPLE_SESSION_ARGS[:-2], SAMPLE_SESSION_ARGS[:6] + SAMPLE_SESSION_ARGS[8:],
                     SAMPLE_SESSION_ARGS[:7] + ["0"] + SAMPLE_SESSION_ARGS[8:],
                     SAMPLE_SESSION_ARGS[:-1] + [" \t"]):
            with self.subTest(arguments=args):
                self.assertEqual(self.invoke(["jilin", "sample-session", *args])[0], 2)
        self.assertFalse(self.data.exists())
        self.assert_no_actions()

    def test_jilin_sampling_retains_only_the_read_only_and_reconnaissance_commands(self):
        read_only = {"check", "datasets", "status", "health"}
        recon = {"capture", "menu-tree", "menu-observe"}
        for command in read_only:
            self.assertEqual(self.invoke(["jilin", command, *COMMAND_ARGUMENTS[command]])[0], 0)
        self.assertFalse(self.data.exists())
        with patch.object(cli, "_menu_recon", new_callable=AsyncMock) as dispatch:
            for command in recon:
                self.assertEqual(self.invoke(["jilin", command, *COMMAND_ARGUMENTS[command]])[0], 0)
            self.assertEqual(dispatch.await_count, 2)
        self.capture.assert_awaited_once()
        for command in set(COMMAND_ARGUMENTS) - read_only - recon:
            with self.subTest(command=command):
                code, _, error = self.invoke(["jilin", command, *COMMAND_ARGUMENTS[command]])
                self.assertEqual((code, error), (2, f"error: sampling_command_disabled:{command}\n"))

    def test_original_cli_whitelist_bytes_and_sha_remain_unchanged(self):
        source = Path(cli.__file__).read_bytes()
        start = source.index(b'        elif args.target == "new-province" or getattr(args, "command", None) not in (')
        block = source[start:source.index(b'        elif args.target == "provinces":', start)]
        self.assertEqual(len(block), 1151)
        self.assertEqual(hashlib.sha256(block).hexdigest(), "5ef7e04527bfe53c3216cf9327c03433a5173188ad9ad2f3c0e4defacd023186")

    def test_original_request_gate_bytes_and_sha_remain_unchanged(self):
        from pmos.browser import transport

        source = Path(transport.__file__).read_bytes()
        start = source.index(b"class RequestGate:")
        block = source[start:source.index(b"class ObserveGate:", start)]
        self.assertEqual(len(block), 3863)
        self.assertEqual(hashlib.sha256(block).hexdigest(), "6c06e4fd09b81e96062c2b54da6ae20d532bbc2b250713349928126fbbd1ab85")

    def test_production_double_lock_allowlist_and_approval(self):
        allowed = {"first-handoff", "accept", "pause", "resume", "stop-all", "extend-budget",
                   "unlimit-budget", "backfill", "extend-scope", "ack", "release-hold", "settle-unknown", "accept-quarantined",
                   "review-attempt", "review-unsent-attempt", "reopen-settled", "candidate-run", "hold-dataset",
                   "review-directory-ownership", "recollect-directory-page", "recover-directory-snapshot"}
        self.assertEqual(cli.PRODUCTION_PROVINCES, frozenset({"jilin", "heilongjiang"}))
        self.assertEqual(cli._PRODUCTION_ARGUMENTS.keys(), allowed)
        for province, error in (("tianjin", "adapting"), ("testland", "production")):
            self.profile(province, "production")
            self.assertIn(f"{error}_", self.invoke([province, "check"])[2])
        self.assertEqual(self.invoke(["jilin", "accept", "--approval", APPROVAL])[2],
                         "error: sampling_command_disabled:accept\n")
        self.assertEqual(self.invoke(["jilin", "accept-quarantined", "1", "--approval", APPROVAL])[2],
                         "error: sampling_command_disabled:accept-quarantined\n")
        reopen = ["fixture", "2026-11-19", "--reason", "request_fixed"]
        self.assertEqual(self.invoke(["jilin", "reopen-settled", *reopen, "--approval", APPROVAL])[2],
                         "error: sampling_command_disabled:reopen-settled\n")
        for province in (*OLD_PROVINCES, "tianjin"):
            self.assertNotIn("accept-quarantined", self.registered_commands(province))
            self.assertNotIn("reopen-settled", self.registered_commands(province))
            self.assertNotIn("review-unsent-attempt", self.registered_commands(province))
            self.assertNotIn("hold-dataset", self.registered_commands(province))
            self.assertNotIn("review-directory-ownership", self.registered_commands(province))
            self.assertNotIn("recollect-directory-page", self.registered_commands(province))
            self.assertNotIn("recover-directory-snapshot", self.registered_commands(province))
        self.assertNotIn("review-directory-ownership", self.registered_commands("jilin"))
        self.assertNotIn("recollect-directory-page", self.registered_commands("jilin"))
        self.assertNotIn("recover-directory-snapshot", self.registered_commands("jilin"))
        for command, args in (("first-handoff", ["--sample-instance", "old", "--account-alias", "fixture",
                                                  "--datasets", "fixture", "--trial-date", "2026-11-19", "--budget", "2"]),
                              ("accept", []), ("retire-scope", ["--plan", "fixture.json"]),
                              ("reopen-settled", reopen), ("review-unsent-attempt", ["1"]),
                              ("hold-dataset", ["fixture", "--reason", "operator_review"]),
                              ("review-directory-ownership", ["1", "--decision", "reject", "--source-sha256", "a" * 64]),
                              ("recollect-directory-page", ["1", "--source-sha256", "a" * 64]),
                              ("recover-directory-snapshot", ["1", "--date", "2026-11-27", "--source-sha256", "a" * 64,
                                                              "--evidence-run", "b" * 32, "--result-sha256", "c" * 64]),
                              ("review-attempt", ["1", "--decision", "retry"]),
                              ("review-attempt", ["1", "--decision", "recollect-after-relogin"])):
            for mode, expected in (("adapting", "adapting_command_disabled:" + command),
                                   ("sampling", "sampling_command_disabled:" + command), ("production", "approval_required")):
                self.profile("heilongjiang", mode)
                self.assertEqual(self.invoke(["heilongjiang", command, *args, "--approval", " "])[2], f"error: {expected}\n")
            with patch.object(cli, "_production_command") as dispatch:
                code, _, stderr = self.invoke(["heilongjiang", command, *args, "--approval", APPROVAL])
                self.assertEqual((code, stderr), (0, ""))
                self.assertEqual(dispatch.call_args.args[0].id, "heilongjiang")
        self.assertEqual(self.invoke(["heilongjiang", "sample-session", *SAMPLE_SESSION_ARGS])[2],
                         "error: production_command_disabled:sample-session\n")
        self.profile("jilin", "production")
        with patch.object(cli, "_production_command") as dispatch:
            self.assertEqual(self.invoke(["jilin", "reopen-settled", *reopen, "--approval", APPROVAL])[0], 0)
            self.assertEqual(dispatch.call_args.args[0].id, "jilin")
        for command in ("check", "datasets", "status", "health"):
            self.assertEqual(self.invoke(["jilin", command])[0], 0)
        self.assertEqual(self.invoke(["jilin", "status", "--mail"])[0], 0)
        with patch.object(cli, "_production_command", side_effect=AssertionError("unexpected_action")):
            for command in set(COMMAND_ARGUMENTS) - allowed - {"check", "datasets", "status", "health"}:
                with self.subTest(command=command):
                    self.assertEqual(self.invoke(["jilin", command, *COMMAND_ARGUMENTS[command]])[2],
                                     f"error: production_command_disabled:{command}\n")
            self.assertEqual(self.invoke(["jilin", "sample-session", *SAMPLE_SESSION_ARGS])[2],
                             "error: production_command_disabled:sample-session\n")
            for command in ("accept", "pause", "resume", "stop-all"):
                self.assertEqual(self.invoke(["jilin", command, "--approval", " "])[2],
                                 "error: approval_required\n")
        self.assertFalse(self.data.exists())

    def test_candidate_run_parser_is_production_only_and_projects_approval(self):
        from pmos import production_candidates

        args = ["heilongjiang", "candidate-run", "--datasets", "fixtureW,secondW", "--max-requests", "30"]
        for pid in ("jilin", "tianjin", *OLD_PROVINCES):
            self.assertNotIn("candidate-run", self.registered_commands(pid))
        for mode in ("adapting", "sampling"):
            self.profile("heilongjiang", mode)
            self.assertEqual(self.invoke([*args, "--approval", APPROVAL])[2], f"error: {mode}_command_disabled:candidate-run\n")
        self.profile("heilongjiang", "production")
        self.assertEqual(self.invoke([*args, "--approval", " "])[2], "error: approval_required\n")
        self.assertEqual(self.invoke([*args, "--require-ready-portal", "--approval", APPROVAL])[2],
                         "error: candidate_ready_portal_requires_inspect_navigation\n")
        attachment_flags = ["--inspect-attachment-controls", "0", "2", "5"]
        click_flags = ["--inspect-attachment-click", "2"]
        self.assertEqual(self.invoke([*args, *attachment_flags, "--approval", APPROVAL])[2],
                         "error: candidate_attachment_controls_requires_inspect_navigation\n")
        self.assertEqual(self.invoke([*args, "--inspect-navigation", *click_flags, "--approval", APPROVAL])[2],
                         "error: candidate_attachment_click_requires_controls\n")
        single = [*args[:3], "HL236", *args[4:]]
        self.assertEqual(self.invoke([*single, "--inspect-navigation", "--inspect-attachment-controls", "0", *click_flags,
                                      "--approval", APPROVAL])[2], "error: candidate_attachment_click_row_not_inspected\n")
        self.assertFalse(self.data.exists())

        async def run(province, datasets, max_requests, approval, *, attach, stopped, record, inspect_navigation,
                      require_ready_portal, attachment_rows, attachment_click):
            self.assertEqual((province.id, datasets, max_requests, approval), ("heilongjiang", ["fixtureW", "secondW"], 30, APPROVAL))
            record()
            return {"requests_reserved": 0, "inspect_navigation": inspect_navigation, "require_ready_portal": require_ready_portal,
                    "attachment_rows": attachment_rows, "attachment_click": attachment_click}

        with patch.object(production_candidates, "run_candidates", side_effect=run):
            self.assertEqual(self.invoke([*args, "--approval", APPROVAL])[0], 0)
            code, output, _ = self.invoke([*args, "--inspect-navigation", "--approval", APPROVAL])
            self.assertEqual(code, 0)
            self.assertTrue(json.loads(output)["inspect_navigation"])
            self.assertFalse(json.loads(output)["require_ready_portal"])
            code, output, _ = self.invoke([*args, "--inspect-navigation", "--require-ready-portal", "--approval", APPROVAL])
            self.assertEqual(code, 0)
            self.assertTrue(json.loads(output)["require_ready_portal"])
            code, output, _ = self.invoke([*args, "--inspect-navigation", *attachment_flags, "--approval", APPROVAL])
            self.assertEqual((code, json.loads(output)["attachment_rows"]), (0, [0, 2, 5]))
            code, output, _ = self.invoke([*args, "--inspect-navigation", *attachment_flags, *click_flags, "--approval", APPROVAL])
            self.assertEqual((code, json.loads(output)["attachment_click"]), (0, 2))
        evidence, inspection, ready_portal, attachments, click = map(json.loads, self.operation_path("heilongjiang").read_text().splitlines())
        self.assertEqual(evidence["arguments"], {"datasets": "fixtureW,secondW", "max_requests": 30})
        self.assertEqual(inspection["arguments"], {**evidence["arguments"], "inspect_navigation": True})
        self.assertEqual(ready_portal["arguments"], {**inspection["arguments"], "require_ready_portal": True})
        self.assertEqual(attachments["arguments"], {**inspection["arguments"], "inspect_attachment_controls": [0, 2, 5]})
        self.assertEqual(click["arguments"], {**attachments["arguments"], "inspect_attachment_click": 2})
        self.assertEqual((evidence["approval"], evidence["code_sha"]), (APPROVAL, CODE_SHA))

    def test_native_menu_observation_requires_heilongjiang_production_and_approval(self):
        from pmos import production_menu_observation

        flags = ["observe-menus", "--menus", "HL123,HL138", "--date", "2026-11-20", "--sentinels", "2",
                 "--max-menu-business", "4", "--max-entry-business", "10", "--max-business-requests", "50",
                 "--max-requests", "120"]
        for pid in ("jilin", "tianjin", *OLD_PROVINCES):
            self.assertNotIn("observe-menus", self.registered_commands(pid))
        for mode in ("adapting", "sampling"):
            self.profile("heilongjiang", mode)
            self.assertEqual(self.invoke(["heilongjiang", *flags, "--approval", APPROVAL])[2],
                             f"error: {mode}_command_disabled:observe-menus\n")
        self.profile("heilongjiang", "production")
        self.assertEqual(self.invoke(["heilongjiang", *flags, "--approval", " "])[2], "error: approval_required\n")
        self.assertFalse(self.data.exists())

        async def run(province, menus, date, sentinels, limits, approval, *, menu_tree, attach, stopped, record):
            self.assertEqual((province.id, menus, date, sentinels, limits, approval, menu_tree),
                             ("heilongjiang", ["HL123", "HL138"], "2026-11-20", 2,
                              production_menu_observation.Limits(4, 10, 50, 120), APPROVAL, None))
            record()
            return {"ok": True}

        with patch.object(production_menu_observation, "run_menu_observation", side_effect=run) as native:
            self.assertEqual(self.invoke(["heilongjiang", *flags, "--approval", APPROVAL])[0], 0)
            native.assert_awaited_once()
        (intent,) = self.operations("heilongjiang")
        self.assertEqual(intent["approval"], APPROVAL)
        self.assertEqual(intent["arguments"], {"menus": ["HL123", "HL138"], "date": "2026-11-20", "sentinels": 2,
                                               "max_menu_business": 4, "max_entry_business": 10,
                                               "max_business_requests": 50, "max_requests": 120, "menu_tree": None})

    def test_default_menu_mode_is_mutually_exclusive_with_fixed_day(self):
        from pmos import production_menu_observation

        self.profile("heilongjiang", "production")
        flags = ["heilongjiang", "observe-menus", "--menus", "HL123,HL100,HL011", "--default-conditions",
                 "--max-menu-business", "12", "--max-entry-business", "64", "--max-business-requests", "240",
                 "--max-requests", "480", "--approval", APPROVAL]

        async def run(province, menus, date, sentinels, limits, approval, *, menu_tree, attach, stopped, record):
            self.assertEqual((menus, date, sentinels, limits.http_routes), (["HL123", "HL100", "HL011"], None, None, 480))
            record()
            return {"ok": True}

        with patch.object(production_menu_observation, "run_menu_observation", side_effect=run) as observe:
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as rejected:
                cli.main([*flags, "--date", "2026-11-20"])
            self.assertEqual(rejected.exception.code, 2)
            observe.assert_not_awaited()
            self.assertEqual(self.invoke(flags)[0], 0)
            observe.assert_awaited_once()
        (intent,) = self.operations("heilongjiang")
        self.assertTrue(intent["arguments"]["default_conditions"])

    def test_province_owner_is_shared_across_release_modes_and_instance_paths(self):
        from pmos.browser.observation import province_owner

        with province_owner("jilin"), province_owner("heilongjiang"):
            other_root = self.root / "second-instance"
            with patch.dict(os.environ, PMOS_DATA=str(other_root)):
                for pid in ("jilin", "heilongjiang"):
                    for command in ("capture", "menu-tree", "menu-observe"):
                        self.assertEqual(self.invoke([pid, command, *COMMAND_ARGUMENTS[command]])[2],
                                         "error: province_browser_already_owned\n")
                    self.profile(pid, "sampling")
                    self.assertEqual(self.invoke([pid, "sample-session", *SAMPLE_SESSION_ARGS])[2],
                                     "error: province_browser_already_owned\n")
                    self.profile(pid, "production")
                    self.assertEqual(self.invoke([pid, "accept", "--approval", APPROVAL])[2],
                                     "error: province_browser_already_owned\n")
        self.assert_no_actions()

    def test_listed_provinces_require_adapting_mode_for_every_command(self):
        for pid in NEW_PROVINCES:
            invalid = (None, "offline_only", "ADAPTING", "", {"bad": "mode"})
            for mode in (*invalid, "production") if pid == "tianjin" else invalid:
                self.profile(pid, mode)
                for command, arguments in COMMAND_ARGUMENTS.items():
                    with self.subTest(province=pid, mode=mode, command=command):
                        code, _, error = self.invoke([pid, command, *arguments])
                        self.assertEqual(code, 2)
                        self.assertIn("adapting_release_mode_required", error)
        self.assertFalse(self.data.exists())
        self.assert_no_actions()

    def test_unlisted_adapting_profiles_are_denied_for_every_command(self):
        self.profile("testland", "adapting")
        for command, arguments in COMMAND_ARGUMENTS.items():
            with self.subTest(command=command):
                if command == "capture":
                    arguments = ["--minutes", "0"]
                code, _, error = self.invoke(["testland", command, *arguments])
                self.assertEqual(code, 2)
                self.assertIn("invalid choice" if command in ("menu-tree", "menu-observe") else "adapting_province_not_allowed", error)
        self.assertFalse(self.data.exists())
        self.assert_no_actions()

    def test_malformed_or_missing_release_fails_closed_for_new_provinces(self):
        path = self.profiles / "heilongjiang/province.json"
        for value in ('{"release":', '[]', '{"release": "adapting"}', '{"release": null}'):
            with self.subTest(profile=value):
                path.write_text(value, encoding="utf-8")
                code, _, error = self.invoke(["heilongjiang", "check"])
                self.assertEqual(code, 2)
                self.assertIn("adapting_release_mode_required", error)
        path.unlink()
        with patch.object(cli, "province_ids", return_value=["heilongjiang"]):
            code, _, error = self.invoke(["heilongjiang", "check"])
        self.assertEqual(code, 2)
        self.assertIn("adapting_release_mode_required", error)
        self.assertFalse(self.data.exists())
        self.assert_no_actions()

    def test_environment_and_unknown_flags_cannot_bypass_either_lock(self):
        self.profile("heilongjiang", "offline_only")
        with patch.dict(os.environ, PMOS_ALLOW_LIVE="1", PMOS_RELEASE_MODE="adapting", ADAPTING_PROVINCES="testland"):
            code, _, error = self.invoke(["heilongjiang", "check"])
            self.assertEqual(code, 2)
            self.assertIn("adapting_release_mode_required", error)
            self.profile("testland", "adapting")
            code, _, error = self.invoke(["testland", "check"])
            self.assertEqual(code, 2)
            self.assertIn("adapting_province_not_allowed", error)
        code, _, error = self.invoke(["heilongjiang", "check", "--release-mode", "adapting"])
        self.assertEqual(code, 2)
        self.assertIn("unrecognized arguments", error)
        self.assertFalse(self.data.exists())
        self.assert_no_actions()

    def test_all_read_only_commands_work_without_approval_or_instance_writes(self):
        commands = (("check", []), ("datasets", ["--scopes"]), ("status", []),
                    ("status", ["--mail"]), ("health", ["--unit-state", "inactive"]))
        for pid in NEW_PROVINCES:
            for command, arguments in commands:
                with self.subTest(province=pid, command=command, arguments=arguments):
                    handler_name = "cmd_" + command
                    original = getattr(cli, handler_name)

                    with patch.object(cli, handler_name, wraps=original) as action, \
                            patch.object(cli, "_record_adapting_operation", side_effect=AssertionError("read_only_logging")):
                        code, stdout, error = self.invoke([pid, command, *arguments])
                    self.assertEqual((code, error), (0, ""))
                    action.assert_called_once()
                    result = json.loads(stdout)
                    if command == "health":
                        self.assertFalse(result["instance_exists"], "fleet must still observe a missing instance")
                    self.assertFalse(self.data.exists())
                    self.assertFalse(self.operation_path(pid).exists())
        self.git.assert_not_called()
        self.assert_no_actions()

    def test_read_only_commands_work_in_a_real_copy_without_git_or_release_metadata(self):
        copy = self.root / "without-git"
        shutil.copytree(SOURCE_REPO / "pmos", copy / "pmos",
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        for pid in NEW_PROVINCES:
            shutil.copytree(self.profiles / pid, copy / "provinces" / pid)
        self.assertTrue(all(not (path / ".git").exists() for path in (copy, *copy.parents)))
        self.assertFalse((copy / "RELEASE.json").exists())
        for pid in NEW_PROVINCES:
            for arguments in (["check"], ["datasets"], ["status"], ["status", "--mail"], ["health"]):
                with self.subTest(province=pid, arguments=arguments):
                    result = self.real_run([sys.executable, "-B", "-m", "pmos", pid, *arguments],
                                           cwd=copy, capture_output=True, text=True, timeout=15,
                                           env={**os.environ, "PMOS_DATA": str(self.data), "PYTHONDONTWRITEBYTECODE": "1",
                                                "PATH": str(copy / "no-programs")})
                    self.assertEqual((result.returncode, result.stderr), (0, ""))
                    output = json.loads(result.stdout)
                    if arguments == ["health"]:
                        self.assertFalse(output["instance_exists"])
                        self.assertEqual(output["code_root"], str(copy.resolve()))
                    self.assertFalse(self.data.exists())
                    self.assertFalse(self.operation_path(pid).exists())
        self.git.assert_not_called()
        self.assert_no_actions()

    def test_read_only_commands_leave_an_existing_operation_log_unchanged(self):
        path = self.operation_path("heilongjiang")
        path.parent.mkdir(parents=True)
        path.write_text('{"fixture": "previous-operation"}\n', encoding="utf-8")
        before = (path.read_bytes(), path.stat().st_mtime_ns)
        for arguments in (["check"], ["datasets"], ["status"], ["status", "--mail"], ["health"]):
            with self.subTest(arguments=arguments), patch.object(cli.os, "fsync", side_effect=AssertionError("read_only_fsync")):
                code, _, error = self.invoke(["heilongjiang", *arguments])
                self.assertEqual((code, error), (0, ""))
                self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
                self.assertEqual(set(path.parent.iterdir()), {path})
        self.git.assert_not_called()
        self.assert_no_actions()

    def test_capture_without_approval_is_denied_before_logging_or_dispatch(self):
        for pid in NEW_PROVINCES:
            with self.subTest(province=pid):
                code, _, error = self.invoke([pid, "capture", "--minutes", "0"])
                self.assertEqual(code, 2)
                self.assertIn("--approval", error)
        self.assertFalse(self.data.exists())
        self.assert_no_actions()

    def test_capture_empty_or_whitespace_approval_is_denied(self):
        for approval in ("", " ", "\t\n", "\u3000"):
            with self.subTest(approval=repr(approval)):
                code, _, error = self.invoke(["heilongjiang", "capture", "--approval", approval])
                self.assertEqual(code, 2)
                self.assertIn("approval_required", error)
        self.assertFalse(self.data.exists())
        self.assert_no_actions()

    def test_capture_is_dispatched_only_after_the_log_has_been_fsynced(self):
        approval = "  " + APPROVAL + "\n仅此一次  "
        real_fsync = os.fsync
        with patch.object(cli.os, "fsync", wraps=real_fsync) as fsync:
            async def captured(province, minutes):
                row = self.operations(province.id)[-1]
                self.assertEqual(row["command"], "capture")
                self.assertEqual(row["arguments"], {"minutes": 0.0})
                self.assertEqual(row["approval"], approval)
                self.assertEqual(row["code_sha"], CODE_SHA)
                self.assertEqual(row["code_sha_source"], "git")
                self.assertEqual(datetime.fromisoformat(row["at"]).utcoffset().total_seconds(), 0)
                fsync.assert_called_once()

            self.capture.side_effect = captured
            code, _, error = self.invoke(["heilongjiang", "capture", "--minutes", "0", "--approval", approval])
        self.assertEqual((code, error), (0, ""))
        self.capture.assert_awaited_once()
        for handler in self.forbidden.values():
            handler.assert_not_called()

    def test_operation_records_append_instead_of_replacing_history(self):
        for pid in NEW_PROVINCES:
            for _ in range(3):
                self.assertEqual(self.invoke([pid, "capture", "--minutes", "0", "--approval", APPROVAL])[0], 0)
            self.assertEqual([row["command"] for row in self.operations(pid)], ["capture"] * 3)

    def test_log_directory_failure_prevents_capture(self):
        self.data.mkdir()
        (self.data / "heilongjiang").write_text("not a directory", encoding="utf-8")
        code, _, error = self.invoke(["heilongjiang", "capture", "--approval", APPROVAL])
        self.assertEqual(code, 2)
        self.assertIn("adapting_operation_log_failed", error)
        self.assert_no_actions()

    def test_log_open_failure_prevents_capture(self):
        self.operation_path("heilongjiang").mkdir(parents=True)
        code, _, error = self.invoke(["heilongjiang", "capture", "--approval", APPROVAL])
        self.assertEqual(code, 2)
        self.assertIn("adapting_operation_log_failed", error)
        self.assert_no_actions()

    def test_log_fsync_failure_prevents_capture(self):
        with patch.object(cli.os, "fsync", side_effect=OSError("fixture disk error")):
            code, _, error = self.invoke(["heilongjiang", "capture", "--approval", APPROVAL])
        self.assertEqual(code, 2)
        self.assertIn("adapting_operation_log_failed", error)
        self.assert_no_actions()

    def test_unavailable_or_invalid_code_sha_prevents_capture(self):
        for failure in (FileNotFoundError("fixture"), subprocess.TimeoutExpired("git", 5),
                        subprocess.CalledProcessError(1, "git")):
            with self.subTest(error=type(failure).__name__):
                self.git.side_effect = failure
                code, _, error = self.invoke(["heilongjiang", "capture", "--approval", APPROVAL])
                self.assertEqual(code, 2)
                self.assertIn("adapting_operation_log_failed", error)
        self.git.side_effect = None
        self.git.return_value = SimpleNamespace(stdout="unknown\n")
        code, _, error = self.invoke(["heilongjiang", "capture", "--approval", APPROVAL])
        self.assertEqual(code, 2)
        self.assertIn("adapting_operation_log_failed", error)
        self.assertFalse(self.data.exists())
        self.assert_no_actions()

    def test_git_commit_has_priority_over_release_metadata(self):
        (self.code / "RELEASE.json").write_text(json.dumps({"commit": "b" * 64}), encoding="utf-8")
        code, _, error = self.invoke(["heilongjiang", "capture", "--approval", APPROVAL])
        self.assertEqual((code, error), (0, ""))
        row = self.operations("heilongjiang")[-1]
        self.assertEqual((row["code_sha"], row["code_sha_source"]), (CODE_SHA, "git"))
        self.assertEqual([call.args[0][-1] for call in self.git.call_args_list], ["--is-inside-work-tree", "HEAD"])
        self.capture.assert_awaited_once()

    def test_real_checkout_commit_is_recorded_from_git(self):
        try:
            probe = self.real_run(["git", "-C", str(SOURCE_REPO), "rev-parse", "--is-inside-work-tree"],
                                  capture_output=True, text=True)
        except FileNotFoundError:
            self.skipTest("Git executable is unavailable; real HEAD assertion requires Git and a checkout")
        if probe.returncode or probe.stdout.strip() != "true":
            self.skipTest("source is a git archive/release without a Git worktree; real HEAD assertion requires a checkout")
        expected = self.real_run(["git", "-C", str(SOURCE_REPO), "rev-parse", "HEAD"],
                                 check=True, capture_output=True, text=True).stdout.strip()
        self.git.side_effect = self.real_run
        with patch.object(cli, "REPO", SOURCE_REPO):
            code, _, error = self.invoke(["heilongjiang", "capture", "--approval", APPROVAL])
        self.assertEqual((code, error), (0, ""))
        row = self.operations("heilongjiang")[-1]
        self.assertEqual((row["code_sha"], row["code_sha_source"]), (expected, "git"))
        self.capture.assert_awaited_once()

    def test_release_commit_supports_40_and_64_hex_before_capture_and_candidate(self):
        self.git.side_effect = subprocess.CalledProcessError(128, "git")
        expected_sha = None

        def logged(province):
            row = self.operations(province.id)[-1]
            self.assertEqual((row["code_sha"], row["code_sha_source"]), (expected_sha, "release"))

        async def captured(province, minutes):
            logged(province)

        self.capture.side_effect = captured
        with patch.object(cli, "cmd_candidate", side_effect=lambda province, args: logged(province)) as candidate:
            for length in (40, 64):
                expected_sha = "b" * length
                (self.code / "RELEASE.json").write_text(json.dumps({"commit": expected_sha}), encoding="utf-8")
                for pid, command, arguments in (("heilongjiang", "capture", COMMAND_ARGUMENTS["capture"]),
                                                 ("tianjin", "candidate", CANDIDATE_ARGS)):
                    with self.subTest(length=length, command=command):
                        code, _, error = self.invoke([pid, command, *arguments])
                        self.assertEqual((code, error), (0, ""))
                        self.assertEqual(self.operations(pid)[-1]["approval"], APPROVAL if command == "capture" else None)
        self.assertEqual(candidate.call_count, 2)
        self.assertEqual(self.capture.await_count, 2)
        self.assertTrue(all(call.args[0][-1] == "--is-inside-work-tree" for call in self.git.call_args_list))
        for handler in self.forbidden.values():
            handler.assert_not_called()

    def test_release_metadata_works_when_git_executable_is_unavailable(self):
        self.git.side_effect = FileNotFoundError("synthetic missing git")
        (self.code / "RELEASE.json").write_text(json.dumps({"commit": CODE_SHA}), encoding="utf-8")
        code, _, error = self.invoke(["heilongjiang", "capture", "--approval", APPROVAL])
        self.assertEqual((code, error), (0, ""))
        row = self.operations("heilongjiang")[-1]
        self.assertEqual((row["code_sha"], row["code_sha_source"]), (CODE_SHA, "release"))
        self.capture.assert_awaited_once()

    def test_missing_git_and_release_metadata_refuse_both_audited_commands(self):
        self.git.side_effect = subprocess.CalledProcessError(128, "git")
        for command in ("capture", "candidate"):
            with self.subTest(command=command), patch.object(cli, "cmd_candidate") as candidate:
                code, _, error = self.invoke(["heilongjiang", command, *COMMAND_ARGUMENTS[command]])
                self.assertEqual(code, 2)
                self.assertIn("adapting_operation_log_failed", error)
                candidate.assert_not_called()
        self.assertFalse(self.data.exists())
        self.assert_no_actions()

    def test_malformed_release_metadata_refuses_both_audited_commands(self):
        self.git.side_effect = subprocess.CalledProcessError(128, "git")
        invalid = ['{"commit":', '[]', 'null', '"fixture"', '{}']
        invalid.extend(json.dumps({"commit": commit}) for commit in
                       (None, True, 123, [], {}, "", "a" * 39, "a" * 41, "a" * 63, "a" * 65,
                        "A" * 40, "a" * 39 + "g", " " + CODE_SHA, CODE_SHA + "\n"))
        for metadata in invalid:
            (self.code / "RELEASE.json").write_text(metadata, encoding="utf-8")
            for command in ("capture", "candidate"):
                with self.subTest(metadata=metadata, command=command), patch.object(cli, "cmd_candidate") as candidate:
                    code, _, error = self.invoke(["heilongjiang", command, *COMMAND_ARGUMENTS[command]])
                    self.assertEqual(code, 2)
                    self.assertIn("adapting_operation_log_failed", error)
                    candidate.assert_not_called()
        self.assertFalse(self.data.exists())
        self.assert_no_actions()

    def test_release_metadata_does_not_mask_a_failed_or_invalid_git_head(self):
        (self.code / "RELEASE.json").write_text(json.dumps({"commit": CODE_SHA}), encoding="utf-8")
        for head in ("unknown", "a" * 39, "A" * 40, subprocess.CalledProcessError(128, "git"),
                     subprocess.TimeoutExpired("git", 5)):
            def git(command, **kwargs):
                if command[-1] == "--is-inside-work-tree":
                    return SimpleNamespace(stdout="true\n")
                if isinstance(head, Exception):
                    raise head
                return SimpleNamespace(stdout=head + "\n")

            self.git.side_effect = git
            with self.subTest(head=str(head)):
                code, _, error = self.invoke(["heilongjiang", "capture", "--approval", APPROVAL])
                self.assertEqual(code, 2)
                self.assertIn("adapting_operation_log_failed", error)
        self.assertFalse(self.data.exists())
        self.assert_no_actions()

    def test_log_failure_prevents_both_capture_and_candidate_actions(self):
        for command, arguments in (("capture", COMMAND_ARGUMENTS["capture"]), ("candidate", CANDIDATE_ARGS)):
            with self.subTest(command=command), patch.object(cli.os, "fsync", side_effect=OSError("fixture")), \
                    patch.object(cli, "_capture" if command == "capture" else "cmd_candidate") as action:
                code, _, error = self.invoke(["heilongjiang", command, *arguments])
                self.assertEqual(code, 2)
                self.assertIn("adapting_operation_log_failed", error)
                action.assert_not_called()
        self.assert_no_actions()

    def test_candidate_is_offline_needs_no_approval_and_logs_before_saving(self):
        captures = self.data / "tianjin/captures"
        captures.mkdir(parents=True)
        capture_file = captures / "fixture.jsonl"
        capture_file.write_text(json.dumps({"index": 1, "method": "POST", "path": "/fixture/query",
                                            "content_type": "application/json", "body": {"date": "2026-11-19"}}) + "\n")
        original = cli.adapt.candidate_from_capture

        def save(province, *args, **kwargs):
            row = self.operations(province.id)[-1]
            self.assertEqual(row["command"], "candidate")
            self.assertIsNone(row["approval"])
            self.assertEqual(row["arguments"]["file"], str(capture_file))
            self.assertNotIn("body", row["arguments"])
            return original(province, *args, **kwargs)

        with patch.object(cli.adapt, "candidate_from_capture", side_effect=save):
            code, stdout, error = self.invoke(["tianjin", "candidate", *CANDIDATE_ARGS, "--file", str(capture_file)])
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(json.loads(stdout)["status"], "candidate")
        self.assertTrue((self.profiles / "tianjin/datasets/fixture.json").is_file())
        self.assert_no_actions()

    def test_operation_arguments_project_only_approved_cli_fields(self):
        args = argparse.Namespace(command="capture", minutes=0.5, approval=APPROVAL,
                                  password="synthetic-private-value", arbitrary="synthetic-extra-value")
        cli._record_adapting_operation(Province.load("tianjin"), args)
        row = self.operations("tianjin")[-1]
        self.assertEqual(row["arguments"], {"minutes": 0.5})
        self.assertNotIn("synthetic-private-value", self.operation_path("tianjin").read_text())
        self.assertNotIn("synthetic-extra-value", self.operation_path("tianjin").read_text())
        self.assert_no_actions()

    def test_every_other_registered_command_is_denied_for_each_new_province(self):
        for pid in NEW_PROVINCES:
            extra = ({"sample-session", "first-handoff", "accept-quarantined", "retire-scope", "reopen-settled",
                      "review-unsent-attempt", "backfill-scopes", "backfill-early-rechecks", "candidate-run",
                      "hold-dataset", "review-directory-ownership", "recollect-directory-page", "recover-directory-snapshot", "observe-menus"}
                     if pid == "heilongjiang" else set())
            self.assertEqual(self.registered_commands(pid), set(COMMAND_ARGUMENTS) | extra)
            for command in set(COMMAND_ARGUMENTS) - ALLOWED_COMMANDS:
                with self.subTest(province=pid, command=command):
                    code, _, error = self.invoke([pid, command, *COMMAND_ARGUMENTS[command]])
                    self.assertEqual(code, 2)
                    self.assertIn("adapting_command_disabled:" + command, error)
            if pid == "heilongjiang":
                self.assertIn("adapting_command_disabled:backfill-early-rechecks",
                              self.invoke([pid, "backfill-early-rechecks", "--dry-run"])[2])
        self.assertFalse(self.data.exists())
        self.assert_no_actions()

    def test_menu_commands_need_nonempty_approval_for_each_new_province(self):
        for pid in NEW_PROVINCES:
            for command in ("menu-tree", "menu-observe"):
                base = [] if command == "menu-tree" else ["--menus", "m1", "--max-business-requests", "2"]
                for approval in (None, "", " \t\n"):
                    with self.subTest(province=pid, command=command, approval=approval):
                        code, _, error = self.invoke([pid, command, *base, *([] if approval is None else ["--approval", approval])])
                        self.assertEqual(code, 2)
                        self.assertIn("--approval" if approval is None else "approval_required", error)
        self.assertFalse(self.data.exists())
        self.assert_no_actions()

    def test_old_provinces_do_not_have_menu_parsers(self):
        for pid in OLD_PROVINCES:
            for command in ("menu-tree", "menu-observe"):
                code, _, error = self.invoke([pid, command, *COMMAND_ARGUMENTS[command]])
                self.assertEqual(code, 2)
                self.assertIn("invalid choice", error)
        self.assertFalse(self.data.exists())
        self.assert_no_actions()

    def test_new_menu_commands_log_before_dispatch(self):
        async def action(province, args):
            row = self.operations(province.id)[-1]
            self.assertEqual((row["command"], row["approval"], row["code_sha_source"]), (args.command, APPROVAL, "git"))
            self.assertTrue((province.instance() / "observation.lock").exists())

        with patch.object(cli, "_menu_recon", new_callable=AsyncMock, side_effect=action) as dispatch:
            for pid in (*NEW_PROVINCES, "jilin"):
                for command in ("menu-tree", "menu-observe"):
                    self.assertEqual(self.invoke([pid, command, *COMMAND_ARGUMENTS[command]])[0], 0)
        self.assertEqual(dispatch.await_count, 6)

    def test_capture_and_menu_commands_share_the_owner_and_human_block(self):
        from pmos.browser.observation import observation_owner
        instance = self.data / "heilongjiang"
        with observation_owner(instance), patch.object(cli, "_menu_recon", new_callable=AsyncMock) as dispatch:
            for command in ("capture", "menu-tree", "menu-observe"):
                code, _, error = self.invoke(["heilongjiang", command, *COMMAND_ARGUMENTS[command]])
                self.assertEqual(code, 2)
                self.assertIn("observation_page_already_owned", error)
            dispatch.assert_not_called()
        (instance / "state").mkdir()
        marker = instance / "state/block.json"
        marker.write_text('{"reason":"observation_http_403"}')
        before = marker.read_bytes()
        for command in ("capture", "menu-tree", "menu-observe"):
            code, _, error = self.invoke(["heilongjiang", command, *COMMAND_ARGUMENTS[command]])
            self.assertEqual(code, 2)
            self.assertIn("observation_block_requires_human_review", error)
        self.assertEqual(marker.read_bytes(), before)
        self.assert_no_actions()

    def test_menu_arguments_reject_invalid_budget_and_ambiguous_input(self):
        for menus, budget in (("", "1"), ("m1,m1", "1"), ("/route?secret=value", "1"),
                              ("https://example.invalid/x", "1"), ("m1", "0"), ("m1", "-1"), ("m1", "nan")):
            code, _, _ = self.invoke(["heilongjiang", "menu-observe", "--menus", menus,
                                     "--max-business-requests", budget, "--approval", APPROVAL])
            self.assertEqual(code, 2)
        self.assertFalse(self.data.exists())

    def test_new_province_stays_disabled_for_every_province(self):
        for pid in (*OLD_PROVINCES, *NEW_PROVINCES):
            with self.subTest(province=pid):
                code, _, error = self.invoke(["new-province", pid, "--name", "Fixture", "--origin", "https://example.invalid"])
                self.assertEqual(code, 2)
                self.assertIn("offline_release_live_actions_disabled", error)
        self.assertFalse(self.data.exists())
        cli.adapt.scaffold.assert_not_called()
        self.assert_no_actions()


class CaptureObserver(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.page = SimpleNamespace(url="https://example.invalid/report", context=Mock())
        self.browser = SimpleNamespace(contexts=[SimpleNamespace(pages=[self.page])])
        self.driver = SimpleNamespace(chromium=SimpleNamespace(connect_over_cdp=AsyncMock(return_value=self.browser)),
                                      stop=AsyncMock())
        self.manager = SimpleNamespace(start=AsyncMock(return_value=self.driver))
        self.province = SimpleNamespace(id="heilongjiang", name="Fixture", origin="https://example.invalid",
                                       instance=lambda: self.root,
                                       browser_config=lambda: {"cdp_url": "http://127.0.0.1:9222", "page_url_contains": "/report",
                                                               "work_page": {"name": "fixture", "reenter_on_attach": True}})
        self.modules = patch.dict(sys.modules, {"playwright": SimpleNamespace(),
                                               "playwright.async_api": SimpleNamespace(async_playwright=lambda: self.manager)})
        self.modules.start()
        self.addCleanup(self.modules.stop)

    async def test_observer_attaches_only_an_existing_page_and_ignores_work_page_navigation(self):
        with patch("pmos.browser.attach.work_page", side_effect=AssertionError("must not navigate")), \
                patch("pmos.browser.attach.reenter_work_page", side_effect=AssertionError("must not reenter")), \
                patch.object(cli, "_browser", side_effect=AssertionError("must not initialize a worker")):
            driver, recorder = await cli._capture_observer(self.province)
        self.assertIs(driver, self.driver)
        self.driver.chromium.connect_over_cdp.assert_awaited_once_with("http://127.0.0.1:9222")
        self.page.context.on.assert_called_once()
        self.assertEqual(self.page.context.on.call_args.args[0], "response")
        self.assertEqual(recorder.count, 0)
        self.assertFalse(recorder.path.exists())
        await driver.stop()

    async def test_observer_fails_without_creating_a_page_and_disconnects_driver(self):
        self.browser.contexts[0].pages.clear()
        with self.assertRaisesRegex(RuntimeError, "site_page_missing"):
            await cli._capture_observer(self.province)
        self.driver.stop.assert_awaited_once()
        self.assertEqual(list(self.root.iterdir()), [])

    async def test_capture_uses_the_passive_observer_and_stops_only_the_driver(self):
        recorder = SimpleNamespace(path=self.root / "fixture.jsonl", count=0)
        with patch.object(cli, "_capture_observer", new_callable=AsyncMock, return_value=(self.driver, recorder)) as observer, \
                patch.object(cli, "_browser", side_effect=AssertionError("must not initialize a worker")), \
                patch.object(cli, "_stop_event", return_value=asyncio.Event()), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            await cli._capture(self.province, 0)
        observer.assert_awaited_once_with(self.province)
        self.driver.stop.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
