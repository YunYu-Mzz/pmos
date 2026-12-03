"""Offline end-to-end fixtures for the directory attachment gate and journal."""
import asyncio
import base64
from copy import deepcopy
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from observation_helpers import CDPSession, Request, Route
from test_directory_scan import Fixture, declaration, navigation_plan, record, same_route

from pmos import directory_file as files, production
from pmos.browser import directory_file as browser
from pmos.browser.sampling import GUARD_REQUEST_GONE, ComponentSampler, guard_browser
from pmos.faults import Fault
from pmos.pacing import Policy
from pmos.province_registry import GateRegistration, PROVINCE_GATES
from pmos.spec import DatasetSpec, SpecError

FILE_PATH = "/fixture-download"


def pdf(tag=b"first"):
    header = b"%PDF-1.5\n1 0 obj\n<< /Type /Catalog >>\nendobj\n% " + tag + b"\n"
    return (header + b"xref\n0 2\n0000000000 65535 f\n0000000009 00000 n\ntrailer\n<< /Size 2 /Root 1 0 R >>\n"
            + b"startxref\n%d\n%%%%EOF\n" % len(header))


class FileSession(CDPSession):
    def __init__(self, page, fixture):
        super().__init__(page)
        self.page, self.fixture = page, fixture
        self.position = 0
        self.sizes = []
        self.read_failed = False
        self.block_read = None
        self.abort_cleanup = False

    async def send(self, method, params=None):
        await super().send(method, params)
        if method == "Page.getFrameTree":
            frame, _, fragment = self.page.url.partition("#")
            return {"frameTree": {"frame": {"id": "current-frame", "url": frame, "urlFragment": "#" + fragment}}}
        if method == "Fetch.takeResponseBodyAsStream":
            self.position = 0
            return {"stream": "fixture-stream"}
        if method == "IO.read":
            if self.read_failed:
                raise OSError("fixture disconnected")
            if self.block_read is not None:
                await self.block_read.wait()
            body, size = self.fixture.body, params["size"]
            self.sizes.append(size)
            chunk = body[self.position:self.position + min(size, 55)]
            self.position += len(chunk)
            return {"data": base64.b64encode(chunk).decode(), "base64Encoded": True, "eof": self.position == len(body)}
        if method == "Fetch.failRequest" and self.abort_cleanup:
            raise OSError("fixture cleanup lost")


class FileFixture(Fixture):
    def __init__(self, root, **kwargs):
        super().__init__(root, rules=[declaration(size=5)], **kwargs)
        self.spec.directory_scans[0]["visible_interval_days"] = 1
        self.save()
        self.rows = [record("a", refs=[{"id": "file1", "name": "a.pdf", "revision": "v1"}]),
                     record("b", refs=[{"id": "file1", "name": "b.pdf", "revision": "v1"}])]
        self.body = pdf()
        self.wire_status, self.wire_media = 200, "application/pdf"
        self.edit_request = self.edit_pause = self.edit_args = None
        self.reply_event = True
        self.click_verified = True
        self.fire_side = self.stop_before_request = False
        self.forwarded, self.file_routes = [], []
        self.sessions = []

    async def prepare_file(self, *, references=None, version=False, limits=None, approval="1"*64, enable=True):
        scan = await self.finish()
        return self.contract(scan["scan_key"], references=references, version=version, limits=limits, approval=approval, enable=enable)

    def contract(self, scan, *, references=None, version=False, limits=None, approval="1"*64, enable=True):
        fields = {"id": "id", "name": "name"}
        if version:
            fields.update(version="revision", version_review_sha256="6" * 64)
        self.spec.directory_file = {
            "series": "directory", "review_sha256": "7"*64,
            "route": {"method": "GET", "path": FILE_PATH, "query": {"fileId": "{reference}", "rowId": "{parent0}"}},
            "action": {"root": ".report", "row": "tr", "control": "a.file", "parent_attributes": ["data-row"],
                       "reference_attribute": "data-file", **({"version_attribute": "data-revision"} if version else {})},
            "fields": fields,
            "batch": {"approval_sha256": approval, "handoff_sha256": self.engine.ledger.handoff()["receipt_sha256"],
                      "scan": scan, "references": references or [{"position": [1, 0, 0]}, {"position": [1, 1, 0]}],
                      **(limits or {})},
        }
        self.save()
        self.wire_setup(enable=enable)
        return self.spec.directory_file

    def wire_setup(self, *, enable=True):
        self.engine.gate_registration = replace(self.engine.gate_registration,
            production_directory_files=frozenset({self.spec.id}) if enable else frozenset())
        self.gate.navigation_registration = self.engine.gate_registration
        self.gate.file_paths = frozenset({FILE_PATH}) if enable else frozenset()
        page = self.gate.page
        page.main_frame = page
        page.url = self.province.origin + self.spec.request["frame"]
        page.is_detached = lambda: False
        original = page.evaluate

        async def evaluate(script, args=None):
            if script == browser.CLICK:
                return self.click(args)
            if script == "file_view_fixture":
                return self.current_ui
            return await original(script, args)

        page.evaluate = evaluate
        self.engine.transport.native.file_view = lambda frame, config: frame.evaluate("file_view_fixture")
        self.session = FileSession(page, self)
        self.sessions.append(self.session)

    def click(self, args):
        if self.edit_args and not self.edit_args(args):
            return False
        self.click_args = args
        gate, session = self.gate, self.session
        url = self.province.origin + FILE_PATH + "?fileId=" + args["reference"] + "&rowId=" + args["parent"][0]
        request = Request(url=url, method=args["method"], resource_type="document")
        request.frame = gate.page
        request.redirected_from = None
        if self.stop_before_request:
            self.engine.state.set_control(stop_all=True)
        if self.edit_request:
            self.edit_request(request)

        def continued():
            wire = dict(self.db.execute("SELECT * FROM production_requests WHERE attempt_id=? AND charged=1",
                                        (gate.attempt,)).fetchone())
            self.forwarded.append((self.now, wire))
            event = {"requestId": "fetch-" + str(gate.attempt), "networkId": "net-" + str(gate.attempt),
                     "frameId": "current-frame", "resourceType": "Document", "responseStatusCode": self.wire_status,
                     "request": {"url": request.url, "method": request.method},
                     "responseHeaders": [{"name": "content-type", "value": self.wire_media},
                                         {"name": "content-length", "value": str(len(self.body))}]}
            if self.edit_pause:
                self.edit_pause(event)
            if self.reply_event:
                session.emit("Network.requestWillBeSent", {"requestId": "net-" + str(gate.attempt),
                    "frameId": "current-frame", "request": {"url": request.url, "method": request.method}})
                session.emit("Fetch.requestPaused", event)

        route = Route(request, before=continued)
        self.file_routes.append(route)
        # Browser route callbacks are separate from the native click's JavaScript turn.
        gate._spawn(gate.handle(route))
        if self.fire_side:
            side = Request(self.province.origin + "/unreviewed-authorization")
            side.frame, side.redirected_from = gate.page, None
            self.side = Route(side)
            gate._spawn(gate.handle(self.side))
        return self.click_verified

    async def file_tick(self, seconds=10):
        self.now += seconds
        async with guard_browser(self.gate.page, self.gate):
            return await self.engine._idle_directory_file([self.spec])

    def refs(self):
        return files.report(self.db, [self.spec.id])[0]

    def attempt_rows(self):
        return self.db.execute("SELECT a.*,d.bytes_used,d.key FROM directory_file_attempts d JOIN attempts a ON d.attempt=a.id "
                               "ORDER BY a.id").fetchall()

    def restart(self):
        self.open()
        self.engine.acquire()
        self.wire_setup()


class DirectoryFiles(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for name, implementation in (("plan", navigation_plan), ("same_route", same_route)):
            started = patch.object(GateRegistration, name, implementation)
            started.start()
            self.addCleanup(started.stop)

    def fixture(self, **kwargs):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        fixture = FileFixture(Path(temp.name), **kwargs)
        self.addCleanup(fixture.close)
        return fixture

    async def test_unlisted_tables_match_original_requests_and_outputs(self):
        self.assertEqual(PROVINCE_GATES["jilin"].production_directory_files, frozenset())
        self.assertEqual(PROVINCE_GATES["heilongjiang"].production_directory_files, frozenset({"HL236"}))
        for province in ("heilongjiang", "jilin"):
            with self.subTest(province=province):
                results = []
                for declared in (False, True):
                    f = self.fixture(province=province)
                    if declared:
                        f.contract("0" * 64, enable=False)
                    f.engine.gate_registration = PROVINCE_GATES[province]
                    f.gate.navigation_registration = f.engine.gate_registration
                    f.db.execute("UPDATE tasks SET status='pending',artifact_sha256=NULL,reason=NULL")
                    await f.tick()
                    await f.tick()
                    self.assertFalse(f.engine.ledger._table_exists("directory_file_refs"))
                    self.assertNotIn("directory_files", production.production_status(f.engine.instance, {"fixture": f.spec}))
                    results.append((f.calls, [tuple(row) for row in f.db.execute("SELECT * FROM tasks")],
                                    [(row["path"], row["sha256"]) for row in f.engine.archive.records()]))
                self.assertEqual(*results)

    async def test_unlisted_table_cannot_activate_a_valid_attachment_batch(self):
        f = self.fixture()
        await f.prepare_file()
        self.assertEqual(files.approved(f.engine, [f.spec]), f.spec)
        f.engine.gate_registration = PROVINCE_GATES[f.province.id]
        self.assertIsNone(files.approved(f.engine, [f.spec]))
        self.assertIsNone(await f.file_tick())
        self.assertFalse(f.engine.ledger._table_exists("directory_file_batches"))
        self.assertEqual(f.forwarded, [])

    async def test_unapproved_batch_fake_operation_and_old_documents_cannot_send(self):
        f = self.fixture()
        await f.prepare_file()
        target, *_ = files.targets(f.engine, f.spec)[0]
        with self.assertRaisesRegex(Fault, "directory_file_operation_not_authorized"):
            await f.engine.request(files.OPERATION, target, {"kind": "pdf"}, dataset=f.spec.id, identity=target.identity)
        with self.assertRaisesRegex(ValueError, "directory_file_claim_required"):
            f.engine.ledger.begin("collect", f.spec.id, target.key, identity=target.identity)
        f.spec.directory_file["batch"]["handoff_sha256"] = "0" * 64
        f.save()
        self.assertIsNone(await f.file_tick())
        self.assertEqual(f.forwarded, [])
        with patch.object(f.province, "datasets", return_value={"fixture": f.spec}):
            f.spec.documents = {"download": {"transport": "native"}}
            with self.assertRaisesRegex(ValueError, "production_scope_requires_enabled_component"):
                production.validate_scope(f.province, [f.spec.id])

    async def test_gate_checks_frame_origin_method_path_parent_and_full_parameter_set(self):
        variants = {
            "frame": lambda request: setattr(request, "frame", SimpleNamespace(url=request.frame.url, page=request.frame)),
            "origin": lambda request: setattr(request, "url", request.url.replace("example.invalid", "outside.invalid")),
            "method": lambda request: setattr(request, "method", "POST"),
            "path": lambda request: setattr(request, "url", request.url.replace(FILE_PATH, FILE_PATH + "/extra")),
            "parent": lambda request: setattr(request, "url", request.url.replace("rowId=a", "rowId=b")),
            "file": lambda request: setattr(request, "url", request.url.replace("file1", "file2")),
            "extra": lambda request: setattr(request, "url", request.url + "&extra=1"),
            "duplicate": lambda request: setattr(request, "url", request.url + "&rowId=a"),
            "redirected_from": lambda request: setattr(request, "redirected_from", object()),
        }
        for name, edit in variants.items():
            with self.subTest(name=name):
                f = self.fixture()
                await f.prepare_file()
                f.edit_request = edit
                await f.file_tick()
                self.assertEqual(f.forwarded, [])
                self.assertEqual(f.file_routes[0].abort_calls, 1)
                self.assertEqual(f.attempt_rows()[0]["outcome"], "not_sent")
                self.assertEqual(f.refs()["rejected"], 1)
                self.assertIsNone(f.engine.state.blocked())

    async def test_parent_receipt_and_live_view_are_independent_checks(self):
        f = self.fixture()
        await f.prepare_file()
        original = f.current_ui
        f.current_ui = {**original, "rows": [["wrong-parent"], ["b"]]}
        self.assertIsNone(await f.file_tick())
        self.assertEqual(f.file_routes, [])
        f.current_ui = original
        page_path = f.db.execute("SELECT path FROM directory_pages").fetchone()[0]
        archive = f.engine.instance / "directory_original" / page_path
        archive.write_bytes(b"tampered fixture")
        self.assertIsNone(await f.file_tick())
        self.assertEqual(f.file_routes, [])
        self.assertEqual(f.attempt_rows(), [])

    async def test_verified_parent_page_can_run_before_other_directory_pages(self):
        f = self.fixture()
        f.spec.directory_scans[0]["page_size"] = 1
        f.save()
        await f.tick()
        scan = f.latest()
        self.assertEqual(scan["state"], "pending")
        f.contract(scan["scan_key"], references=[{"position": [1, 0, 0]}])
        await f.file_tick()
        self.assertEqual(f.refs()["linked"], 1)
        self.assertEqual(f.latest()["next_page"], 2)

    async def test_concurrent_matching_route_cannot_replace_an_unverified_click(self):
        f = self.fixture()
        await f.prepare_file()
        f.click_verified = False
        await f.file_tick()
        self.assertEqual(f.forwarded, [])
        self.assertEqual(f.file_routes[0].abort_calls, 1)

    async def test_direct_route_redirect_has_real_charged_302_and_no_follow_up(self):
        f = self.fixture()
        await f.prepare_file()
        f.wire_status = 302
        f.edit_pause = lambda event: event["responseHeaders"].append({"name": "Location", "value": "https://example.invalid/next"})
        await f.file_tick()
        self.assertEqual(f.refs()["rejected"], 1)
        self.assertEqual(f.attempt_rows()[0]["http_status"], 302)
        self.assertEqual(len(f.forwarded), 1)
        self.assertIn("Fetch.failRequest", [method for method, _ in f.session.calls])
        self.assertNotIn("Fetch.takeResponseBodyAsStream", [method for method, _ in f.session.calls])

    async def test_wrong_cdp_frame_or_missing_native_id_leaves_unknown(self):
        for edit in (lambda event: event.update(frameId="another-frame"), lambda event: event.pop("networkId")):
            f = self.fixture()
            await f.prepare_file()
            f.edit_pause = edit
            await f.file_tick()
            self.assertEqual(f.refs()["unknown"], 1)
            self.assertEqual(f.attempt_rows()[0]["outcome"], "unknown")
            self.assertTrue(f.engine.state.blocked())

    async def test_unreviewed_side_request_and_stop_all_never_forward(self):
        f = self.fixture()
        await f.prepare_file()
        f.fire_side = True
        await f.file_tick()
        self.assertEqual(f.side.abort_calls, 1)
        self.assertEqual(f.forwarded, [])
        self.assertEqual(f.refs()["rejected"], 1)
        f.fire_side = False
        f.stop_before_request = True
        await f.file_tick()
        self.assertEqual(f.forwarded, [])
        self.assertEqual(f.refs()["pending"], 1)

    async def test_prerequisites_and_interleaved_keeps_count_before_file_can_send(self):
        f = self.fixture()
        await f.prepare_file(limits={"max_requests": 3})
        # The already verified list consumes one slot. Add a charged keeper to
        # the same window using the real accounting writer.
        f.now += 1
        keep = f.engine.ledger.begin("keepalive", f.spec.id, "fixture")
        log = f.gate.log
        log.attempt = keep
        log.append(dict(event="business_request", sequence=90, method="POST", path="/keep"))
        log.append(dict(event="business_response", sequence=90, outcome="finished", http_status=200))
        f.engine.ledger.finish(keep, "success")
        log.attempt = None
        await f.file_tick()
        await f.file_tick()
        self.assertEqual(len(f.forwarded), 1)
        self.assertEqual(f.refs()["pending"], 1)
        self.assertEqual(f.db.execute("SELECT used FROM production_budget").fetchone()[0], 3)
        self.assertEqual(f.forwarded[0][1]["outcome"], "pending")

    async def test_idle_worker_does_not_open_page_and_uses_current_verified_view(self):
        f = self.fixture()
        await f.prepare_file()
        f.now += 10
        async with guard_browser(f.gate.page, f.gate):
            with patch.object(production.periods, "today", return_value=f.on):
                self.assertEqual(await f.engine.tick(), .2)
        self.assertEqual(len(f.forwarded), 1)
        self.assertEqual(f.refs()["linked"], 1)
        self.assertEqual(len(f.calls), 1)  # Only the preexisting directory query.
        status = production.production_status(f.engine.instance, {f.spec.id: f.spec})
        self.assertEqual(status["directory_file_distinct_original_sha256"], 1)

    async def test_next_request_uses_largest_interval_after_completed_response(self):
        for province, lane, trial, expected in ((1, 2, 5, 5), (7, 2, 5, 7), (1, 9, 5, 9), (1, 2, 8, 8)):
            with self.subTest(province=province, lane=lane, trial=trial):
                f = self.fixture()
                await f.prepare_file(limits={"interval_seconds": trial})
                f.spec.source["lane"] = "files"
                f.save()
                f.engine.policy = Policy.from_dict({"response_interval_seconds": province, "lane_intervals": {"files": lane}})
                await f.file_tick()
                self.assertEqual(len(f.forwarded), 1)
                ended = production.last_response_end(f.engine.ledger)
                f.now = ended
                self.assertEqual(f.engine.spacing_wait("keepalive"), expected)
                await f.file_tick(expected - 0.1)
                self.assertEqual(len(f.forwarded), 1)
                await f.file_tick(0.2)
                self.assertEqual(len(f.forwarded), 2)
                self.assertGreaterEqual(f.forwarded[-1][0] - ended, expected)

    async def test_pdf_container_failures_quarantine_and_protections_use_actual_status(self):
        checks = [
            (b"<!doctype html><input type='password'>", "application/octet-stream", 200, "production_auth_html"),
            (b'{"status":401,"msg":"login"}', "application/json", 200, "observation_business_unauthenticated"),
            (b'{"status":0,"data":[]}', "application/json", 200, None),
            (b"%PDF-1.5\nfake\n%%EOF\n", "application/pdf", 200, None),
            (pdf()[:-6], "application/pdf", 200, None),
            (pdf(), "application/pdf", 429, "observation_http_429"),
            (pdf(), "application/pdf", 412, "observation_http_412"),
        ]
        for body, media, status, blocked in checks:
            with self.subTest(media=media, status=status, body=body[:15]):
                f = self.fixture()
                await f.prepare_file()
                f.body, f.wire_media, f.wire_status = body, media, status
                await f.file_tick()
                self.assertEqual(f.refs()["isolated"], 1)
                self.assertEqual(f.refs()["distinct_original_sha256"], 1)
                self.assertEqual(f.attempt_rows()[0]["http_status"], status)
                receipt = next((f.engine.instance / "directory_file_original/receipts").glob("*.json"))
                evidence = json.loads(receipt.read_text())
                self.assertEqual(evidence["wire"]["state"], "isolated")
                self.assertEqual(evidence["original"]["sha256"], hashlib.sha256(body).hexdigest())
                self.assertEqual((f.engine.state.blocked() or {}).get("reason"), blocked)

    async def test_zero_length_truncated_and_above_limit_are_not_complete_originals(self):
        for name, body, length, limit, reason in (
            ("zero", b"", "0", 512, "empty"),
            ("truncated", pdf(), str(len(pdf()) + 2), 512, "truncated"),
            ("over_header", pdf(), str(len(pdf())), 50, "size_limit"),
            ("over_stream", pdf(), None, 80, "size_limit"),
        ):
            with self.subTest(name=name):
                f = self.fixture()
                await f.prepare_file(limits={"per_file_bytes": limit})
                f.body = body
                f.edit_pause = lambda event: event.update(responseHeaders=[
                    {"name": "content-type", "value": "application/pdf"},
                    *([{"name": "content-length", "value": length}] if length is not None else [])])
                await f.file_tick()
                self.assertEqual(f.refs()["rejected"], 1)
                self.assertEqual(f.refs()["distinct_original_sha256"], 0)
                self.assertEqual(f.attempt_rows()[0]["reason"], "directory_file_" + reason)
                if name == "over_header":
                    self.assertEqual(f.session.sizes, [])
                if name == "over_stream":
                    self.assertEqual(f.session.position, limit)
                    self.assertEqual(f.session.sizes, [limit, limit - 55])

    async def test_shared_byte_cap_checks_remaining_bytes_and_counts_rejected_full_bytes(self):
        f = self.fixture()
        size = len(f.body)
        await f.prepare_file(limits={"per_file_bytes": size, "total_bytes": size + 10})
        await f.file_tick()
        await f.file_tick()
        self.assertEqual([row["bytes_used"] for row in f.attempt_rows()], [size, 0])
        self.assertEqual(f.attempt_rows()[-1]["reason"], "directory_file_size_limit")
        self.assertEqual(f.refs()["linked"], 1)
        self.assertEqual(f.refs()["rejected"], 1)

    async def test_identical_bytes_keep_two_parent_links(self):
        f = self.fixture()
        await f.prepare_file()
        await f.file_tick()
        await f.file_tick()
        root = f.engine.instance / "directory_file_original"
        self.assertEqual(len(list(root.glob("blob/sha256/*.bin"))), 1)
        receipts = [json.loads(path.read_text()) for path in root.glob("receipts/*.json")]
        self.assertEqual(len({row["source"]["row_key"] for row in receipts}), 2)
        self.assertEqual(f.refs()["linked"], 2)
        self.assertEqual(f.refs()["distinct_original_sha256"], 1)

    async def test_same_id_changed_native_version_keeps_both_originals(self):
        f = self.fixture()
        selected = [{"position": [1, 0, 0]}]
        await f.prepare_file(references=selected, version=True)
        await f.file_tick()
        f.on = f.on.replace(day=3)
        f.body = pdf(b"revised")
        f.rows[0] = record("a", refs=[{"id": "file1", "name": "still-a.pdf", "revision": "v2"}])
        await f.tick()
        scan = await f.finish()
        f.contract(scan["scan_key"], references=selected, version=True, approval="2" * 64)
        await f.file_tick()
        self.assertEqual(f.refs()["linked"], 2)
        self.assertEqual(f.refs()["distinct_original_sha256"], 2)
        self.assertEqual(f.db.execute("SELECT COUNT(DISTINCT logical_key) FROM directory_file_refs WHERE state='linked'").fetchone()[0], 1)

    async def test_unversioned_id_needs_one_review_to_collect_changed_bytes(self):
        f = self.fixture()
        selected = [{"position": [1, 0, 0]}]
        await f.prepare_file(references=selected)
        await f.file_tick()
        for day, approval, recheck in ((3, "2", False), (4, "3", True), (5, "4", True)):
            f.on = f.on.replace(day=day)
            f.body = pdf(str(day).encode())
            await f.tick()
            scan = await f.finish()
            ref = {**selected[0], **({"recheck_sha256": "9" * 64} if recheck else {})}
            f.contract(scan["scan_key"], references=[ref], approval=approval * 64)
            await f.file_tick()
        self.assertEqual(len(f.forwarded), 2)
        self.assertEqual(f.refs()["linked"], 2)
        self.assertEqual(f.refs()["distinct_original_sha256"], 2)

    async def test_crash_after_original_and_receipt_resumes_without_a_request(self):
        f = self.fixture()
        await f.prepare_file(references=[{"position": [1, 0, 0]}])
        with patch.object(f.engine.ledger, "finish", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                await f.file_tick()
        self.assertEqual(f.refs()["unknown"], 1)
        self.assertEqual(len(list((f.engine.instance / "directory_file_original/receipts").glob("*.json"))), 1)
        f.restart()
        files.recover(f.engine)
        files.recover(f.engine)
        self.assertEqual(f.refs()["linked"], 1)
        self.assertIsNone(await f.file_tick())
        self.assertEqual(len(f.forwarded), 1)

    async def test_unknown_wire_never_reissues_after_restart(self):
        f = self.fixture()
        await f.prepare_file(references=[{"position": [1, 0, 0]}])
        f.session.read_failed = True
        await f.file_tick()
        self.assertEqual(f.refs()["unknown"], 1)
        self.assertTrue(f.engine.state.blocked())
        f.restart()
        files.recover(f.engine)
        self.assertFalse(files.targets(f.engine, f.spec))
        self.assertEqual(f.refs()["unknown"], 1)
        self.assertEqual(len(f.forwarded), 1)

    async def test_proven_attachment_cancellation_keeps_the_bytes_charged_and_does_not_retry(self):
        f = self.fixture(province="heilongjiang")
        await f.prepare_file()
        send = f.session.send

        async def cancelled(method, params=None):
            if method == "Fetch.failRequest":
                network_id = params["requestId"].replace("fetch-", "net-", 1)
                f.session.emit("Network.loadingFailed", {"requestId": network_id, "canceled": True})
                raise RuntimeError("synthetic attachment cancellation")
            return await send(method, params)

        f.session.send = cancelled
        self.assertEqual(await f.file_tick(), .2)
        cancelled_attempt, = f.attempt_rows()
        self.assertEqual((cancelled_attempt["outcome"], cancelled_attempt["reason"], cancelled_attempt["bytes_used"]),
                         ("failed", GUARD_REQUEST_GONE, len(f.body)))
        self.assertFalse(f.engine.state.blocked())
        self.assertEqual(f.refs()["isolated"], 1)
        self.assertTrue(f.gate.awaiting_target_reopen)

        f.session.send = send
        self.assertEqual(await f.file_tick(), .2)
        self.assertEqual(f.refs()["linked"], 1)
        self.assertEqual(len(f.forwarded), 2)
        self.assertIsNone(await f.file_tick())

    async def test_spec_default_values_round_trip_and_approval_cannot_be_rebound(self):
        f = self.fixture()
        await f.prepare_file()
        rule = f.spec.directory_file
        self.assertEqual(files.limits(rule), files.DEFAULTS)
        self.assertEqual(DatasetSpec.load(f.spec.path).directory_file, rule)
        files.targets(f.engine, f.spec)
        rule["batch"]["max_requests"] = 11
        with self.assertRaisesRegex(ValueError, "approval_already_bound"):
            files.targets(f.engine, f.spec)
        bad = deepcopy(f.spec)
        bad.directory_file["route"]["query"].pop("fileId")
        with self.assertRaises(SpecError):
            bad.check()
        bad = deepcopy(f.spec)
        bad.directory_file["batch"]["max_references"] = 1
        with self.assertRaises(SpecError):
            bad.check()

    @unittest.skipUnless(shutil.which("node"), "offline DOM fixture requires Node")
    async def test_native_dom_click_revalidates_parent_reference_route_and_frame(self):
        f = self.fixture()
        await f.prepare_file()
        await f.file_tick()
        fixture = Path(__file__).with_name("directory_file_dom.cjs")
        proc = subprocess.run(["node", str(fixture)], input=json.dumps({"script": browser.CLICK, "args": f.click_args}),
                              text=True, capture_output=True, timeout=5)
        self.assertEqual(proc.returncode, 0, proc.stderr)
