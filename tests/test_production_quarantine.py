"""Recover deliberately rejected synthetic responses with no browser or site."""
from contextlib import ExitStack, closing, redirect_stderr, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from pmos import cli, production, production_quarantine as quarantine, queue_compat
from pmos.archive import Archive
from pmos.browser.observation import province_owner
from pmos.contracts import ParsedArtifact, canonical
from pmos.faults import Fault
from pmos.ledger import Ledger
from pmos.production_accounting import ProductionLog, initialize_accounting
from pmos.production_handoff import SOURCE
from pmos.province import Province, province_ids
from pmos.state import StateStore
from pmos.validate import Response
from sampling_helpers import profile
from test_production import ACCOUNT, CODE, set_production
from test_production_lifecycle import tree_sha

PERIOD, PREVIOUS = "2026-06-30", "2026-06-29"
APPROVAL = "  同意接纳这份合成答复\n原件已核对。  "
FIRST_NONEMPTY = "jilin_nonempty_schema_not_yet_observed"


def decode(raw, contract):
    data = json.loads(raw)["data"]
    rows = data.get("records", data.get("list"))
    if rows is None:
        if not contract.get("allow_null_empty_list"):
            raise Fault("jilin_object_rows_required", "site_data")
        rows = []
    if rows and contract["nonempty_schema_observed"] is False:
        raise Fault(contract.get("unreviewed_reason", FIRST_NONEMPTY), "site_data")
    if any(row["date"] != contract["expected_period"] for row in rows):
        raise Fault("jilin_period_echo_mismatch", "site_data")
    keys = ("current", "size") if contract["shape"] == "mybatis_page" else ("pageNum", "pageSize")
    if (contract["request_page"], contract["request_page_size"]) != (data[keys[0]], data[keys[1]]):
        raise Fault("jilin_request_response_pagination_mismatch", "site_data")
    return ParsedArtifact(rows, not rows, {"all_pages_verified": data["total"] == len(rows)})


DECODER = SimpleNamespace(decode=decode)


class Wire:
    def __init__(self, engine, run, *, empty=False, total=96):
        self.log = ProductionLog(engine.ledger, run)
        self.calls = []
        self.empty = empty
        self.total = total

    async def send(self, request):
        period, page, size = request["args"]
        self.calls.append((period, page))
        self.log.attempt = request["_pmos_attempt"]
        self.log.append({"event": "business_request", "sequence": len(self.calls),
                         "method": request["method"], "path": request["path"]})
        if self.empty:
            data = {"list": None, "pageNum": page, "pageSize": size, "total": 0}
        else:
            rows = [{"date": period, "value": n} for n in range(min(self.total, size))]
            data = {"records": rows, "current": page, "size": size, "total": self.total}
        raw = canonical({"status": 200, "data": data})
        self.log.append({"event": "business_response", "sequence": len(self.calls), "http_status": 200,
                         "outcome": "finished"})
        return Response(200, "application/json", raw)


class QuarantineTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.province, _ = profile(self.root, pages=(1,), scoped=True)
        set_production(self.province)
        stack.enter_context(patch.dict(os.environ, PMOS_DATA=str(self.root / "instances")))
        stack.enter_context(patch("pmos.browser.observation._province_lock_directory", return_value=self.root / "owners"))
        stack.enter_context(patch.object(quarantine, "load_decoder", return_value=DECODER))
        stack.enter_context(patch.object(cli, "_production_page", side_effect=AssertionError("browser_attachment")))
        profiles = self.root / "provinces"
        release = self.root / "release"
        release.mkdir()
        (release / "RELEASE.json").write_text(json.dumps({"commit": CODE}))
        stack.enter_context(patch.object(cli, "REPO", release))
        stack.enter_context(patch.object(cli, "PROVINCES", profiles))
        stack.enter_context(patch.object(cli, "province_ids", return_value=province_ids(profiles)))
        load = Province.load
        stack.enter_context(patch.object(Province, "load", side_effect=lambda pid: load(pid, profiles)))
        self.instance = self.province.instance()
        self.database = self.instance / "ledger.sqlite3"
        self.clock = 1000.0

    def engine(self):
        return production.ProductionEngine(self.province, ACCOUNT, DECODER, clock=lambda: self.clock)

    async def isolate(self, *, empty=False, total=96, revise=True, reason=FIRST_NONEMPTY):
        spec = self.province.datasets()["fixture"]
        spec.request["pagination"].update(page_size=200, records="data.list" if empty else "data.records")
        spec.request["args"][2] = 200
        spec.source["decoder_contract"].update(shape="publication_page" if empty else "mybatis_page",
                                              nonempty_schema_observed=False, unreviewed_reason=reason,
                                              response_period_fields=["date"],
                                              response_period_format="iso_day")
        spec.save()
        self.scope = spec.scope_items()[0][0]
        self.attempt_scope = f"{self.scope}.p0001"
        self.reason = "jilin_object_rows_required" if empty else reason
        with province_owner("jilin"):
            engine = self.engine()
            try:
                engine.acquire()
                ledger = engine.ledger
                initialize_accounting(ledger)
                receipt = {"version": 1, "province": "jilin", "account_alias": ACCOUNT,
                           "legacy_owner": {"stopped_evidence": True}, "scope": [spec.id],
                           "snapshots": [{"source_id": SOURCE, "snapshot_sha256": "a" * 64}],
                           "request_budget": 10, "code_sha": CODE, "approval": APPROVAL,
                           "session": {}, "seeding": "legacy_pending_only"}
                queue_compat.import_sampling_shadow(ledger, [], "jilin", ACCOUNT, snapshot_sha256="a" * 64)
                ledger.grant_handoff(receipt)
                ledger.seed(spec.id, [PERIOD, PREVIOUS], scope=self.scope)
                engine.state.set_control(collect=True)
                wire = engine.transport = Wire(engine, "first", empty=empty, total=total)
                await engine.tick()
                self.assertEqual(wire.calls, [(PERIOD, 1)])
                attempt = ledger.last_attempt("collect")
                self.assertEqual((attempt["outcome"], attempt["http_status"], attempt["reason"]), ("failed", 200, self.reason))
                self.attempt = attempt["id"]
                self.assertEqual(engine.dataset_holds()[spec.id]["status"], "quarantined")
                self.item = engine.quarantine.records()[0]
                self.manifest = engine.quarantine.manifest
                self.file = engine.quarantine.root / self.item["path"]
                self.assertEqual(ledger.task(spec.id, PERIOD, self.scope)["status"], "pending")
            finally:
                engine.release()
        if revise:
            spec.source["decoder_contract"].update(nonempty_schema_observed=True, allow_null_empty_list=True)
            spec.save()
        self.spec_sha = hashlib.sha256(canonical(spec.to_json())).hexdigest()
        self.state = StateStore(self.instance / "state")

    def invoke(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with (redirect_stdout(out), redirect_stderr(err),
              patch.object(Province, "browser_config", side_effect=AssertionError("browser_config_read"))):
            status = cli.main(["jilin", *args])
        return status, out.getvalue(), err.getvalue()

    def accept(self):
        return self.invoke("accept-quarantined", str(self.attempt), "--approval", APPROVAL)

    def assert_refusal(self, reason):
        before = tree_sha(self.root)
        self.assertEqual(self.accept(), (2, "", f"error: {reason}\n"))
        self.assertEqual(tree_sha(self.root), before)

    def ledger_facts(self):
        with closing(Ledger(self.database, read_only=True, immutable=True)) as ledger:
            return {table: list(map(tuple, ledger.db.execute(f"SELECT * FROM {table}"))) for table in
                    ("attempts", "attempt_identities", "production_requests", "production_budget", "released_attempts")}

    def assert_acceptance(self, expected):
        holds = self.state.read("dataset_holds")
        quarantine_files = tree_sha(self.manifest.parent)
        ledger_facts = self.ledger_facts()
        status, stdout, stderr = self.accept()
        self.assertEqual((status, stderr), (0, ""))
        result = json.loads(stdout)
        self.assertEqual((result["outcome"], result["source_sha256"], result["spec_sha256"]),
                         (expected, self.item["sha256"], self.spec_sha))
        self.assertEqual(self.ledger_facts(), ledger_facts)
        self.assertEqual(tree_sha(self.manifest.parent), quarantine_files)
        self.assertEqual(self.state.read("dataset_holds"), holds)
        self.assertFalse((self.instance / "operations.jsonl").exists())
        with closing(Ledger(self.database, read_only=True, immutable=True)) as ledger:
            attempt_id, source_sha, spec_sha, approval, at, outcome = ledger.db.execute(
                "SELECT * FROM production_quarantine_acceptances").fetchone()
            self.assertEqual((attempt_id, source_sha, spec_sha, approval, outcome),
                             (self.attempt, self.item["sha256"], self.spec_sha, APPROVAL, expected))
            self.assertTrue(ledger.consumed("fixture", PERIOD, self.attempt_scope))
            identity = ledger.db.execute("SELECT identity_key FROM attempt_identities WHERE attempt_id=?",
                                         (self.attempt,)).fetchone()[0]
            self.assertTrue(ledger.consumed_identity(identity))
            task = ledger.task("fixture", PERIOD, self.scope)
            self.assertEqual((task["status"], task["attempts"], task["artifact_sha256"]),
                             (expected, 1, self.item["sha256"] if expected == "saved" else None))
        events = [json.loads(line) for line in (self.state.root / "events.jsonl").read_text().splitlines()]
        self.assertEqual([e for e in events if e["phase"] == "quarantined_response_accepted"],
                         [{"at": at, "phase": "quarantined_response_accepted", **result}])
        records = Archive(self.instance / "original", "jilin").records()
        if expected == "saved":
            self.assertEqual(len(records), 1)
            record = records[0]
            self.assertEqual((record["scope"], record["records"], record["source_attempt_id"], record["acquisition"]),
                             (self.attempt_scope, 96, self.attempt, "quarantine_acceptance"))
            self.assertEqual((self.instance / "original" / record["path"]).read_bytes(), self.file.read_bytes())
        else:
            self.assertEqual(records, [])
            self.assertEqual(task["reason"], "verified_empty_listing")

    async def test_nonempty_then_release_resumes_at_previous_period(self):
        await self.isolate()
        self.assert_acceptance("saved")
        status, _, stderr = self.invoke("release-hold", "fixture", "--reason", self.reason, "--approval", APPROVAL)
        self.assertEqual((status, stderr), (0, ""))
        self.clock += 1
        with province_owner("jilin"):
            engine = self.engine()
            try:
                engine.acquire()
                wire = engine.transport = Wire(engine, "resumed")
                await engine.tick()
                self.assertEqual(wire.calls, [(PREVIOUS, 1)])
                self.assertEqual(engine.ledger.task("fixture", PREVIOUS, self.scope)["status"], "saved")
                self.assertIsNone(engine.state.blocked())
                self.assertEqual(engine.ledger.attempts_since_handoff(), 2)
            finally:
                engine.release()

    async def test_empty(self):
        await self.isolate(empty=True)
        self.assert_acceptance("empty")

    async def test_repeat_refused(self):
        await self.isolate()
        self.assert_acceptance("saved")
        self.assert_refusal("quarantined_attempt_already_accepted")

    async def test_wrong_hash_and_size(self):
        await self.isolate()
        self.file.write_bytes(b"x" * self.item["size"])
        self.assert_refusal("quarantined_original_hash_mismatch")
        self.file.write_bytes(b"x")
        self.assert_refusal("quarantined_original_size_mismatch")

    async def test_no_matching_manifest_or_ambiguous_entry(self):
        await self.isolate()
        self.manifest.write_text("")
        self.assert_refusal("quarantined_manifest_entry_not_unique")
        self.manifest.write_bytes((canonical(self.item) + b"\n") * 2)
        self.assert_refusal("quarantined_manifest_entry_not_unique")
        self.manifest.unlink()
        self.assert_refusal("quarantined_manifest_missing")

    async def test_missing_original(self):
        await self.isolate()
        self.file.unlink()
        self.assert_refusal("quarantined_original_missing_or_invalid_path")

    async def test_attempt_not_latest(self):
        await self.isolate()
        with closing(Ledger(self.database)) as ledger:
            later = ledger.begin("collect", "fixture", PERIOD, self.attempt_scope)
            ledger.not_sent(later, "fixture_not_sent")
        self.assert_refusal("quarantined_attempt_not_latest")

    async def test_unsettled_attempt_in_wal(self):
        await self.isolate()
        # Keep the committed pending row only in WAL. The refusal leaves all source bytes intact.
        with closing(Ledger(self.database)) as ledger:
            ledger.begin("keepalive", "outside", PREVIOUS)
            self.assertGreater(self.database.with_suffix(".sqlite3-wal").stat().st_size, 0)
            self.assert_refusal("production_unsettled_requires_review")

    async def test_pending_wire_request(self):
        await self.isolate()
        with closing(Ledger(self.database)) as ledger:
            ledger.db.execute("UPDATE production_requests SET outcome='pending'")
        self.assert_refusal("production_unsettled_requires_review")

    async def test_missing_hold_or_mismatched_reason_or_status(self):
        await self.isolate()
        for hold in ({}, {"fixture": {"reason": "other", "status": "quarantined"}},
                     {"fixture": {"reason": self.reason, "status": "paused"}}):
            with self.subTest(hold=hold):
                self.state.write("dataset_holds", hold)
                self.assert_refusal("quarantined_hold_mismatch")

    async def test_current_decoder_still_refuses(self):
        await self.isolate(revise=False)
        self.assert_refusal(FIRST_NONEMPTY)

    async def test_jilin_keeps_its_reason_allowlist_for_new_decoder_quarantines(self):
        await self.isolate(reason="fixture_new_decoder_error")
        self.assertEqual(self.item["failure_stage"], "decoder")
        self.assert_refusal("quarantined_attempt_reason_not_allowed")

    async def test_first_page_does_not_cover_reported_total(self):
        await self.isolate(total=300)
        self.assert_refusal("quarantined_answer_incomplete")

    async def test_refuses_unrelated_error_or_changed_identity(self):
        await self.isolate()
        with closing(Ledger(self.database)) as ledger:
            ledger.db.execute("UPDATE attempts SET reason='auth_expired'")
        self.assert_refusal("quarantined_attempt_reason_not_allowed")
        with closing(Ledger(self.database)) as ledger:
            ledger.db.execute("UPDATE attempts SET reason=?", (self.reason,))
            ledger.db.execute("UPDATE attempt_identities SET identity_key=?", ("b" * 64,))
        self.assert_refusal("quarantined_identity_mismatch")

    async def test_busy_province_owner_or_worker_lock(self):
        await self.isolate()
        with province_owner("jilin"):
            self.assert_refusal("province_browser_already_owned")
        engine = self.engine()
        try:
            engine.acquire()
            self.assert_refusal("production_instance_worker_owned")
        finally:
            engine.release()

    async def test_interruption_after_archive_reuses_manifest_on_retry(self):
        await self.isolate()
        ledger_facts = self.ledger_facts()
        with patch.object(Ledger, "settle_task", side_effect=OSError("synthetic interruption")):
            self.assertEqual(self.accept(), (2, "", "error: production_local_io_failed\n"))
        with closing(Ledger(self.database, read_only=True, immutable=True)) as ledger:
            self.assertEqual(ledger.task("fixture", PERIOD, self.scope)["status"], "pending")
        self.assertEqual(self.ledger_facts(), ledger_facts)
        self.assert_acceptance("saved")
