"""Synthetic production directory tests. All routes end in the in-memory gate."""
import asyncio
from copy import deepcopy
from dataclasses import replace
from datetime import date
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from pmos import directory_scan as scans, production
from pmos.contracts import ParsedArtifact
from pmos.engine import task_identity
from pmos.faults import Fault
from pmos.pacing import Policy
from pmos.production_accounting import ProductionLog, initialize_accounting
from pmos.production_handoff import SOURCE
from pmos.province import Province
from pmos.province_registry import PROVINCE_GATES, GateRegistration
from pmos.spec import DatasetSpec, SpecError
from observation_helpers import Clock, Page, Request, Response, Route

START = date(2026, 1, 1)
DAY2 = date(2026, 1, 2)
DAY3 = date(2026, 1, 3)
ACCOUNT = "fixture-owner"


def declaration(*, size=2, window=False, wire=True):
    rule = {"name": "directory", "generation": 1, "review_sha256": "a" * 64,
            "page_size": size, "source_page": "data.current", "source_size": "data.size",
            "model": {"page": "pager.page", "size": "pager.size", "total": "pager.total", "rows": "visibleRows"},
            "id_fields": ["id"], "order": [["id", "asc", "text"]], "attachment_field": "attachment",
            "set": {"query.sort": "native-id-ascending"}}
    if wire:
        rule.update(wire_page_fields=["pager.page", "pager.size"], match_request_body={"sort": "native-id-ascending"})
    if window:
        rule["window"] = {"basis": "update", "field": "updated", "row_format": "date", "bound_format": "date",
                          "end_inclusive": True, "start": "2026-01-01", "history_end": "2027-01-01", "lag_days": 0,
                          "window_days": 2, "cadence_days": 1, "overlap_days": 1, "reconcile_days": 7}
        rule["set"].update({"query.start": "{scan_start}", "query.end": "{scan_end}"})
        if wire:
            rule["match_request_body"].update(start="{scan_start}", end="{scan_end}")
    else:
        rule["visible_interval_days"] = 0
    return rule


def record(name, content="A", *, updated="2026-01-01", refs=()):
    return {"id": name, "content": content, "updated": updated, "attachment": json.dumps(list(refs))}


def decode(raw, contract):
    data = json.loads(raw)["data"]
    rows = data if isinstance(data, list) else data.get("records") or [] if data else []
    return ParsedArtifact(rows, not rows)


def navigation_plan(registration, spec):
    return {"dataset": spec.id, "entry": "/fixture/#/home", "size": spec.request["args"][2]}


def same_route(registration, actual, expected, origin):
    return actual == origin + expected


class Fixture:
    def __init__(self, root, *, rules=None, province="heilongjiang", flat=False, max_pages=10000, budget=100):
        self.root = root
        self.on = DAY2
        self.now = 1000.0
        self.runs = self.remounts = 0
        self.province = Province(province, "合成省", "https://example.invalid",
                                 Policy.from_dict({"response_interval_seconds": .2}), {}, {}, directory=root / "profile")
        (self.province.directory / "scripts").mkdir(parents=True)
        (self.province.directory / "scripts/heilongjiang_bind_query.js").write_text("async () => true")
        request = {"transport": "component", "method": "POST", "path": "/fixture-data", "frame": "/fixture/#/directory",
                   "component": "Fixture", "call": "query", "args": [None, 1, None if flat else 1],
                   "prepare": [{"script": "heilongjiang_bind_query", "args": {
                       "preparePageSize": None if flat else 1, "wirePageFields": None,
                       "dataset": "fixture", "documentPath": "/fixture/", "route": "/directory", "menuIdentitySha256": "b" * 64}}]}
        if not flat:
            request["pagination"] = {"page": "args.1", "records": "data.records", "total": "data.total", "page_size": 1,
                                     "first_page": 1, "max_pages": max_pages}
        self.spec = DatasetSpec("fixture", "合成目录", "enabled", {"kind": "snapshot"}, request, {"kind": "json"},
                                source={"decoder_contract": {"shape": "fixture"}, "menu_path": ["合成", "目录"],
                                        "menu_identity_sha256": "b" * 64}, directory_scans=rules or [])
        self.save()
        self.engine = None
        self.open()
        ledger = self.engine.ledger
        ledger.db.execute("INSERT INTO migration_owner VALUES(1,?,?)", (province, ACCOUNT))
        ledger.db.execute("INSERT INTO migration_sources VALUES(?,?,?)", (SOURCE, "c" * 64, "d" * 64))
        ledger.grant_handoff({"version": 1, "province": province, "account_alias": ACCOUNT,
            "scope": [self.spec.id], "snapshots": [{"source_id": SOURCE, "snapshot_sha256": "c" * 64}],
            "legacy_owner": {"stopped_evidence": {"fixture": True}}, "seeding": "spec_periods", "request_budget": budget,
            "code_sha": "e" * 40, "approval": "合成批准", "session": {}})
        self.engine.state.set_control(collect=True)
        self.engine.seed()
        self.old = self.engine.ledger.db.execute("SELECT period FROM tasks").fetchone()[0]
        self.db.execute("UPDATE tasks SET status='saved',artifact_sha256='old-archive',reason='pages=1,records=1'")
        self.rows = [record("a"), record("b"), record("c")]
        self.calls, self.aborted, self.routes = [], [], []
        self.response_edit = self.view_edit = self.wire_edit = None
        self.status = 200
        self.no_headers = False

    def save(self):
        self.spec.save(self.province.datasets_dir / "fixture.json")

    @property
    def db(self):
        return self.engine.ledger.db

    def open(self, *, active=True):
        if self.engine is not None:
            self.engine.release()
        self.engine = production.ProductionEngine(self.province, ACCOUNT, SimpleNamespace(decode=decode),
                                                  instance=self.root / "isolated", clock=lambda: self.now)
        initialize_accounting(self.engine.ledger)
        self.engine.gate_registration = replace(PROVINCE_GATES[self.province.id],
            production_directory_scans=frozenset({self.spec.id}) if active else frozenset())
        self.runs += 1
        page = Page()
        page.page = page
        async def reload(**kwargs):
            self.remounts += 1
        page.reload = reload
        self.gate = production.ProductionGate(page, self.engine, ProductionLog(self.engine.ledger, f"fixture-{self.runs}"),
                                              asyncio.Event(), dataset_paths={"/fixture-data"}, background_paths=(), telemetry_paths=())
        self.gate.navigation_registration = self.engine.gate_registration
        clock = Clock()
        self.gate.clock, self.gate.sleep, self.gate.last_end = clock, clock.sleep, None
        self.engine.transport = production.ProductionTransport(SimpleNamespace(invoke=self.invoke, directory_view=self.view), self.gate)

    async def invoke(self, request):
        gate = self.gate
        gate.expect(gate.page, request)
        _, page, size = request["args"]
        config = request.get(scans.REQUEST_KEY)
        self.target = config
        result = list(self.rows)
        zipped = request.get("set", {})
        if "query.start" in zipped:
            result = [row for row in result if zipped["query.start"] <= row["updated"] <= zipped["query.end"]]
        visible = result if size is None else result[(page - 1) * size:page * size]
        value = result if size is None else {"records": visible, "current": page, "size": size, "total": len(result), "next": 0}
        ui = {"rows": [[row["id"]] for row in visible], "model": deepcopy(config["model"]) if config else {}}
        if size is not None:
            ui.update(page=page, size=size, total=len(result))
        self.current_ui = self.view_edit(ui) if config and self.view_edit else ui
        payload = {"status": 0, "data": value}
        if config and self.response_edit:
            payload = self.response_edit(payload, page)
        answer = Response(status=self.status, payload=payload)
        answer.headers = {"content-type": "application/json"}
        body = {"pager": {"page": page, "size": size}, "sort": zipped.get("query.sort"),
                "start": zipped.get("query.start"), "end": zipped.get("query.end")}
        if self.wire_edit:
            self.wire_edit(body)
        actual = Request(self.province.origin + request["path"], body=body, response=answer)
        actual.post_data_json = body
        actual.frame = gate.page
        if self.no_headers:
            actual.response = AsyncMock(return_value=None)
        route = Route(actual, before=lambda: self.calls.append((bool(config), page, size)))
        self.routes.append(route)
        await gate.handle(route)
        if route.abort_calls:
            self.aborted.append(page)

    async def view(self, config):
        return self.current_ui

    async def tick(self):
        self.now += 1
        with patch.object(production.periods, "today", return_value=self.on):
            await self.engine.tick()

    async def finish(self, limit=12):
        for _ in range(limit):
            await self.tick()
            row = self.latest()
            if row is not None and row["state"] != "pending":
                return row
        raise AssertionError("fixture did not settle")

    def latest(self):
        if self.engine.ledger._table_exists("directory_scans"):
            return self.db.execute("SELECT * FROM directory_scans ORDER BY id DESC LIMIT 1").fetchone()

    def close(self):
        self.engine.release()


class DirectoryScans(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for name, implementation in (("plan", navigation_plan), ("same_route", same_route)):
            navigator = patch.object(GateRegistration, name, implementation)
            navigator.start()
            self.addCleanup(navigator.stop)

    def fixture(self, **options):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        fixture = Fixture(Path(temp.name), **options)
        self.addCleanup(fixture.close)
        return fixture

    async def test_unlisted_tables_match_legacy_requests_tasks_and_archives(self):
        self.assertEqual(PROVINCE_GATES["jilin"].production_directory_scans, frozenset())
        self.assertEqual(PROVINCE_GATES["heilongjiang"].production_directory_scans, frozenset({"HL236"}))
        for province in ("jilin", "heilongjiang"):
            with self.subTest(province=province):
                outcomes = []
                for rules in ([], [declaration(window=True)]):
                    fixture = self.fixture(rules=rules, province=province)
                    fixture.engine.gate_registration = PROVINCE_GATES[province]
                    fixture.rows = [record("a")]
                    fixture.db.execute("UPDATE tasks SET status='pending',artifact_sha256=NULL,reason=NULL")
                    await fixture.tick()
                    await fixture.tick()
                    expected = task_identity(province, ACCOUNT, fixture.spec, fixture.old, page=1).key
                    actual = fixture.db.execute("SELECT identity_key FROM attempt_identities").fetchone()[0]
                    self.assertEqual(actual, expected)
                    self.assertIsNone(fixture.latest())
                    self.assertFalse(fixture.engine.state.read("directory_view_dirty"))
                    self.assertFalse((fixture.engine.instance / "directory_original").exists())
                    self.assertNotIn("directory_scans", production.production_status(fixture.engine.instance, {"fixture": fixture.spec}))
                    outcomes.append((fixture.calls, [tuple(item) for item in fixture.db.execute("SELECT * FROM tasks")],
                                     [(item["path"], item["sha256"]) for item in fixture.engine.archive.records()]))
                self.assertEqual(outcomes[0], outcomes[1])

    async def test_unlisted_table_with_existing_scan_cannot_resume_or_send(self):
        fixture = self.fixture(rules=[declaration()])
        await fixture.tick()
        scan = fixture.latest()
        plan = scans.load_plan(scan)
        fixture.engine.gate_registration = PROVINCE_GATES[fixture.province.id]
        enabled = [fixture.spec]
        self.assertEqual(scans.active(fixture.engine, enabled), [])
        self.assertIsNone(scans.select(fixture.engine, enabled))
        fixture.engine._directory_context = (plan, scan)
        page, pass_no = scan["next_page"], scan["pass_no"]
        with self.assertRaisesRegex(Fault, "directory_operation_not_authorized"):
            await fixture.engine.request("collect", plan.request(page)[0], plan.spec.response,
                dataset=fixture.spec.id, period=scans.scan_period(plan), scope=scans.coordinates(pass_no, page),
                identity=plan.identity(fixture.engine, pass_no, page))
        self.assertEqual(fixture.calls, [(True, 1, 2)])

    async def test_registry_alone_and_normal_collection_cannot_invent_scan_identity(self):
        fixture = self.fixture()
        await fixture.tick()
        self.assertIsNone(fixture.latest())
        identity = replace(task_identity("heilongjiang", ACCOUNT, fixture.spec, fixture.old, page=1), operation=scans.OPERATION)
        with self.assertRaisesRegex(Fault, "directory_operation_not_authorized"):
            await fixture.engine.request("collect", fixture.spec.build(fixture.old), fixture.spec.response,
                                         dataset=fixture.spec.id, period=fixture.old, identity=identity)
        self.assertEqual(fixture.calls, [])

    async def test_pinned_size_restarts_and_larger_scan_stays_separate(self):
        fixture = self.fixture(rules=[declaration()])
        old = [tuple(row) for row in fixture.db.execute("SELECT * FROM tasks")]
        await fixture.tick()
        key = fixture.latest()["scan_key"]
        self.assertEqual(fixture.latest()["next_page"], 2)
        fixture.spec.directory_scans = [{**declaration(size=3), "generation": 2}]
        fixture.save()
        fixture.open()
        finished = await fixture.finish()
        self.assertEqual((finished["scan_key"], finished["state"]), (key, "complete"))
        self.assertEqual(fixture.calls, [(True, 1, 2), (True, 2, 2), (True, 1, 2), (True, 2, 2)])
        later = await fixture.finish()
        self.assertNotEqual(later["scan_key"], key)
        self.assertEqual(fixture.calls[-1], (True, 1, 3))
        first = fixture.db.execute("SELECT ordered_sha256 FROM directory_pages WHERE scan_key=? AND pass_no=1", (key,)).fetchall()
        self.assertEqual(len(first), 2)
        def row_set(scan):
            return [tuple(row) for row in fixture.db.execute("SELECT record_key,content_sha256 FROM directory_rows "
                "WHERE scan_key=? AND pass_no=1 ORDER BY page,position", (scan,))]
        self.assertEqual(row_set(key), row_set(later["scan_key"]))
        self.assertEqual(old, [tuple(row) for row in fixture.db.execute("SELECT * FROM tasks")])
        self.assertEqual(fixture.spec.request["pagination"]["page_size"], 1)
        for row in fixture.db.execute("SELECT identity_json FROM attempt_identities"):
            self.assertEqual(json.loads(row[0])["operation"], scans.OPERATION)
        self.assertTrue(fixture.latest()["coverage_sha256"])
        self.assertEqual(fixture.engine.ledger.attempts_since_handoff(), 5)

    async def test_equal_total_moving_pages_or_changed_content_stop_second_pass(self):
        for new_rows in ([record("a"), record("b"), record("d")], [record("a"), record("b", "B"), record("c")]):
            with self.subTest(new_rows=new_rows):
                fixture = self.fixture(rules=[declaration(window=True)])
                await fixture.tick()
                await fixture.tick()
                self.assertEqual((fixture.latest()["pass_no"], fixture.latest()["next_page"]), (2, 1))
                fixture.rows = new_rows
                failed = await fixture.finish()
                self.assertEqual((failed["state"], failed["reason"]), ("incomplete", "directory_reconciliation_drift"))
                self.assertEqual(scans.frontier(fixture.db, failed["stream"], "2026-01-01"), START)
                self.assertEqual(fixture.db.execute("SELECT COUNT(*) FROM directory_changes").fetchone()[0], 0)
                await fixture.tick()
                self.assertLessEqual(len(fixture.calls), 4)

    async def test_drift_duplicate_page_cap_and_short_non_tail_leave_originals(self):
        for reason, mode, max_pages in (("directory_total_drift", "total", 10000),
                ("directory_repeated_record_identity", "duplicate", 10000),
                ("directory_page_limit", "cap", 1), ("directory_page_rows_inconsistent", "truncated", 10000),
                ("directory_page_binding_changed", "size", 10000), ("directory_order_drift", "order", 10000)):
            with self.subTest(mode=mode):
                fixture = self.fixture(rules=[declaration()], max_pages=max_pages)
                if mode in ("duplicate", "total", "order"):
                    await fixture.tick()
                if mode == "duplicate":
                    fixture.rows[-1] = record("a")
                if mode == "order":
                    fixture.rows[:2] = [record("b"), record("c")]
                    fixture.rows[-1] = record("ab")
                if mode == "total":
                    fixture.response_edit = lambda payload, _: {**payload, "data": {**payload["data"], "total": 4}}
                if mode == "truncated":
                    fixture.response_edit = lambda payload, _: {**payload, "data": {**payload["data"], "records": [record("a")]}}
                if mode == "size":
                    fixture.response_edit = lambda payload, _: {**payload, "data": {**payload["data"], "size": 1}}
                row = await fixture.finish()
                self.assertEqual((row["state"], row["reason"]), ("incomplete", reason))
                self.assertTrue(fixture.engine._directory_archive.records())
                self.assertIsNone(row["coverage_sha256"])

    async def test_complete_exact_multiple_and_explicit_zero_ignore_placeholder_next(self):
        for count in (0, 4):
            fixture = self.fixture(rules=[declaration()])
            fixture.rows = [record(f"r{i}") for i in range(count)]
            row = await fixture.finish()
            self.assertEqual((row["state"], row["total"]), ("complete", count))
            self.assertEqual([page for _, page, _ in fixture.calls], [1, 2, 1, 2] if count else [1])

    async def test_source_total_missing_and_flat_fixed_length_are_not_coverage(self):
        fixture = self.fixture(rules=[declaration()])
        fixture.response_edit = lambda payload, _: {**payload, "data": {**payload["data"], "total": None}}
        self.assertEqual((await fixture.finish())["reason"], "directory_total_unverified")
        rule = declaration()
        for key in ("source_page", "source_size", "wire_page_fields", "match_request_body", "page_size"):
            rule.pop(key)
        rule["model"] = {"rows": "visibleRows"}
        fixture = self.fixture(rules=[rule], flat=True)
        fixture.rows = [record(f"r{i:02}") for i in range(20)]
        row = await fixture.finish()
        self.assertEqual(row["reason"], "directory_unpaginated_extent_unverified")
        self.assertEqual(fixture.db.execute("SELECT COUNT(*) FROM directory_rows").fetchone()[0], 20)

    async def test_wrong_wire_filter_is_aborted_without_charge(self):
        fixture = self.fixture(rules=[declaration(window=True)])
        fixture.wire_edit = lambda body: body.update(start="2025-12-31")
        row = await fixture.finish()
        self.assertEqual(row["reason"], "sampling_request_outside_scope")
        self.assertEqual(fixture.calls, [])
        self.assertEqual(fixture.aborted, [1])
        self.assertEqual(fixture.engine.ledger.attempts_since_handoff(), 0)
        self.assertEqual(fixture.db.execute("SELECT outcome FROM attempts").fetchone()[0], "not_sent")

    async def test_post_response_model_mismatch_leaves_complete_raw_but_not_coverage(self):
        fixture = self.fixture(rules=[declaration(window=True, wire=False)])
        fixture.view_edit = lambda ui: {**ui, "model": {**ui["model"], "query.end": "2026-01-02"}}
        row = await fixture.finish()
        self.assertEqual((row["state"], row["reason"]), ("incomplete", scans.MODEL_MISMATCH))
        self.assertTrue(fixture.engine._directory_archive.records())
        self.assertEqual(len(fixture.calls), 1)

    async def test_gap_at_final_checkpoint_does_not_close(self):
        fixture = self.fixture(rules=[declaration(size=1)])
        fixture.rows = [record("a"), record("b"), record("c")]
        await fixture.tick()
        await fixture.tick()
        fixture.db.execute("DELETE FROM directory_pages WHERE page=1")
        failed = await fixture.finish()
        self.assertEqual((failed["state"], failed["reason"]), ("incomplete", "directory_page_gap"))

    async def test_completed_attempt_recovers_after_archive_before_scan_commit_without_sending(self):
        fixture = self.fixture(rules=[declaration(size=10)])
        with patch.object(scans, "save_page", side_effect=RuntimeError("fixture interruption")):
            with self.assertRaisesRegex(RuntimeError, "fixture interruption"):
                await fixture.tick()
        self.assertEqual(fixture.latest()["state"], "pending")
        self.assertEqual(len(fixture.calls), 1)
        block = fixture.engine.state.blocked()
        fixture.engine.state.clear_block(block["reason"])
        fixture.open()
        self.assertEqual((await fixture.finish())["state"], "complete")
        self.assertEqual(len(fixture.calls), 1)

    async def test_unknown_attempt_blocks_resend_even_with_new_contract_and_generation(self):
        fixture = self.fixture(rules=[declaration(window=True)])
        fixture.no_headers = True
        row = await fixture.finish()
        self.assertEqual(row["reason"], "directory_attempt_unresolved")
        self.assertEqual(len(fixture.calls), 1)
        block = fixture.engine.state.blocked()
        fixture.engine.state.clear_block(block["reason"])
        fixture.spec.directory_scans = [{**declaration(window=True), "name": "other", "generation": 2}]
        fixture.save()
        fixture.open()
        await fixture.tick()
        self.assertEqual(fixture.latest()["scan_key"], row["scan_key"])
        self.assertEqual(len(fixture.calls), 1)

    async def test_history_incremental_overlap_and_reappearing_content(self):
        fixture = self.fixture(rules=[declaration(size=20, window=True)])
        refs = ({"id": "synthetic-file", "name": "x.pdf"},) * 2
        for index, (on, content) in enumerate(((DAY2, "A"), (DAY3, "B"), (date(2026, 1, 4), "A")), 1):
            fixture.on = on
            # Same record remains in the overlap. A second unchanged record
            # would not create another change merely by being scanned again.
            fixture.rows = [record("a", content, updated="2026-01-01" if index <= 2 else "2026-01-02", refs=refs)]
            rule = fixture.spec.directory_scans[0]
            rule["ignore_fields"] = ["updated"]  # Synthetic time-only metadata.
            fixture.save()
            window = await fixture.finish()
            self.assertEqual(window["end"], on.isoformat())
            self.assertEqual(window["purpose"], "history" if index == 1 else "incremental")
        self.assertEqual(window["start"], "2026-01-02")
        self.assertEqual(scans.frontier(fixture.db, window["stream"], "2026-01-01"), date(2026, 1, 4))
        versions = [tuple(row) for row in fixture.db.execute("SELECT previous_sha256,content_sha256 FROM directory_changes ORDER BY rowid")]
        self.assertEqual(versions, [(None, versions[0][1]), (versions[0][1], versions[1][1]), (versions[1][1], versions[0][1])])
        self.assertEqual(fixture.db.execute("SELECT COUNT(*) FROM directory_versions").fetchone()[0], 2)
        self.assertEqual(fixture.db.execute("SELECT COUNT(*) FROM directory_references").fetchone()[0], 6)
        self.assertEqual([row[0] for row in fixture.db.execute("SELECT reference_position FROM directory_references WHERE scan_key=? ORDER BY reference_position",
                                                               (window["scan_key"],))], [0, 1])

    async def test_small_table_priority_snapshot_continues_before_idle_scans(self):
        fixture = self.fixture(rules=[declaration(size=1000)])
        fixture.rows = [record("a")]
        fixture.db.execute("UPDATE tasks SET status='pending',artifact_sha256=NULL")
        await fixture.tick()
        self.assertEqual(fixture.calls, [(False, 1, 1)])
        self.assertIsNone(fixture.latest())
        await fixture.tick()
        self.assertEqual(fixture.calls[-1], (True, 1, 1000))
        self.assertEqual(fixture.engine.archive.latest_period("fixture"), fixture.old)

    async def test_false_tail_and_page_size_wire_mismatch_are_distinct(self):
        fixture = self.fixture(rules=[declaration()])
        fixture.spec.request["pagination"]["last"] = "data.last"
        fixture.save()
        fixture.response_edit = lambda payload, _: {**payload, "data": {**payload["data"], "last": True}}
        self.assertEqual((await fixture.finish())["reason"], "directory_last_page_conflict")
        fixture = self.fixture(rules=[declaration()])
        fixture.wire_edit = lambda body: body["pager"].update(size=1)
        self.assertEqual((await fixture.finish())["reason"], "sampling_request_outside_scope")
        self.assertEqual(fixture.calls, [])

    async def test_null_source_and_row_outside_closed_boundary_do_not_count(self):
        fixture = self.fixture(rules=[declaration(window=True)])
        fixture.rows = []
        fixture.response_edit = lambda payload, _: {**payload, "data": None}
        self.assertEqual((await fixture.finish())["reason"], "directory_total_unverified")
        fixture = self.fixture(rules=[declaration(window=True)])
        fixture.rows = [record("a")]
        fixture.response_edit = lambda payload, _: {**payload, "data": {**payload["data"],
            "records": [record("a", updated=DAY2.isoformat())]}}
        self.assertEqual((await fixture.finish())["reason"], "directory_row_outside_window")

    async def test_approved_generation_can_split_known_gap_but_cannot_resurrect_old_window(self):
        fixture = self.fixture(rules=[declaration(window=True)])
        fixture.on = DAY3
        fixture.response_edit = lambda payload, _: {**payload, "data": {**payload["data"], "total": 9}}
        incomplete = await fixture.finish()
        self.assertEqual(incomplete["reason"], "directory_total_drift")
        rule = fixture.spec.directory_scans[0]
        rule["generation"] = 2
        rule["window"]["window_days"] = 1
        fixture.save()
        await fixture.tick()
        self.assertEqual(fixture.latest()["scan_key"], incomplete["scan_key"])
        rule["restart_incomplete"] = True
        fixture.save()
        fixture.response_edit = None
        completed = await fixture.finish()
        self.assertEqual(completed["state"], "complete")
        self.assertEqual(completed["end"], DAY2.isoformat())
        self.assertEqual(scans.frontier(fixture.db, completed["stream"], START.isoformat()), DAY2)
        self.assertEqual(fixture.db.execute("SELECT state FROM directory_scans WHERE id=?", (incomplete["id"],)).fetchone()[0], "incomplete")

    async def test_lag_cross_year_reconciliation_and_late_edit(self):
        rule = declaration(size=20, window=True)
        rule["window"].update(start="2026-12-29", window_days=2, cadence_days=2, reconcile_days=1)
        fixture = self.fixture(rules=[rule])
        fixture.on = date(2027, 1, 1)
        fixture.rows = [record("a", updated="2026-12-29"), record("b", updated="2026-12-31"), record("c", updated="2027-01-01")]
        history = await fixture.finish()
        self.assertEqual((history["start"], history["end"], history["total"]), ("2026-12-29", "2026-12-31", 1))
        history = await fixture.finish()
        self.assertEqual((history["end"], history["total"]), ("2027-01-01", 1))
        # The old record is edited without changing its December date; the next
        # older-window reconciliation sees it before the next increment is due.
        fixture.rows[0]["content"] = "late edit"
        reconcile = await fixture.finish()
        self.assertEqual((reconcile["purpose"], reconcile["start"], reconcile["end"]), ("reconcile", "2026-12-29", "2026-12-31"))
        self.assertEqual(fixture.db.execute("SELECT COUNT(*) FROM directory_changes WHERE scan_key=?", (reconcile["scan_key"],)).fetchone()[0], 1)
        fixture.on = date(2027, 1, 3)
        incremental = await fixture.finish()
        self.assertEqual((incremental["purpose"], incremental["start"], incremental["end"], incremental["total"]),
                         ("incremental", "2026-12-31", "2027-01-03", 2))
        self.assertEqual(fixture.db.execute("SELECT COUNT(*) FROM directory_changes WHERE scan_key=?", (incremental["scan_key"],)).fetchone()[0], 1)

    async def test_actual_10000_page_ceiling_never_sends_a_probe_after_cap(self):
        rule = declaration(size=1)
        fixture = self.fixture(rules=[rule])
        fixture.rows = [record(f"r{i:05}") for i in range(10001)]
        # Jump the fixture's durable cursor to the real ceiling. Seed one
        # verified preceding page to exercise the page-10000 decision itself.
        await fixture.tick()
        scan = fixture.latest()
        fixture.db.execute("UPDATE directory_pages SET page=9999 WHERE scan_key=?", (scan["scan_key"],))
        fixture.db.execute("UPDATE directory_scans SET next_page=10000 WHERE id=?", (scan["id"],))
        failed = await fixture.finish()
        self.assertEqual(failed["reason"], "directory_page_limit")
        await fixture.tick()
        self.assertEqual([page for _, page, _ in fixture.calls], [1, 10000])

    async def test_existing_rate_limit_gate_stops_and_holds_window(self):
        fixture = self.fixture(rules=[declaration()])
        fixture.status = 429
        failed = await fixture.finish()
        self.assertEqual(failed["reason"], "directory_attempt_unresolved")
        self.assertEqual(fixture.engine.state.blocked()["reason"], "observation_http_429")
        await fixture.tick()
        self.assertEqual(len(fixture.calls), 1)

    async def test_browser_prepares_model_before_target_and_passes_no_second_mutation(self):
        from pmos.browser import sampling

        page = Page()
        page.page = page
        actual_gate = SimpleNamespace(closed=False, navigation_registration=SimpleNamespace(same_route=lambda *_: True))
        events = []
        actual_gate.expect = lambda frame, request: events.append("armed")
        native = object.__new__(sampling.ComponentSampler)
        native.page, native.origin, native.timeout, native.sample_gate = page, "https://example.invalid", 1, actual_gate
        native.select_frame = AsyncMock(return_value=page)
        native._wait_for = AsyncMock()
        config = {"model": {"query.start": "2026-01-01"}}
        request = {"component": "Fixture", "call": "query", "frame": "/#/home", "set": config["model"], scans.REQUEST_KEY: config}

        async def evaluate(script, args):
            if script == sampling._DIRECTORY_PREPARE_JS:
                self.assertEqual(args["set"], config["model"])
                events.append("set")
            elif script == sampling._DIRECTORY_CHECK_JS:
                events.append("checked")
                return True
            elif script == sampling._COMPONENT_JS:
                self.assertEqual(args["set"], {})
                events.append("query")
            else:
                self.fail("unrecognized fixture script")

        page.evaluate = evaluate
        await native.invoke(request)
        self.assertEqual(events, ["set", "checked", "armed", "query"])
        page.evaluate = AsyncMock(return_value=False)
        with self.assertRaisesRegex(Fault, scans.MODEL_MISMATCH):
            await native.invoke(request)
        self.assertEqual(events, ["set", "checked", "armed", "query"])

    async def test_leaving_scan_remounts_view_once_before_old_collection(self):
        fixture = self.fixture(rules=[declaration(size=1000)])
        fixture.gate.page.url = fixture.province.origin + "/fixture/#/home"
        await fixture.finish()
        self.assertEqual(fixture.remounts, 1)
        fixture.db.execute("UPDATE tasks SET status='pending',artifact_sha256=NULL")
        await fixture.tick()
        await fixture.tick()
        self.assertEqual(fixture.remounts, 2)
        self.assertEqual(fixture.calls, [(True, 1, 1000), (False, 1, 1), (False, 2, 1)])
        self.assertFalse(fixture.engine.state.read("directory_view_dirty"))

    async def test_thousand_row_page_and_one_row_tail_are_proven_on_both_passes(self):
        fixture = self.fixture(rules=[declaration(size=1000)])
        fixture.rows = [record(f"r{i:04}") for i in range(1001)]
        completed = await fixture.finish()
        self.assertEqual((completed["state"], completed["total"]), ("complete", 1001))
        self.assertEqual([tuple(row) for row in fixture.db.execute(
            "SELECT pass_no,page,rows FROM directory_pages ORDER BY pass_no,page")],
            [(1, 1, 1000), (1, 2, 1), (2, 1, 1000), (2, 2, 1)])

    async def test_first_pass_original_must_still_exist_at_final_commit(self):
        fixture = self.fixture(rules=[declaration()])
        await fixture.tick()
        path = fixture.engine._directory_archive.root / fixture.db.execute("SELECT path FROM directory_pages").fetchone()[0]
        path.unlink()
        failed = await fixture.finish()
        self.assertEqual((failed["state"], failed["reason"]), ("incomplete", "directory_attempt_unresolved"))
        self.assertIsNone(failed["coverage_sha256"])

    async def test_contract_round_trip_and_canonical_china_epoch_bounds(self):
        rule = declaration(window=True)
        rule["window"].update(bound_format="epoch_ms", row_format="epoch_ms")
        fixture = self.fixture(rules=[rule])
        stored = DatasetSpec.load(fixture.spec.path)
        self.assertEqual(stored.directory_scans, [rule])
        native = scans.bound_values(rule, "2026-01-01", "2026-01-02")
        self.assertEqual(native["scan_end"] - native["scan_start"], 86_399_999)
        self.assertEqual(scans.observer_day(native["scan_end"], "epoch_ms"), START)
        self.assertEqual(scans.observer_day(native["scan_end"] + 1, "epoch_ms"), DAY2)
        scans.seed(fixture.engine, [fixture.spec], DAY2)
        plan = scans.load_plan(fixture.latest())
        request, model = plan.request(1)
        self.assertEqual(model["model"]["query.start"], native["scan_start"])
        self.assertEqual(request["match_request_body"]["end"], native["scan_end"])
        for invalid in ({"model": {"rows": "__proto__.x"}}, {"order": [["updated", "asc", "text"]]},
                        {"set": {"pager": "{scan_start}"}}, {"page_size": 1001}):
            stored.directory_scans = [{**rule, **invalid}]
            with self.assertRaises(SpecError):
                stored.check()
