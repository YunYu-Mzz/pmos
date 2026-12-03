"""Formal directory request and response ownership with synthetic browser routes."""
import asyncio
from base64 import b64decode
from contextlib import closing, nullcontext
from dataclasses import replace
from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import time
from types import SimpleNamespace
from unittest import skipUnless
from unittest.mock import AsyncMock, patch

from observation_helpers import Request, Response, Route
from pmos import paging, production_directory_recollect as recollect, production_ownership as ownership
from pmos import production_quarantine as quarantine
from pmos.adapters import liaoning
from pmos.archive import Archive
from pmos.browser.disclosure_navigation import HOME_PATHS, HOME_VIEW, WRONG_VIEW, DisclosureLeaf
from pmos.browser.pinned_page_trace import PinnedPageTrace
from pmos.browser.production_component import PINNED_CALL, ProductionComponent
from pmos.browser.sampling import GUARD_FAILED, guard_browser
from pmos.contracts import canonical
from pmos.engine import task_identity
from pmos.faults import Fault
from pmos.ledger import Ledger
from pmos.production import DIRECTORY_PAGE_UNPROVEN, ProductionEngine, ProductionGate, ProductionTransport, accept
from pmos.production_accounting import ProductionLog
from pmos.province_registry import QUERY_HOOK_UNAVAILABLE, REQUEST_OUTSIDE_SCOPE, registration
from pmos.sampling_decoders import load_decoder
from sampling_helpers import DECODER
from test_production_query_hook import QueryHookFixture, encrypted
from test_production_review import APPROVAL, DIRECTORY_CONFIG, ReviewFixture, tree_sha


SHARED = "/px-settlement-infpubquery/ipDisclosureApply/getData"
DEDICATED = SHARED + "Jykstzgk"


def model_digest(dataset):
    return ownership.sha(canonical({"menuCode": dataset}))


def payload(dataset, *, total=1, page=1, rows=1, field="menuCode", envelope=False):
    return {"status": 0, "data": {"current": page, "total": total,
            "records": [{"value": index, field: dataset} for index in range(rows)],
            **({"column": dataset} if envelope else {})}}


class OwnershipTests(QueryHookFixture):
    def fixture(self, dataset="HL081", *, path=SHARED, response=True, envelope=False):
        fixture = ReviewFixture(self, directory=True, dataset=dataset, target_path=path, query_hook=path == SHARED)
        self.declare(fixture, response=response, envelope=envelope)
        return fixture

    def declare(self, fixture, *, response=True, envelope=False):
        dataset = fixture.dataset
        column_sha = ownership.sha(canonical(dataset))
        if fixture.path == SHARED:
            rule = {"query_model_sha256": model_digest(dataset), "configuration_path": DIRECTORY_CONFIG}
            column = "menuCode"
        else:
            rule = {"request_field": "data.menuId", "request_sha256": column_sha}
            column = "infoCode"
        if response:
            rule["response"] = {"row_field": column, "column_sha256": column_sha}
            if envelope:
                rule["response"]["envelope_field"] = "data.column"
        fixture.spec.source["decoder_contract"]["directory_ownership"] = rule
        fixture.spec.save()

    async def bind_shared(self, fixture, *, run="ownership-fixture"):
        engine, gate, behavior = await self.bind_hook(fixture, run=run)
        gate.navigation_registration = replace(gate.navigation_registration, production_target_start_timeout_seconds=.03)
        return engine, gate, behavior

    def snapshot(self, behavior, dataset):
        audit = behavior.last_prepare["pmosQueryAudit"]
        return {"mount": behavior.view, "generation": audit["ownership"]["generation"],
                "model_sha256": model_digest(dataset)}

    def wire_snapshot(self, fixture, behavior, body, dataset=None):
        url = fixture.province.origin + fixture.path
        return {**self.snapshot(behavior, dataset or fixture.dataset),
                "body_sha256": ownership.sha(Request(url, body=body).post_data.encode()),
                "configuration_body_sha256": ownership.sha(b""),
                "url_sha256": ownership.sha(url.encode())}

    async def shared_query(self, fixture, behavior, answer, body=None):
        body = body or encrypted("this native serialization")
        self.assertIs(await behavior.hook("ownership_begin", self.snapshot(behavior, fixture.dataset)), True)
        await behavior.wire(DIRECTORY_CONFIG)
        self.assertIs(await behavior.hook("ownership_request", self.wire_snapshot(fixture, behavior, body)), True)
        route = await behavior.wire(fixture.path, body=body, payload=answer)
        self.assertEqual(route.continue_calls, 1)

    async def test_hl082_does_not_pick_the_old_request_while_config_is_inflight(self):
        fixture = self.fixture("HL082")
        engine, gate, behavior = await self.bind_shared(fixture)

        async def call():
            self.assertIsNone(await behavior.mark())  # The old hook cannot arm this query.
            self.assertIsNone(await behavior.hook("ownership_begin", self.snapshot(behavior, "HL081")))
            self.assertIs(await behavior.hook("ownership_begin", self.snapshot(behavior, "HL082")), True)
            answer = Response(hold=True)
            answer.headers = {"content-type": "application/json"}
            config = Request(fixture.province.origin + DIRECTORY_CONFIG, response=answer)
            config.frame = gate.page
            config_route = Route(config)
            waiting = asyncio.create_task(gate.handle(config_route))
            await config_route.continued.wait()
            late = encrypted("previous directory serialization")
            self.assertIsNone(await behavior.hook("ownership_request", self.wire_snapshot(fixture, behavior, late)))
            wrong = await behavior.wire(fixture.path, body=late, payload=payload("HL081"))
            self.assertEqual((wrong.continue_calls, wrong.abort_calls, gate.target), (0, 1, None))
            answer.ended.set()
            await waiting
            own = encrypted("current directory serialization")
            proof = self.wire_snapshot(fixture, behavior, own)
            self.assertIsNone(await behavior.hook("ownership_request", {**proof, "generation": "old"}))
            self.assertIsNone(await behavior.hook("ownership_request", {**proof, "model_sha256": model_digest("HL081")}))
            self.assertIsNone(await behavior.hook("ownership_request", {**proof, "configuration_body_sha256": "b" * 64}))
            self.assertIs(await behavior.hook("ownership_request", proof), True)
            kept = await behavior.wire(fixture.path, body=own, payload=payload("HL082"))
            self.assertEqual(kept.continue_calls, 1)

        behavior.component_wire = call
        async with gate:
            await engine.tick()
        self.assertEqual(engine.ledger.task(fixture.dataset, fixture.period)["status"], "saved")
        sent, = self.evidence(fixture, "production_directory_request_bound")
        self.assertEqual((sent["configuration_sequence"], sent["sequence"]), (1, 3))
        old, = self.evidence(fixture, "production_dataset_request_rejected")
        self.assertEqual((old["sequence"], old["reason"], old["target_selected"]),
                         (2, "production_directory_configuration_pending", False))

    async def test_different_encrypted_body_is_outside_scope_even_before_charging_selected(self):
        fixture = self.fixture("HL082")
        engine, gate, behavior = await self.bind_shared(fixture)

        async def call():
            self.assertIs(await behavior.hook("ownership_begin", self.snapshot(behavior, fixture.dataset)), True)
            await behavior.wire(DIRECTORY_CONFIG)
            body = encrypted("current native call")
            self.assertIs(await behavior.hook("ownership_request", self.wire_snapshot(fixture, behavior, body)), True)
            async with gate._serial:
                selected = asyncio.create_task(behavior.wire(fixture.path, body=body))
                await asyncio.sleep(0)
                self.assertIsNotNone(gate.target)
                duplicate = await behavior.wire(fixture.path, body=encrypted("other bytes"))
                self.assertEqual((duplicate.continue_calls, duplicate.abort_calls), (0, 1))
            self.assertEqual((await selected).abort_calls, 1)

        behavior.component_wire = call
        async with gate:
            await engine.tick()
        attempt = engine.ledger.last_attempt("collect")
        self.assertEqual((attempt["outcome"], attempt["reason"]), ("not_sent", REQUEST_OUTSIDE_SCOPE))
        self.assertFalse(engine.ledger.consumed_identity(fixture.identity.key))
        self.assertEqual(behavior.sent, [DIRECTORY_CONFIG])
        self.assertIsNone(fixture.state.blocked())

    async def test_old_page_pairing_cannot_dispatch_shared_path(self):
        fixture = ReviewFixture(self, directory=True, dataset="HL081", target_path=SHARED)
        engine, gate, behavior = await self.bind(fixture)
        async with gate:
            await engine.tick()
        self.assertEqual(behavior.sent, [])
        self.assertIsNone(engine.ledger.last_attempt("collect"))
        self.assertEqual(fixture.state.read("dataset_holds")["HL081"]["reason"], "unsent:" + QUERY_HOOK_UNAVAILABLE)

    async def test_hl081_and_hl236_settle_with_their_own_evidence(self):
        for dataset, path in (("HL081", SHARED), ("HL236", DEDICATED)):
            with self.subTest(dataset=dataset), closing(self.fixture(dataset, path=path)) as fixture:
                if path == SHARED:
                    engine, gate, behavior = await self.bind_shared(fixture)
                    behavior.component_wire = lambda: self.shared_query(fixture, behavior, payload(dataset))
                else:
                    engine, gate, behavior = await self.bind(fixture, navigation_probe=False)
                    behavior.error = None
                    behavior.component_wire = lambda: behavior.wire(path, body={"data": {"menuId": dataset}},
                                                                    payload=payload(dataset, field="infoCode"))
                async with gate:
                    await engine.tick()
                row = engine.ledger.task(dataset, fixture.period)
                self.assertEqual(row["status"], "saved")
                attempt = engine.ledger.last_attempt("collect")
                self.assertTrue(ownership.witnessed(engine.ledger, attempt["id"], row["artifact_sha256"]))
                self.assertEqual(engine.quarantine.records(), [])
                engine.release()

    async def test_same_fields_wrong_column_and_unproved_empty_stay_quarantined(self):
        for answer, reason in ((payload("HL081"), "response_column_mismatch"),
                               (payload("HL082", total=0, rows=0), "response_column_unproven")):
            with self.subTest(reason=reason), closing(self.fixture("HL082")) as fixture:
                engine, gate, behavior = await self.bind_shared(fixture)
                behavior.component_wire = lambda: self.shared_query(fixture, behavior, answer)
                async with gate:
                    await engine.tick()
                attempt = engine.ledger.last_attempt("collect")
                self.assertEqual((attempt["outcome"], attempt["reason"]), ("failed", ownership.PENDING))
                self.assertEqual(engine.ledger.task(fixture.dataset, fixture.period)["status"], "pending")
                self.assertEqual(engine.archive.records(), [])
                kept, = engine.quarantine.records()
                self.assertEqual((kept["failure_stage"], kept["ownership_reason"]), ("ownership", reason))
                self.assertEqual(json.loads((engine.quarantine.root / kept["path"]).read_bytes()), answer)
                engine.release()

    async def test_empty_with_envelope_column_is_a_verified_empty(self):
        fixture = self.fixture("HL081", envelope=True)
        engine, gate, behavior = await self.bind_shared(fixture)
        answer = payload("HL081", total=0, rows=0, envelope=True)
        behavior.component_wire = lambda: self.shared_query(fixture, behavior, answer)
        async with gate:
            await engine.tick()
        self.assertEqual(engine.ledger.task("HL081", fixture.period)["status"], "empty")

    async def test_ownership_quarantines_share_the_hourly_province_limit(self):
        fixture = self.fixture("HL082")
        engine, gate, behavior = await self.bind_shared(fixture)
        behavior.component_wire = lambda: self.shared_query(fixture, behavior, payload("HL081"))
        async with gate:
            for number in range(1, 7):
                period = f"2026-11-{number:02d}"
                spec = fixture.spec
                request = paging.apply(spec.build(period), spec.request["pagination"], 1)
                with self.assertRaisesRegex(Fault, ownership.PENDING):
                    await engine.request("collect", request, spec.response, dataset=spec.id, period=period,
                                         scope="p0001", identity=engine.task_identity(spec, period, "", page=1))
                if number <= 5:
                    self.assertIsNone(fixture.state.blocked())
        self.assertEqual(len(engine.quarantine.records()), 6)
        self.assertEqual(fixture.state.blocked()["reason"], "production_decoder_quarantine_limit")

    async def isolate(self, fixture, answer):
        engine, gate, behavior = await self.bind_shared(fixture)
        behavior.component_wire = lambda: self.shared_query(fixture, behavior, answer)
        async with gate:
            await engine.tick()
        kept, = engine.quarantine.records()
        attempt = engine.ledger.last_attempt("collect")["id"]
        engine.release()
        return attempt, kept["sha256"]

    def review(self, fixture, attempt, digest, decision):
        with patch.object(quarantine, "load_decoder", return_value=DECODER):
            return fixture.invoke("review-directory-ownership", str(attempt), "--decision", decision,
                                  "--source-sha256", digest, "--approval", APPROVAL)

    async def test_review_requires_current_column_evidence_and_reject_keeps_original(self):
        fixture = self.fixture("HL082")
        attempt, digest = await self.isolate(fixture, payload("HL081"))
        self.assertIn("directory_ownership_review_required",
                      fixture.invoke("accept-quarantined", str(attempt), "--approval", APPROVAL)[2])
        self.assertIn(ownership.PENDING, self.review(fixture, attempt, digest, "accept")[2])
        self.assertIn("directory_ownership_original_sha_mismatch", self.review(fixture, attempt, "0" * 64, "reject")[2])
        code, out, error = self.review(fixture, attempt, digest, "reject")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(json.loads(out)["outcome"], "rejected")
        with closing(Ledger(fixture.database, read_only=True)) as ledger:
            self.assertEqual(ledger.task("HL082", fixture.period)["reason"], ownership.REJECTED)
            self.assertTrue(ledger.consumed_identity(fixture.identity.key))
        self.assertTrue((fixture.instance / "quarantine/manifest.jsonl").exists())
        self.assertEqual(fixture.state.read("dataset_holds"), {})
        self.assertIn("directory_ownership_already_reviewed", self.review(fixture, attempt, digest, "reject")[2])
        entry, = map(json.loads, (fixture.instance / "operations.jsonl").read_text().splitlines())
        self.assertEqual((entry["arguments"]["source_sha256"], entry["approval"]), (digest, APPROVAL))

    async def test_review_accepts_complete_original_after_province_confirms_its_column(self):
        fixture = self.fixture("HL081", response=False)
        attempt, digest = await self.isolate(fixture, payload("HL081"))
        self.declare(fixture)
        code, out, error = self.review(fixture, attempt, digest, "accept")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(json.loads(out)["outcome"], "saved")
        with closing(Ledger(fixture.database, read_only=True)) as ledger:
            self.assertEqual(ledger.task("HL081", fixture.period)["artifact_sha256"], digest)
            self.assertEqual(ledger.last_attempt("collect")["outcome"], "failed")
        self.assertEqual(fixture.state.read("dataset_holds"), {})

    async def test_review_accepts_first_page_and_resumes_without_reasking_it(self):
        fixture = self.fixture("HL081", response=False)
        attempt, digest = await self.isolate(fixture, payload("HL081", total=21, rows=20))
        self.declare(fixture)
        status, out, error = self.review(fixture, attempt, digest, "accept")
        self.assertEqual((status, error), (0, ""))
        self.assertEqual(json.loads(out)["outcome"], "accepted_page")
        fixture.clock += 1
        engine, gate, behavior = await self.bind_shared(fixture, run="ownership-review-resume")
        behavior.component_wire = lambda: self.shared_query(fixture, behavior, payload("HL081", total=21, page=2))
        async with gate:
            await engine.tick()
            self.assertEqual(behavior.sent, [])
            self.assertEqual(engine.ledger.task("HL081", fixture.period)["status"], "pending")
            await engine.tick()
        self.assertEqual(behavior.sent, [DIRECTORY_CONFIG, fixture.path])
        self.assertEqual(engine.ledger.task("HL081", fixture.period)["reason"], "pages=2,records=21")

    def test_province_scope_and_shared_fields_are_not_column_evidence(self):
        self.assertFalse(registration("jilin").production_directory_ownership)
        fixture = self.fixture("HL081")
        fixture.spec.source["decoder_contract"]["directory_ownership"]["response"]["row_field"] = "informationTypeId"
        with self.assertRaisesRegex(ValueError, "production_directory_ownership_contract_invalid"):
            ownership.rule(registration("heilongjiang"), {"HL081": fixture.spec}, fixture.spec)


class ResponsePinnedTests(QueryHookFixture):
    def fixture(self, dataset="HL082", *, live_column=False, **kwargs):
        fixture = ReviewFixture(self, directory=True, dataset=dataset, target_path=SHARED, query_hook=True, **kwargs)
        self.declare(fixture, live_column=live_column)
        return fixture

    def declare(self, fixture, source=None, config_menu=None, *, live_column=False):
        contract = fixture.spec.source["decoder_contract"]
        contract.update({"rows_path": fixture.spec.request["pagination"]["records"].split("."),
                         "field_sets": [["informationId", "value"]],
                         "directory_ownership": {
            "mode": "response_pinned", "configuration_path": DIRECTORY_CONFIG,
            "query_model_sha256": self.model_digest(fixture.dataset),
            "response": {"row_field": "informationId", "column_sha256": self.column_digest(fixture.dataset)},
            **({"column_source": source} if source else {}),
            **({"configuration_menu_field": config_menu} if config_menu else {}),
            **({"configuration_column": {"array_path": "data", "field": "guid"}} if live_column else {}),
        }})
        fixture.spec.save()

    @staticmethod
    def model_digest(dataset):
        return ownership.sha(canonical({"menuId": dataset}))

    @staticmethod
    def column_digest(dataset):
        return ownership.sha(canonical("column-" + dataset))

    @staticmethod
    def answer(dataset="HL082", **kwargs):
        return payload("column-" + dataset, field="informationId", **kwargs)

    async def bind_pinned(self, fixture, *, run="pinned-fixture"):
        engine, gate, behavior = await self.bind_hook(fixture, run=run)
        gate.navigation_registration = replace(gate.navigation_registration, production_target_start_timeout_seconds=.05)
        # Stand in for the native navigation; it obtains each page's config
        # during the selected leaf, after an entry reload if already there.
        gate.page.reload = AsyncMock()
        behavior.leaf_wire = lambda: behavior.wire(DIRECTORY_CONFIG)
        gate.trace_pinned_page = AsyncMock()

        async def traced_wire(*, body=None, marked=True, **kwargs):
            body = body or encrypted("fixture native query")
            if gate._pinned.expected_pager is not None:
                frame = gate._query_mount.frame
                if gate._pinned.page_trace is None:
                    gate._pinned.page_trace = PinnedPageTrace(gate.page, frame, gate.origin + SHARED, "POST", gate._query_token)
                    gate._pinned.page_trace.frame_id = "fixture-frame"
                trace = gate._pinned.page_trace
                trace.observe({"frameId": trace.frame_id, "type": "XHR",
                               "request": {"method": "POST", "url": gate.origin + SHARED,
                                           "postData": json.dumps(body, ensure_ascii=False)},
                               "initiator": {"type": "script", "stack": {"callFrames": [
                                   {"functionName": trace.marker if marked else "oldPageRefresh"}]}}})
            return await behavior.wire(SHARED, body=body, **kwargs)

        behavior.traced_wire = traced_wire
        return engine, gate, behavior

    def model(self, behavior, dataset="HL082"):
        audit = behavior.last_prepare["pmosQueryAudit"]
        return {"mount": behavior.view, "generation": audit["ownership"]["generation"],
                "model_sha256": self.model_digest(dataset)}

    async def arm(self, behavior, dataset="HL082"):
        model = self.model(behavior, dataset)
        config = await behavior.hook("ownership_configuration", model)
        _, page, size = behavior.last_request["args"]
        if page > 1:
            model["pager"] = {"page": page, "size": size}
        return await behavior.hook("ownership_begin", {**model, "configuration_sequence": config})

    async def bind_live_column(self, fixture, **kwargs):
        engine, gate, behavior = await self.bind_pinned(fixture, **kwargs)
        behavior.leaf_wire = lambda: self.configuration(behavior, ["column-" + fixture.dataset])
        return engine, gate, behavior

    @staticmethod
    async def configuration(behavior, values, *, status=200, business=0, frame=None):
        data = [{"guid": value} for value in values]
        return await behavior.wire(DIRECTORY_CONFIG, status=status, frame=frame,
                                   payload={"data": data, "message": "fixture", "status": business})

    async def query_if_proved(self, behavior, *, total=1, rows=1, dataset="HL082"):
        if await self.arm(behavior) is not True:
            raise RuntimeError(QUERY_HOOK_UNAVAILABLE)  # The same refusal as the pre-click browser hook.
        page = behavior.last_request["args"][1]
        return await behavior.traced_wire(payload=self.answer(dataset, total=total, rows=rows, page=page))

    def assert_pending_without_target(self, fixture, engine):
        attempt = engine.ledger.last_attempt("collect")
        self.assertEqual((attempt["outcome"], attempt["reason"]), ("not_sent", ownership.PENDING))
        self.assertFalse(engine.ledger.consumed(fixture.dataset, fixture.period, attempt["scope"]))
        self.assertEqual(engine.quarantine.records(), [])
        self.assertFalse(engine.responses.records())
        self.assertIsNone(fixture.state.blocked())

    async def test_live_configuration_one_match_saves_and_retains_wire_bytes(self):
        cases = (("HL082", ["column-HL082"], 0), ("HL284", ["other", "column-HL284"], 1))
        for dataset, values, match_index in cases:
            with self.subTest(dataset=dataset), closing(self.fixture(dataset, live_column=True)) as fixture:
                engine, gate, behavior = await self.bind_live_column(fixture)
                behavior.leaf_wire = lambda: self.configuration(behavior, values)

                async def query():
                    self.assertIsNone(await self.arm(behavior, "HL081"))  # Old menu model cannot arm.
                    self.assertIs(await self.arm(behavior, dataset), True)
                    await behavior.wire(SHARED, payload=self.answer(dataset))

                behavior.component_wire = query
                async with gate:
                    await engine.tick()
                task = engine.ledger.task(dataset, fixture.period)
                self.assertEqual(task["status"], "saved")
                attempt = engine.ledger.last_attempt("collect")["id"]
                proof = ownership.wire_proof(engine.ledger, attempt, task["artifact_sha256"])
                raw = json.dumps({"data": [{"guid": value} for value in values], "message": "fixture", "status": 0}).encode()
                digest = ownership.sha(raw)
                self.assertEqual((fixture.instance / "evidence" / ownership.CONFIGURATION_EVIDENCE / digest).read_bytes(), raw)
                navigation, = (event for event in self.evidence(fixture, "production_navigation_intent")
                               if event["stage"] == "leaf")
                self.assertEqual((proof["configuration_attempt_id"], proof["configuration_run"],
                                  proof["configuration_sequence"], proof["request_sequence"],
                                  proof["configuration_response_sha256"], proof["configuration_match_index"],
                                  proof["configuration_navigation"], proof["response_column_sha256"]),
                                 (attempt, gate.log.run, 1, 2, digest, match_index,
                                  navigation["configuration_navigation"], self.column_digest(dataset)))
                self.assertEqual(behavior.sent, [DIRECTORY_CONFIG, SHARED])
                engine.release()

    async def test_live_configuration_rejects_empty_wrong_duplicate_and_non_success(self):
        for values, status, business in (([], 200, 0), (["column-HL081"], 200, 0),
                                         (["wrong", "also wrong"], 200, 0),
                                         (["column-HL082", "column-HL082"], 200, 0),
                                         (["column-HL082"], 201, 0), (["column-HL082"], 200, 500)):
            with self.subTest(values=values, status=status, business=business), closing(self.fixture(live_column=True)) as fixture:
                engine, gate, behavior = await self.bind_live_column(fixture)
                behavior.leaf_wire = lambda: self.configuration(behavior, values, status=status, business=business)
                behavior.component_wire = lambda: self.query_if_proved(behavior)
                async with gate:
                    await engine.tick()
                self.assert_pending_without_target(fixture, engine)
                self.assertEqual(behavior.sent, [DIRECTORY_CONFIG])
                self.assertEqual(engine.ledger.attempts_since_handoff(), 1)
                engine.release()

    async def test_live_configuration_still_obeys_http_and_business_protection(self):
        for status, business in ((401, 0), (403, 0), (412, 0), (429, 0), (200, 10003), (200, 40302)):
            with self.subTest(status=status, business=business), closing(self.fixture(live_column=True)) as fixture:
                engine, gate, behavior = await self.bind_live_column(fixture)
                behavior.leaf_wire = lambda: self.configuration(behavior, ["column-HL082"], status=status, business=business)
                behavior.component_wire = lambda: self.query_if_proved(behavior)
                async with gate:
                    await engine.tick()
                reason = (f"observation_http_{status}" if status != 200 else "observation_business_unauthenticated"
                          if business == 10003 else "observation_business_denied")
                self.assertEqual(fixture.state.blocked()["reason"], reason)
                self.assertEqual(behavior.sent, [DIRECTORY_CONFIG])
                engine.release()

    async def test_live_configuration_rejects_old_navigation_other_frame_and_unsettled_replacement(self):
        for case in ("previous leaf", "same route but another frame", "unsettled replacement"):
            with self.subTest(case=case), closing(self.fixture(live_column=True)) as fixture:
                engine, gate, behavior = await self.bind_live_column(fixture)
                if case == "previous leaf":
                    native = engine.transport.native
                    select = native.select_frame

                    async def navigate_again(request):
                        frame = await select(request)
                        async with gate.navigation("leaf", request):
                            pass  # Another navigation, same frame and mount, no fresh config.
                        gate.query_report_ready(frame, request, behavior.epoch, behavior.view, {"page": 1, "size": 20})
                        return frame

                    native.select_frame = navigate_again
                elif case == "same route but another frame":
                    other = type("Frame", (), {"page": gate.page, "url": gate.page.url})()
                    behavior.leaf_wire = lambda: self.configuration(behavior, ["column-HL082"], frame=other)

                async def query():
                    if case == "unsettled replacement":
                        answer = Response(payload={"status": 0, "data": [{"guid": "column-HL082"}]}, hold=True)
                        answer.headers = {"content-type": "application/json"}
                        config = Request(fixture.province.origin + DIRECTORY_CONFIG, response=answer)
                        config.frame = gate.page
                        route = Route(config)
                        waiting = asyncio.create_task(gate.handle(route))
                        await route.continued.wait()
                        try:
                            self.assertIsNone(await self.arm(behavior))
                        finally:
                            answer.ended.set()
                            await waiting
                        # A later settlement cannot authorize the earlier rejected call.
                        raise RuntimeError(QUERY_HOOK_UNAVAILABLE)
                    await self.query_if_proved(behavior)

                behavior.component_wire = query
                async with gate:
                    await engine.tick()
                self.assert_pending_without_target(fixture, engine)
                self.assertNotIn(SHARED, behavior.sent)
                engine.release()

    async def test_live_configuration_replaced_before_waiting_target_can_send(self):
        fixture = self.fixture(live_column=True)
        engine, gate, behavior = await self.bind_live_column(fixture)

        async def query():
            self.assertIs(await self.arm(behavior), True)
            async with gate._serial:
                target = asyncio.create_task(behavior.wire(SHARED, payload=self.answer()))
                await asyncio.sleep(0)
                self.assertIsNotNone(gate.target)
                refresh = asyncio.create_task(self.configuration(behavior, ["column-HL081"]))
                await asyncio.sleep(0)
            self.assertEqual((await target).abort_calls, 1)
            await refresh

        behavior.component_wire = query
        async with gate:
            await engine.tick()
        self.assert_pending_without_target(fixture, engine)
        self.assertEqual(behavior.sent, [DIRECTORY_CONFIG])

    async def test_live_configuration_lost_after_dispatch_preserves_and_quarantines_the_target(self):
        for case in ("frame changes", "another config starts", "config arrives after target's HTTP completion"):
            with self.subTest(case=case), closing(self.fixture(live_column=True)) as fixture:
                engine, gate, behavior = await self.bind_live_column(fixture)
                answer = self.answer()

                async def query():
                    self.assertIs(await self.arm(behavior), True)
                    response = Response(payload=answer, hold=True)
                    response.headers = {"content-type": "application/json"}
                    actual = Request(fixture.province.origin + SHARED, response=response)
                    actual.frame = gate.page
                    route = Route(actual, before=lambda: behavior.sent.append(SHARED))
                    task = asyncio.create_task(gate.handle(route))
                    await route.continued.wait()
                    if case == "frame changes":
                        gate._invalidate_query_frame(gate.page)
                    elif case == "another config starts":
                        asyncio.create_task(self.configuration(behavior, ["column-HL082"]))
                        await asyncio.sleep(0)
                    response.ended.set()
                    await task

                alarm = None
                if case == "config arrives after target's HTTP completion":
                    # Simulate a configuration request observed while the post-call
                    # page alarm is reading the current browser state.
                    async def alarm(page, province, active_gate):
                        if active_gate.reply is not None:
                            await self.configuration(behavior, ["column-HL081"])

                behavior.component_wire = query
                with patch("pmos.production._alarm", side_effect=alarm) if alarm else nullcontext():
                    async with gate:
                        await engine.tick()
                attempt = engine.ledger.last_attempt("collect")
                self.assertEqual((attempt["outcome"], attempt["reason"]), ("failed", ownership.PENDING))
                record, = engine.quarantine.records()
                self.assertEqual(record["ownership_reason"], "configuration_chain_unproven")
                self.assertEqual(json.loads((engine.quarantine.root / record["path"]).read_bytes()), answer)
                self.assertIsNone(ownership.wire_proof(engine.ledger, attempt["id"], record["sha256"]))
                self.assertTrue(engine.ledger.consumed_identity(fixture.identity.key))
                self.assertEqual(engine.archive.records(), [])
                engine.release()

    async def test_live_configuration_cannot_save_another_columns_rows(self):
        fixture = self.fixture(live_column=True)
        engine, gate, behavior = await self.bind_live_column(fixture)
        behavior.component_wire = lambda: self.query_if_proved(behavior, total=27, rows=20, dataset="HL081")
        async with gate:
            await engine.tick()
        attempt = engine.ledger.last_attempt("collect")
        record, = engine.quarantine.records()
        self.assertEqual((attempt["reason"], record["ownership_reason"]), (ownership.PENDING, "response_column_mismatch"))
        self.assertEqual(engine.ledger.db.execute("SELECT attempt_id FROM production_decoder_quarantines").fetchone()[0], attempt["id"])
        self.assertEqual(behavior.sent, [DIRECTORY_CONFIG, SHARED])

    async def test_live_configuration_pagination_rechecks_mount_model_and_rows(self):
        for case in ("same mount", "second page wrong model", "second page wrong rows", "changed mount", "new navigation",
                     "new config between pages", "new config on page 2", "wrong config on page 2", "unrelated operation"):
            with self.subTest(case=case), closing(self.fixture(live_column=True)) as fixture:
                engine, gate, behavior = await self.bind_live_column(fixture)

                async def query():
                    page = behavior.last_request["args"][1]
                    if page == 2 and case == "second page wrong model":
                        self.assertIsNone(await self.arm(behavior, "HL081"))
                        raise RuntimeError(QUERY_HOOK_UNAVAILABLE)
                    if page == 2 and case in ("new config on page 2", "wrong config on page 2"):
                        await self.configuration(behavior, ["column-HL082" if case.startswith("new") else "column-HL081"])
                    return await self.query_if_proved(behavior, total=21, rows=20 if page == 1 else 1,
                                                      dataset="HL081" if page == 2 and case == "second page wrong rows" else "HL082")

                behavior.component_wire = query
                async with gate:
                    await engine.tick()
                    self.assertEqual(engine.ledger.task(fixture.dataset, fixture.period)["status"], "pending")
                    first = engine.ledger.last_attempt("collect")["id"]
                    if case == "changed mount":
                        behavior.view = "new-view"
                    if case == "unrelated operation":
                        gate.begin_operation()
                    if case == "new config between pages":
                        route = await self.configuration(behavior, ["column-HL082"])
                        self.assertEqual(route.abort_calls, 1)
                    behavior.keep_mounted = case != "new navigation"
                    behavior.leaf_wire = None
                    await engine.tick()
                if case in ("same mount", "new config on page 2"):
                    second = engine.ledger.last_attempt("collect")["id"]
                    result = engine.ledger.task(fixture.dataset, fixture.period)
                    self.assertEqual((result["status"], result["reason"]), ("saved", "pages=2,records=21"))
                    selected = self.evidence(fixture, "production_directory_target_selected")
                    self.assertEqual(len(selected), 2)
                    self.assertEqual(selected[0]["configuration_navigation"], selected[1]["configuration_navigation"])
                    self.assertEqual(selected[0]["mount_generation"], selected[1]["mount_generation"])
                    if case == "same mount":
                        self.assertEqual([(e["configuration_attempt_id"], e["configuration_sequence"]) for e in selected],
                                         [(first, 1), (first, 1)])
                        self.assertEqual(behavior.sent, [DIRECTORY_CONFIG, SHARED, SHARED])
                    else:
                        self.assertEqual([(e["configuration_attempt_id"], e["configuration_sequence"]) for e in selected],
                                         [(first, 1), (second, 3)])
                        self.assertEqual(behavior.sent, [DIRECTORY_CONFIG, SHARED, DIRECTORY_CONFIG, SHARED])
                elif case == "second page wrong rows":
                    self.assertEqual(engine.ledger.last_attempt("collect")["reason"], ownership.PENDING)
                    record, = engine.quarantine.records()
                    self.assertEqual(record["ownership_reason"], "response_column_mismatch")
                else:
                    attempt = engine.ledger.last_attempt("collect")
                    self.assertEqual((attempt["outcome"], attempt["reason"]), ("not_sent", ownership.PENDING))
                    self.assertEqual(behavior.sent.count(SHARED), 1)
                    self.assertEqual(engine.quarantine.records(), [])
                engine.release()

    async def test_continuation_requires_the_page_proof_and_blocks_homepage_before_flip(self):
        fixture = self.fixture("HL088", live_column=True)
        engine, gate, behavior = await self.bind_live_column(fixture)

        async def query():
            page = behavior.last_request["args"][1]
            if page == 2:
                self.assertEqual(behavior.last_prepare["pinnedPager"], {"page": 2, "size": 20})
                model = self.model(behavior, fixture.dataset)
                sequence = await behavior.hook("ownership_configuration", model)
                proof = {**model, "configuration_sequence": sequence}
                for pager in (None, {"page": 1, "size": 20}, {"page": 2, "size": 10}, {"page": 2.0, "size": 20}):
                    self.assertIsNone(await behavior.hook("ownership_begin", {**proof, "pager": pager}))
                refresh = await behavior.wire(SHARED, body=encrypted("page one refresh"),
                                              payload=self.answer(fixture.dataset, page=1, total=21, rows=20))
                self.assertEqual((refresh.continue_calls, refresh.abort_calls, gate.target), (0, 1, None))
            self.assertIs(await self.arm(behavior, fixture.dataset), True)
            if page == 2:
                refresh = await behavior.traced_wire(marked=False, body=encrypted("page one refresh after arm"),
                                                     payload=self.answer(fixture.dataset, page=1, total=21, rows=20))
                self.assertEqual((refresh.continue_calls, refresh.abort_calls, gate.target), (0, 1, None))
            flip = await behavior.traced_wire(body=encrypted(f"native action for page {page}"),
                                       payload=self.answer(fixture.dataset, page=page, total=21, rows=20 if page == 1 else 1))
            self.assertEqual(flip.continue_calls, 1)

        behavior.component_wire = query
        async with gate:
            await engine.tick()
            await engine.tick()
        self.assertEqual(behavior.sent, [DIRECTORY_CONFIG, SHARED, DIRECTORY_CONFIG, SHARED])
        row = engine.ledger.task(fixture.dataset, fixture.period)
        self.assertEqual((row["status"], row["reason"]), ("saved", "pages=2,records=21"))
        _, selected = self.evidence(fixture, "production_directory_target_selected")
        early, late = self.evidence(fixture, "production_dataset_request_rejected")
        for event, reason in ((early, "production_initial_default_not_sent"), (late, DIRECTORY_PAGE_UNPROVEN)):
            self.assertEqual((event["reason"], event["target_selected"]), (reason, False))
            wire = engine.ledger.db.execute("SELECT charged,outcome FROM production_requests WHERE run=? AND sequence=?",
                                            (gate.log.run, event["sequence"])).fetchone()
            self.assertEqual(tuple(wire), (0, "not_sent"))
            self.assertLess(event["sequence"], selected["sequence"])
        self.assertEqual(selected["query_pager"], {"page": 2, "size": 20})

    async def test_continuation_response_reporting_page_one_is_quarantined(self):
        fixture = self.fixture("HL088", live_column=True)
        # Use a pageNum-checking decoder in the public tree, too.
        fixture.spec.source["decoder_contract"].update(shape="records", rows_path=["data", "list"],
                                                       pagination_path=["data"], page_size=20)
        fixture.spec.request["pagination"]["records"] = "data.list"
        fixture.spec.save()
        engine, gate, behavior = await self.bind_live_column(fixture)
        engine.decoder = liaoning
        first_page = self.answer(fixture.dataset, page=1, total=42, rows=20)
        first_page["data"].update(pageNum=1, pageSize=20)
        first_page["data"]["list"] = first_page["data"].pop("records")

        async def query():
            self.assertIs(await self.arm(behavior, fixture.dataset), True)
            await behavior.traced_wire(payload=first_page)

        behavior.component_wire = query
        async with gate:
            await engine.tick()
            await engine.tick()
        attempt = engine.ledger.last_attempt("collect")
        self.assertEqual((attempt["scope"], attempt["outcome"], attempt["reason"]), ("p0002", "failed", ownership.PENDING))
        self.assertTrue(engine.ledger.consumed(fixture.dataset, fixture.period, "p0002"))
        archived, = engine.archive.records()
        isolated, = engine.quarantine.records()
        self.assertEqual(isolated["decoder_reason"], "liaoning_response_page_changed")
        self.assertEqual(archived["sha256"], isolated["sha256"])
        self.assertEqual(engine.ledger.task(fixture.dataset, fixture.period)["status"], "pending")

    async def test_continuation_cannot_use_a_page_trace_with_ambiguous_wire_bytes(self):
        fixture = self.fixture("HL088", live_column=True)
        engine, gate, behavior = await self.bind_live_column(fixture)
        stale_body = encrypted("same opaque body, two native calls")

        async def query():
            self.assertIs(await self.arm(behavior, fixture.dataset), True)
            if behavior.last_request["args"][1] == 1:
                return await behavior.wire(SHARED, payload=self.answer(fixture.dataset, total=21, rows=20))
            for marked in (False, True):
                route = await behavior.traced_wire(marked=marked, body=stale_body,
                                                   payload=self.answer(fixture.dataset, page=1, total=21, rows=20))
                self.assertEqual((route.continue_calls, route.abort_calls), (0, 1))

        behavior.component_wire = query
        async with gate:
            await engine.tick()
            await engine.tick()
        attempt = engine.ledger.last_attempt("collect")
        self.assertEqual((attempt["scope"], attempt["outcome"], attempt["reason"]), ("p0002", "not_sent", ownership.PENDING))
        self.assertFalse(engine.ledger.consumed(fixture.dataset, fixture.period, "p0002"))
        self.assertEqual(engine.quarantine.records(), [])
        self.assertIsNone(fixture.state.blocked())
        requests = engine.ledger.db.execute("SELECT charged,outcome,reason FROM production_requests WHERE attempt_id=? AND path=?",
                                           (attempt["id"], SHARED))
        self.assertEqual([tuple(row) for row in requests], [(0, "not_sent", DIRECTORY_PAGE_UNPROVEN)] * 2)

    def configure_recollection(self, fixture, *, missing_author=False):
        fixture.spec.source["decoder_contract"].update(shape="records", rows_path=["data", "list"],
            pagination_path=["data"], page_size=20,
            field_sets=[["guid", "informationId", "value", *(["author"] if missing_author else [])]])
        fixture.spec.request["pagination"]["records"] = "data.list"
        fixture.spec.save()

    def recollection_answer(self, dataset, page, *, total=42, first_id=None):
        count = min(20, total - (page - 1) * 20)
        answer = self.answer(dataset, page=page, total=total, rows=count)
        rows = answer["data"].pop("records")
        for index, row in enumerate(rows, (page - 1) * 20 if first_id is None else first_id):
            row["guid"] = f"fixture-row-{index}"
        answer["data"].update(pageNum=page, pageSize=20, list=rows)
        return answer

    async def bind_recollection(self, fixture, run, answer):
        fixture.clock += 1  # Advance past the previous worker's last response.
        engine, gate, behavior = await self.bind_live_column(fixture, run=run)
        engine.decoder = liaoning

        async def query():
            self.assertIs(await self.arm(behavior, fixture.dataset), True)
            page = behavior.last_request["args"][1]
            behavior.pages.append(page)
            await behavior.traced_wire(body=encrypted(f"native page {page}"), payload=answer(page))

        behavior.pages = []
        behavior.component_wire = query
        return engine, gate, behavior

    def reject_directory_page(self, fixture, attempt, digest):
        code, output, error = fixture.invoke("review-directory-ownership", str(attempt), "--decision", "reject",
                                             "--source-sha256", digest, "--approval", APPROVAL)
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(json.loads(output)["outcome"], "rejected")

    def authorize_recollection(self, fixture, attempt, digest, *, after_unsent=None, after_rejected=None):
        replacement = () if after_unsent is None else ("--after-unsent", str(after_unsent))
        if after_rejected is not None:
            replacement = ("--after-rejected", str(after_rejected[0]), "--rejected-sha256", after_rejected[1])
        return fixture.invoke("recollect-directory-page", str(attempt), "--source-sha256", digest,
                              "--approval", APPROVAL, *replacement)

    async def stage_rejected_page(self, fixture, *, page=2, reviewed_prefix=False, reject=True, first_response=None):
        self.configure_recollection(fixture, missing_author=reviewed_prefix)
        if reviewed_prefix:
            engine, gate, behavior = await self.bind_recollection(fixture, "prefix-first", lambda n:
                self.recollection_answer(fixture.dataset, n) if first_response is None else first_response)
            async with gate:
                await engine.tick()
            self.assertEqual(behavior.pages, [1])
            attempt = engine.ledger.last_attempt("collect")["id"]
            original, = engine.quarantine.records()
            engine.release()
            self.configure_recollection(fixture)
            code, output, error = self.review(fixture, attempt, original["sha256"])
            self.assertEqual((code, error), (0, ""))
            self.assertEqual(json.loads(output)["outcome"], "accepted_page")
        engine, gate, behavior = await self.bind_recollection(fixture, "prefix-rejected", lambda n:
            self.recollection_answer("HL081" if page == 1 else fixture.dataset, 1 if n == page else n))
        async with gate:
            for _ in range(page):
                await engine.tick()
        source = engine.ledger.last_attempt("collect")
        self.assertEqual((source["scope"], source["outcome"], source["reason"]), (f"p{page:04d}", "failed", ownership.PENDING))
        original = next(record for record in engine.quarantine.records() if record["scope"] == f"attempt_{source['id']}")
        engine.release()
        if reject:
            self.reject_directory_page(fixture, source["id"], original["sha256"])
        return source, original

    async def test_recollect_rejected_second_page_from_reviewed_first_page_without_resending_after_a_crash(self):
        fixture = self.fixture("HL088", live_column=True)
        source, original = await self.stage_rejected_page(fixture, reviewed_prefix=True)
        old_original = fixture.instance / "quarantine" / original["path"]
        raw = old_original.read_bytes()
        with closing(Ledger(fixture.database)) as ledger:
            old_requests = [tuple(row) for row in ledger.db.execute(
                "SELECT * FROM production_requests WHERE attempt_id=? ORDER BY run,sequence", (source["id"],))]
            old_budget = ledger.attempts_since_handoff()
        code, output, error = self.authorize_recollection(fixture, source["id"], original["sha256"])
        self.assertEqual((code, error), (0, ""))
        granted = json.loads(output)
        self.assertEqual((granted["outcome"], granted["dataset"], granted["page"], granted["source_attempt_id"]),
                         ("authorized", "HL088", 2, source["id"]))
        with closing(Ledger(fixture.database)) as ledger:
            self.assertEqual(ledger.attempts_since_handoff(), old_budget)
            self.assertEqual(ledger.task(fixture.dataset, fixture.period)["reason"], recollect.AUTHORIZED)
            for page in (1, 2, 3):
                identity = task_identity(fixture.province.id, fixture.identity.account_alias, fixture.spec,
                                         fixture.period, page=page)
                if page == 2:
                    self.assertTrue(ledger.consumed_identity(identity.key))
                    with self.assertRaisesRegex(ValueError, "business_identity_already_consumed"):
                        ledger.begin("collect", fixture.dataset, fixture.period, "p0002", identity=identity)
                else:
                    with self.assertRaisesRegex(ValueError, recollect.DENIED):
                        ledger.begin("collect", fixture.dataset, fixture.period, f"p{page:04d}", identity=identity,
                                     directory_page_recollection=source["id"])
        fixture.state.remove("page_cursor")  # Restart without an in-memory or on-disk cursor.
        engine, gate, behavior = await self.bind_recollection(fixture, "recollect-sent", lambda n:
            self.recollection_answer(fixture.dataset, n))
        async with gate:
            await engine.tick()
            self.assertEqual(behavior.sent, [])
            with patch.object(engine, "_store_collected", side_effect=OSError("synthetic archive interruption")):
                with self.assertRaisesRegex(OSError, "synthetic archive interruption"):
                    await engine.collect(fixture.spec, fixture.period)
        self.assertEqual(behavior.pages, [2])
        replacement = engine.ledger.last_attempt("collect")["id"]
        self.assertEqual(engine.ledger.task(fixture.dataset, fixture.period)["status"], "pending")
        engine.release()
        self.assertIn(recollect.DENIED,
                      self.authorize_recollection(fixture, source["id"], original["sha256"], after_unsent=replacement)[2])

        engine, gate, behavior = await self.bind_recollection(fixture, "recollect-restart", lambda n:
            self.recollection_answer(fixture.dataset, n))
        async with gate:
            await engine.tick()
            self.assertEqual(behavior.sent, [])
            self.assertEqual(engine.ledger.last_attempt("collect")["id"], replacement)
            await engine.tick()
        self.assertEqual(behavior.pages, [3])
        self.assertEqual(engine.ledger.task(fixture.dataset, fixture.period)["reason"], "pages=3,records=42")
        self.assertEqual([(row["page"], row["records"]) for row in engine.archive.records()], [(1, 20), (2, 20), (3, 2)])
        self.assertEqual(engine.archive.records()[0]["sha256"], original["sha256"])
        self.assertEqual(old_original.read_bytes(), raw)
        self.assertEqual(old_requests, [tuple(row) for row in engine.ledger.db.execute(
            "SELECT * FROM production_requests WHERE attempt_id=? ORDER BY run,sequence", (source["id"],))])
        self.assertEqual(dict(engine.ledger.db.execute("SELECT * FROM attempts WHERE id=?", (source["id"],)).fetchone()), dict(source))
        self.assertEqual(recollect.plans_for(engine.ledger, fixture.dataset, fixture.period, "")[2]["replacement_attempt_id"], replacement)
        self.assertIsNone(fixture.state.blocked())

    async def test_recollection_requires_a_reject_receipt_a_matching_target_and_intact_original(self):
        fixture = self.fixture(live_column=True)
        source, original = await self.stage_rejected_page(fixture, page=1, reject=False)
        attempt, digest = source["id"], original["sha256"]
        self.assertIn("directory_page_recollection_rejection_unverified", self.authorize_recollection(fixture, attempt, digest)[2])
        self.reject_directory_page(fixture, attempt, digest)
        with quarantine._stopped_worker(fixture.instance):
            self.assertIn("production_instance_worker_owned", self.authorize_recollection(fixture, attempt, digest)[2])
        self.assertIn("directory_page_recollection_rejection_unverified", self.authorize_recollection(fixture, attempt, "0" * 64)[2])
        old_original = fixture.instance / "quarantine" / original["path"]
        raw = old_original.read_bytes()
        old_original.write_bytes(b"0" * len(raw))
        self.assertIn("quarantined_original_hash_mismatch", self.authorize_recollection(fixture, attempt, digest)[2])
        old_original.write_bytes(raw)
        with closing(Ledger(fixture.database)) as ledger:
            ledger.db.execute("UPDATE production_requests SET charged=0 WHERE attempt_id=? AND path=?", (attempt, SHARED))
        self.assertIn("directory_page_recollection_target_unverified", self.authorize_recollection(fixture, attempt, digest)[2])
        with closing(Ledger(fixture.database)) as ledger:
            self.assertFalse(ledger._table_exists(recollect.TABLE))
            self.assertEqual(ledger.task(fixture.dataset, fixture.period)["reason"], ownership.REJECTED)

    async def fail_replacement_before_send(self, fixture, run):
        fixture.clock += 1
        engine, gate, behavior = await self.bind_live_column(fixture, run=run)
        engine.decoder = liaoning

        async def missing_pager():
            default = await behavior.wire(SHARED, body=encrypted("default homepage"))
            self.assertEqual((default.continue_calls, default.abort_calls), (0, 1))
            raise RuntimeError(QUERY_HOOK_UNAVAILABLE)

        behavior.component_wire = missing_pager
        async with gate:
            await engine.tick()
            await engine.tick()
        replacement = engine.ledger.last_attempt("collect")
        self.assertEqual((replacement["scope"], replacement["outcome"], replacement["reason"]),
                         ("p0002", "not_sent", ownership.PENDING))
        self.assertEqual(behavior.sent, [DIRECTORY_CONFIG])
        engine.release()
        return replacement["id"]

    async def test_reauthorize_current_unsent_replacement_twice_and_keep_its_receipts(self):
        fixture = self.fixture("HL088", live_column=True)
        source, original = await self.stage_rejected_page(fixture)
        attempt, digest = source["id"], original["sha256"]
        self.assertEqual(self.authorize_recollection(fixture, attempt, digest)[0], 0)
        replacements = []
        for number in range(1, recollect.MAX_REAUTHORIZATIONS + 2):
            replacement = await self.fail_replacement_before_send(fixture, f"recollection-unsent-{number}")
            replacements.append(replacement)
            with closing(Ledger(fixture.database)) as ledger:
                self.assertEqual(recollect.plans_for(ledger, fixture.dataset, fixture.period, "")[2]["replacement_attempt_id"],
                                 replacement)
                used = ledger.attempts_since_handoff()
            if number > recollect.MAX_REAUTHORIZATIONS:
                self.assertIn(recollect.REAUTHORIZATION_LIMIT,
                              self.authorize_recollection(fixture, attempt, digest, after_unsent=replacement)[2])
                break
            with quarantine._stopped_worker(fixture.instance):
                self.assertIn("production_instance_worker_owned",
                              self.authorize_recollection(fixture, attempt, digest, after_unsent=replacement)[2])
            code, output, error = self.authorize_recollection(fixture, attempt, digest, after_unsent=replacement)
            self.assertEqual((code, error), (0, ""))
            receipt = json.loads(output)["reauthorization"]
            self.assertEqual((receipt["unsent_attempt_id"], receipt["number"], receipt["reason"],
                              receipt["navigation_requests"], receipt["target_aborts"]),
                             (replacement, number, ownership.PENDING, 1, 1))
            self.assertIn(recollect.UNSENT_UNVERIFIED,
                          self.authorize_recollection(fixture, attempt, digest, after_unsent=replacement)[2])
            with closing(Ledger(fixture.database)) as ledger:
                self.assertEqual(used, ledger.attempts_since_handoff())
                self.assertIsNone(recollect.plans_for(ledger, fixture.dataset, fixture.period, "")[2]["replacement_attempt_id"])
            released = fixture.invoke("release-hold", fixture.dataset, "--reason", "unsent:" + ownership.PENDING,
                                      "--approval", APPROVAL)
            self.assertEqual((released[0], released[2]), (0, ""))

        with closing(Ledger(fixture.database)) as ledger:
            rows = ledger.db.execute(f"SELECT unsent_attempt_id,approval FROM {recollect.REAUTHORIZATIONS} ORDER BY number")
            self.assertEqual([tuple(row) for row in rows], [(key, APPROVAL) for key in replacements[:-1]])
            self.assertEqual(recollect.plans_for(ledger, fixture.dataset, fixture.period, "")[2]["replacement_attempt_id"],
                             replacements[-1])
        rows = list(map(json.loads, (fixture.instance / "operations.jsonl").read_text().splitlines()))
        self.assertEqual([row["arguments"]["after_unsent"] for row in rows if "after_unsent" in row["arguments"]],
                         replacements[:-1])

    async def test_reauthorization_refuses_pending_or_charged_target_even_if_attempt_says_unsent(self):
        fixture = self.fixture("HL088", live_column=True)
        source, original = await self.stage_rejected_page(fixture)
        attempt, digest = source["id"], original["sha256"]
        self.assertEqual(self.authorize_recollection(fixture, attempt, digest)[0], 0)
        replacement = await self.fail_replacement_before_send(fixture, "recollection-wire-mismatch")
        with closing(Ledger(fixture.database)) as ledger:
            ledger.db.execute("UPDATE production_requests SET outcome='pending',ended_at=NULL WHERE attempt_id=? AND path=?",
                              (replacement, SHARED))
        self.assertIn("production_unsettled_requires_review",
                      self.authorize_recollection(fixture, attempt, digest, after_unsent=replacement)[2])
        with closing(Ledger(fixture.database)) as ledger:
            ledger.db.execute("UPDATE production_requests SET charged=1,outcome='finished',ended_at=started_at,"
                              "http_status=200,reason=NULL WHERE attempt_id=? AND path=?", (replacement, SHARED))
        self.assertIn(recollect.UNSENT_UNVERIFIED,
                      self.authorize_recollection(fixture, attempt, digest, after_unsent=replacement)[2])
        with closing(Ledger(fixture.database)) as ledger:
            self.assertFalse(ledger._table_exists(recollect.REAUTHORIZATIONS))
            self.assertEqual(recollect.plans_for(ledger, fixture.dataset, fixture.period, "")[2]["replacement_attempt_id"],
                             replacement)

    def fail_guard_replacement(self, fixture, source, run):
        identity = task_identity(fixture.province.id, fixture.identity.account_alias, fixture.spec, fixture.period, page=2)
        with closing(Ledger(fixture.database, clock=time.time)) as ledger:
            attempt = ledger.begin("collect", fixture.dataset, fixture.period, "p0002", identity=identity,
                                   directory_page_recollection=source)
            log = ProductionLog(ledger, run)
            log.attempt = attempt
            fields = {"dataset": fixture.dataset, "stage": "entry", "navigation_stage": "entry"}
            log.append({"event": "observation_stopped", "reason": GUARD_FAILED, "needs_review": True,
                        "source": "browser_guard", **fields})
            log.append({"event": GUARD_FAILED, "guard_phase": "allow", "cdp_method": "Fetch.continueRequest",
                        "request_id": "expired-css", "stop_reason": None, "stop_sequence": None,
                        "error_category": "invalid_interception_id", **fields})
            ledger.finish(attempt, "failed", reason=GUARD_FAILED)
        return attempt

    async def test_guard_recovery_keeps_the_spent_grants_and_retries_the_exact_page(self):
        fixture = self.fixture("HL088", live_column=True)
        source, original = await self.stage_rejected_page(fixture)
        attempt, digest = source["id"], original["sha256"]
        self.assertEqual(self.authorize_recollection(fixture, attempt, digest)[0], 0)
        for number in range(recollect.MAX_REAUTHORIZATIONS):
            unsent = await self.fail_replacement_before_send(fixture, f"unsent-before-guard-{number}")
            self.assertEqual(self.authorize_recollection(fixture, attempt, digest, after_unsent=unsent)[0], 0)
            self.assertEqual(fixture.invoke("release-hold", fixture.dataset, "--reason", "unsent:" + ownership.PENDING,
                                            "--approval", APPROVAL)[0], 0)
        wrong = await self.reject_replacement(fixture, "wrong-page-before-guard")
        self.assertEqual(self.authorize_recollection(fixture, attempt, digest, after_rejected=wrong)[0], 0)
        guard = self.fail_guard_replacement(fixture, attempt, "expired-child-css")

        def review(attempt_id=guard):
            return fixture.invoke("review-unsent-attempt", str(attempt_id), "--approval", APPROVAL)

        with quarantine._stopped_worker(fixture.instance):
            self.assertIn("production_instance_worker_owned", review()[2])
        with closing(Ledger(fixture.database)) as ledger:
            historical = [tuple(row) for row in ledger.db.execute("SELECT * FROM production_requests ORDER BY run,sequence")]
            historical_attempts = [tuple(row) for row in ledger.db.execute("SELECT * FROM attempts ORDER BY id")]
            reauthorizations = [tuple(row) for row in ledger.db.execute(f"SELECT * FROM {recollect.REAUTHORIZATIONS} ORDER BY number")]
            at = ledger.db.execute("SELECT started_at FROM attempts WHERE id=?", (guard,)).fetchone()[0]
            ledger.db.execute("INSERT INTO production_requests VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                              ("forged-send", 1, guard, at, at, 1, "finished", "POST", SHARED, 200, None))
        self.assertIn("review_entry_guard_requests_present", review()[2])
        with closing(Ledger(fixture.database)) as ledger:
            ledger.db.execute("DELETE FROM production_requests WHERE run='forged-send'")
        code, output, error = review()
        self.assertEqual((code, error), (0, ""))
        reviewed = json.loads(output)
        self.assertEqual(reviewed["reviewed"]["directory_page_authorization_restored"], {
            "rule": "verified_unsent_entry_guard_once", "source_attempt_id": attempt, "page": 2,
            "replacement_target_sends": 1, "replacement_target_send_limit": 2})
        self.assertTrue(json.loads(review()[1])["already_reviewed"])
        with closing(Ledger(fixture.database)) as ledger:
            self.assertEqual([tuple(row) for row in ledger.db.execute("SELECT * FROM production_requests ORDER BY run,sequence")], historical)
            self.assertEqual([tuple(row) for row in ledger.db.execute("SELECT * FROM attempts ORDER BY id")], historical_attempts)
            self.assertEqual([tuple(row) for row in ledger.db.execute(f"SELECT * FROM {recollect.REAUTHORIZATIONS} ORDER BY number")],
                             reauthorizations)
            self.assertIsNone(recollect.plans_for(ledger, fixture.dataset, fixture.period, "")[2]["replacement_attempt_id"])
            self.assertEqual([row[0] for row in ledger.db.execute("SELECT attempt_id FROM released_attempts")], [guard])
            ledger.db.execute("INSERT INTO production_requests VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                              ("uncertain-history", 1, wrong[0], at, at, 1, "unknown", "POST", SHARED, None, "fixture"))
            identity = task_identity(fixture.province.id, fixture.identity.account_alias, fixture.spec, fixture.period, page=2)
            with self.assertRaisesRegex(ValueError, recollect.REPLACEMENT_SEND_LIMIT):
                ledger.begin("collect", fixture.dataset, fixture.period, "p0002", identity=identity,
                             directory_page_recollection=attempt)
            ledger.db.execute("DELETE FROM production_requests WHERE run='uncertain-history'")

        fixture.state.remove("page_cursor")
        engine, gate, behavior = await self.bind_recollection(fixture, "guard-recovered", lambda page:
            self.recollection_answer(fixture.dataset, page))
        async with gate:
            for _ in range(3):
                await engine.tick()
        self.assertEqual(behavior.pages, [2, 3])
        self.assertEqual(engine.ledger.task(fixture.dataset, fixture.period)["reason"], "pages=3,records=42")
        engine.release()

    async def test_guard_recovery_is_once_per_page_even_if_nothing_was_sent(self):
        fixture = self.fixture("HL088", live_column=True)
        source, original = await self.stage_rejected_page(fixture)
        attempt, digest = source["id"], original["sha256"]
        self.assertEqual(self.authorize_recollection(fixture, attempt, digest)[0], 0)
        for index in (1, 2):
            replacement = self.fail_guard_replacement(fixture, attempt, f"guard-failure-{index}")
            code, _, error = fixture.invoke("review-unsent-attempt", str(replacement), "--approval", APPROVAL)
            self.assertEqual((code, error), (0, "") if index == 1 else (2, f"error: {recollect.GUARD_RECOVERY_LIMIT}\n"))

    @staticmethod
    def placeholder_decoder(raw, contract):
        data = json.loads(raw)["data"]
        if "pages" in data and data["pages"] == 0 and contract.get("request_page", 1) > 1:
            if contract.get("reviewed_later_page_placeholders") is not True:
                raise Fault("fixture_later_page_placeholder_unreviewed", "site_data")
        return liaoning.decode(raw, contract)

    def placeholder_answer(self, dataset, page, *, total=42, first_id=None):
        answer = self.recollection_answer(dataset, page, total=total, first_id=first_id)
        answer["message"] = ""
        answer["data"].pop("current")
        answer["data"].update(endRow=0, navigateFirstPage=0, navigateLastPage=0, navigatePages=0, nextPage=0,
                              pages=0, prePage=0, size=0, startRow=0, navigatepageNums=None,
                              hasNextPage=False, hasPreviousPage=False, isFirstPage=False, isLastPage=False)
        return answer

    async def stage_sent_replacement(self, fixture, *, decoder=None, wrong_page=False, duplicate=False, total_changed=False,
                                     wrong_column=False):
        fixture.spec.source["decoder_contract"]["profile"] = "directory"
        source, original = await self.stage_rejected_page(fixture, reviewed_prefix=True,
                                                         first_response=self.placeholder_answer(fixture.dataset, 1))
        first, = Archive(fixture.instance / "original", fixture.province.id).records()
        self.assertEqual(self.authorize_recollection(fixture, source["id"], original["sha256"])[0], 0)
        wrong = await self.reject_replacement(fixture, "review-wire-old-replacement")
        self.assertEqual(self.authorize_recollection(fixture, source["id"], original["sha256"], after_rejected=wrong)[0], 0)
        guard = self.fail_guard_replacement(fixture, source["id"], "review-wire-entry-guard")
        code, output, error = fixture.invoke("review-unsent-attempt", str(guard), "--approval", APPROVAL)
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(json.loads(output)["reviewed"]["directory_page_authorization_restored"]["rule"], "verified_unsent_entry_guard_once")

        answer = self.placeholder_answer("HL081" if wrong_column else fixture.dataset, 1 if wrong_page else 2,
                                           total=43 if total_changed else 42, first_id=0 if duplicate else None)
        engine, gate, behavior = await self.bind_recollection(fixture, "review-wire-sent", lambda _: answer)
        engine.decoder = decoder or SimpleNamespace(decode=self.placeholder_decoder)
        async with gate:
            await engine.tick()
            await engine.tick()
        self.assertEqual(behavior.pages, [2])
        replacement = engine.ledger.last_attempt("collect")
        self.assertEqual((replacement["scope"], replacement["outcome"], replacement["reason"]), ("p0002", "failed", ownership.PENDING))
        isolated = next(row for row in engine.quarantine.records() if row["scope"] == f"attempt_{replacement['id']}")
        expected = "heilongjiang_disclosure_later_page_placeholder_unreviewed" if decoder else "fixture_later_page_placeholder_unreviewed"
        self.assertEqual(isolated["decoder_reason"], expected)
        proof = ownership.wire_proof(engine.ledger, replacement["id"], isolated["sha256"])
        self.assertEqual(proof["query_pager"], {"page": 2, "size": 20})
        engine.release()
        fixture.spec.source["decoder_contract"]["reviewed_later_page_placeholders"] = True
        fixture.spec.save()
        return first, source, replacement, isolated, proof

    def review_sent_replacement(self, fixture, attempt, digest, *, decoder=None):
        with patch.object(quarantine, "load_decoder", return_value=decoder or SimpleNamespace(decode=self.placeholder_decoder)):
            return fixture.invoke("review-directory-ownership", str(attempt), "--decision", recollect.ACCEPT_RECOLLECTED,
                                  "--source-sha256", digest, "--approval", APPROVAL)

    async def verify_accepted_recollected_snapshot(self, *, decoder=None):
        fixture = self.fixture("HL088", live_column=True)
        first, source, replacement, isolated, proof = await self.stage_sent_replacement(fixture, decoder=decoder)
        attempt, digest = replacement["id"], isolated["sha256"]
        self.assertIn(recollect.SPENT, self.review(fixture, attempt, digest)[2])
        with quarantine._stopped_worker(fixture.instance):
            self.assertIn("production_instance_worker_owned", self.review_sent_replacement(fixture, attempt, digest)[2])

        history = ("attempts", "production_requests", "released_attempts", recollect.TABLE,
                   recollect.REJECTED_REAUTHORIZATIONS, recollect.GUARD_RECOVERIES)

        def snapshot(ledger):
            return {name: [tuple(row) for row in ledger.db.execute(f"SELECT * FROM {name}")] for name in history}

        with closing(Ledger(fixture.database)) as ledger:
            before = snapshot(ledger)
            budget = ledger.attempts_since_handoff()
            grant = dict(recollect.plans_for(ledger, fixture.dataset, fixture.period, "")[2])
            old_rejections = [tuple(row) for row in ledger.db.execute("SELECT * FROM production_directory_ownership_reviews WHERE decision='reject'")]
        code, output, error = self.review_sent_replacement(fixture, attempt, digest, decoder=decoder)
        self.assertEqual((code, error), (0, ""))
        accepted = json.loads(output)
        self.assertEqual((accepted["outcome"], accepted["page"], accepted["artifact_sha256"], accepted["four_step_receipt_sha256"],
                          accepted["hold_released"]), ("accepted_page", 2, digest, ownership.sha(canonical(proof)), True))
        self.assertTrue(ownership.is_digest(accepted["continuation_snapshot_sha256"]))
        reviewed = accepted[recollect.REVIEW_KEY]
        self.assertEqual((reviewed["source_attempt_id"], reviewed["replacement_attempt_id"], reviewed["authorization_spec_sha256"],
                          reviewed["authorization_sha256"], reviewed["request_sequence"]),
                         (source["id"], attempt, grant["spec_sha256"], ownership.sha(canonical(grant)), proof["request_sequence"]))
        self.assertEqual(reviewed["spec_changes"], [{"path": "source.decoder_contract.reviewed_later_page_placeholders",
                                                    "before": None, "after": True}])
        self.assertEqual(accepted["spec_sha256"], recollect.spec_sha(fixture.spec))
        with closing(Ledger(fixture.database)) as ledger:
            self.assertEqual(snapshot(ledger), before)
            self.assertEqual(ledger.attempts_since_handoff(), budget)
            task = ledger.task(fixture.dataset, fixture.period)
            self.assertEqual((task["status"], task["reason"]), ("pending", recollect.AUTHORIZED))
            self.assertEqual([tuple(row) for row in ledger.db.execute("SELECT * FROM production_directory_ownership_reviews WHERE decision='reject'")],
                             old_rejections)
            identity = task_identity(fixture.province.id, fixture.identity.account_alias, fixture.spec, fixture.period, page=2)
            with self.assertRaisesRegex(ValueError, recollect.DENIED):
                ledger.begin("collect", fixture.dataset, fixture.period, "p0002", identity=identity,
                             directory_page_recollection=source["id"])
        self.assertIn("directory_ownership_already_reviewed", self.review_sent_replacement(fixture, attempt, digest)[2])

        fixture.state.remove("page_cursor")  # Losing the cursor must still reuse both originals offline.
        engine, gate, behavior = await self.bind_recollection(fixture, "review-wire-next", lambda page:
            self.placeholder_answer(fixture.dataset, page))
        engine.decoder = decoder or engine.decoder
        async with gate:
            await engine.tick()
            await engine.tick()
            self.assertEqual(behavior.pages, [])
            self.assertEqual(engine.ledger.last_attempt("collect")["id"], attempt)
        engine.release()
        # A fresh worker at page 3 proves the prefix again before dispatch.
        engine, gate, behavior = await self.bind_recollection(fixture, "review-wire-tail", lambda page:
            self.placeholder_answer(fixture.dataset, page))
        engine.decoder = decoder or engine.decoder
        async with gate:
            await engine.tick()
        self.assertEqual(behavior.pages, [3])
        self.assertEqual(behavior.sent.count(SHARED), 1)
        task = engine.ledger.task(fixture.dataset, fixture.period)
        self.assertEqual((task["status"], task["reason"]), ("saved", "pages=3,records=42"))
        pages = engine.archive.records()
        self.assertEqual([(row["page"], row["records"]) for row in pages], [(1, 20), (2, 20), (3, 2)])
        self.assertEqual([row["sha256"] for row in pages[:2]], [first["sha256"], digest])
        self.assertEqual(dict(engine.ledger.db.execute("SELECT * FROM attempts WHERE id=?", (attempt,)).fetchone()), dict(replacement))
        self.assertIsNone(fixture.state.blocked())

    async def test_accept_recollected_preserves_occupied_grant_and_sends_only_third_page(self):
        await self.verify_accepted_recollected_snapshot()

    async def test_accept_recollected_with_heilongjiang_decoder(self):
        try:
            decoder = load_decoder("heilongjiang")
        except ValueError as error:
            if str(error) != "sampling_decoder_unavailable:heilongjiang":
                raise
            self.skipTest("requires merged Heilongjiang decoder")
        await self.verify_accepted_recollected_snapshot(decoder=decoder)

    async def test_accept_recollected_refuses_spec_drift_and_other_claims_without_writes(self):
        fixture = self.fixture("HL088", live_column=True)
        _, source, replacement, isolated, _ = await self.stage_sent_replacement(fixture)
        attempt, digest = replacement["id"], isolated["sha256"]

        def refuse(reason):
            before = tree_sha(fixture.instance)
            self.assertEqual(self.review_sent_replacement(fixture, attempt, digest), (2, "", f"error: {reason}\n"))
            self.assertEqual(tree_sha(fixture.instance), before)

        declaration = fixture.spec.source["decoder_contract"]["directory_ownership"]
        for values, key, different in ((declaration["response"], "column_sha256", "b" * 64),
                                       (declaration, "configuration_path", "/fixture/otherConfig"),
                                       (fixture.spec.request, "call", "otherQuery"),
                                       (fixture.spec.request["pagination"], "page_size", 25)):
            with self.subTest(field=key):
                old = values[key]
                values[key] = different
                fixture.spec.save()
                refuse(recollect.SPEC_CHANGED)
                values[key] = old
                fixture.spec.save()
        with closing(Ledger(fixture.database)) as ledger:
            ledger.db.execute(f"UPDATE {recollect.TABLE} SET replacement_attempt_id=NULL WHERE source_attempt_id=?", (source["id"],))
        refuse(recollect.REPLACEMENT_UNVERIFIED)
        with closing(Ledger(fixture.database)) as ledger:
            ledger.db.execute(f"UPDATE {recollect.TABLE} SET replacement_attempt_id=? WHERE source_attempt_id=?", (attempt, source["id"]))
            ledger.db.execute("UPDATE production_requests SET http_status=429 WHERE attempt_id=? AND path=? AND charged=1", (attempt, SHARED))
        refuse("directory_ownership_target_response_unverified")
        with closing(Ledger(fixture.database)) as ledger:
            ledger.db.execute("UPDATE production_requests SET http_status=200 WHERE attempt_id=? AND path=? AND charged=1", (attempt, SHARED))
            ledger.db.execute("INSERT INTO production_requests SELECT 'second-target',sequence,attempt_id,started_at,ended_at,charged,"
                              "outcome,method,path,http_status,reason FROM production_requests WHERE attempt_id=? AND path=? AND charged=1",
                              (attempt, SHARED))
        refuse("directory_ownership_target_response_unverified")

    async def test_accept_recollected_rejects_wrong_wire_or_response_page_overlap_total_and_column(self):
        for flags, reason in (({}, ownership.FOUR_STEP_UNVERIFIED),
                              ({"wrong_page": True}, "directory_snapshot_page_metadata_mismatch"),
                              ({"duplicate": True}, "directory_snapshot_record_repeated"),
                              ({"total_changed": True}, "directory_snapshot_page_metadata_mismatch"),
                              ({"wrong_column": True}, ownership.PENDING)):
            with self.subTest(reason=reason), closing(self.fixture("HL088", live_column=True)) as fixture:
                _, _, attempt, isolated, proof = await self.stage_sent_replacement(fixture, **flags)
                if not flags:
                    proof["query_pager"] = {"page": 1, "size": 20}
                    with closing(Ledger(fixture.database)) as ledger:
                        ledger.db.execute("UPDATE production_directory_ownership SET proof_json=? WHERE attempt_id=?",
                                          (canonical(proof).decode(), attempt["id"]))
                before = tree_sha(fixture.instance)
                self.assertEqual(self.review_sent_replacement(fixture, attempt["id"], isolated["sha256"]),
                                 (2, "", f"error: {reason}\n"))
                self.assertEqual(tree_sha(fixture.instance), before)

    async def test_accepted_replacement_is_rechecked_before_a_later_send(self):
        for case in ("spec", "claim", "archive", "cursor"):
            with self.subTest(case=case), closing(self.fixture("HL088", live_column=True)) as fixture:
                _, source, replacement, isolated, _ = await self.stage_sent_replacement(fixture)
                self.assertEqual(self.review_sent_replacement(fixture, replacement["id"], isolated["sha256"])[0], 0)
                engine, gate, behavior = await self.bind_recollection(fixture, f"{case}-after-review", lambda _: self.fail("unexpected send"))
                async with gate:
                    await engine.tick()  # Reuse page 2 and advance the cursor to page 3.
                    self.assertEqual(behavior.pages, [])
                    if case == "spec":
                        fixture.spec.request["pagination"]["page_size"] = 25
                        fixture.spec.save()
                    elif case == "claim":
                        engine.ledger.db.execute(f"UPDATE {recollect.TABLE} SET replacement_attempt_id=NULL WHERE source_attempt_id=?",
                                                 (source["id"],))
                    elif case == "archive":
                        archive = engine.archive.directory(fixture.dataset, fixture.period, "p0002") / (isolated["sha256"] + ".json")
                        archive.write_bytes(archive.read_bytes() + b" ")
                    else:
                        cursor = fixture.state.read("page_cursor")
                        cursor["pages"][0]["sha256"] = "a" * 64
                        fixture.state.write("page_cursor", cursor)
                    await engine.tick()
                self.assertEqual(behavior.sent, [])
                self.assertEqual(engine.ledger.last_attempt("collect")["id"], replacement["id"])
                self.assertIn(fixture.dataset, fixture.state.read("dataset_holds"))
                self.assertIsNone(fixture.state.blocked())

    async def reject_replacement(self, fixture, run, answer=None, *, reject=True):
        engine, gate, behavior = await self.bind_recollection(fixture, run, lambda n:
            self.recollection_answer(fixture.dataset, 1) if answer is None else answer)
        async with gate:
            await engine.tick()
            await engine.tick()
        self.assertEqual(behavior.pages, [2])
        replacement = engine.ledger.last_attempt("collect")
        self.assertEqual((replacement["scope"], replacement["outcome"], replacement["reason"]),
                         ("p0002", "failed", ownership.PENDING))
        isolated = next(row for row in engine.quarantine.records() if row["scope"] == f"attempt_{replacement['id']}")
        engine.release()
        if reject:
            self.reject_directory_page(fixture, replacement["id"], isolated["sha256"])
        return replacement["id"], isolated["sha256"]

    async def test_reauthorize_rejected_wrong_page_and_complete_the_snapshot(self):
        fixture = self.fixture("HL088", live_column=True)
        source, original = await self.stage_rejected_page(fixture, reviewed_prefix=True)
        attempt, digest = source["id"], original["sha256"]
        self.assertEqual(self.authorize_recollection(fixture, attempt, digest)[0], 0)
        unsent = await self.fail_replacement_before_send(fixture, "before-rejected-unsent")
        self.assertEqual(self.authorize_recollection(fixture, attempt, digest, after_unsent=unsent)[0], 0)
        code, _, error = fixture.invoke("release-hold", fixture.dataset, "--reason", "unsent:" + ownership.PENDING,
                                        "--approval", APPROVAL)
        self.assertEqual((code, error), (0, ""))
        rejected = await self.reject_replacement(fixture, "wrong-replacement", reject=False)
        self.assertNotEqual(self.authorize_recollection(fixture, attempt, digest, after_rejected=rejected)[0], 0)
        self.reject_directory_page(fixture, *rejected)
        with closing(Ledger(fixture.database)) as ledger:
            used = ledger.attempts_since_handoff()
            original_rows = [tuple(row) for row in ledger.db.execute("SELECT * FROM production_requests ORDER BY run,sequence")]
            original_attempts = [tuple(row) for row in ledger.db.execute("SELECT * FROM attempts ORDER BY id")]
        code, output, error = self.authorize_recollection(fixture, attempt, digest, after_rejected=rejected)
        self.assertEqual((code, error), (0, ""))
        result = json.loads(output)
        self.assertEqual((result["dataset"], result["period"], result["page"]), ("HL088", "2026-11-24", 2))
        receipt = result["rejected_reauthorization"]
        self.assertEqual((receipt["rejected_attempt_id"], receipt["rejected_sha256"], receipt["observed_page"],
                          receipt["rejected_request_run"], receipt["continuation_capability"]),
                         (*rejected, 1, "wrong-replacement", recollect.NATIVE_CONTINUATION))
        operation = json.loads((fixture.instance / "operations.jsonl").read_text().splitlines()[-1])
        self.assertEqual((operation["arguments"]["after_rejected"], operation["arguments"]["rejected_sha256"],
                          operation["approval"], operation["code_sha"]), (*rejected, APPROVAL, receipt["code_sha"]))
        with closing(Ledger(fixture.database)) as ledger:
            saved = ledger.db.execute(f"SELECT * FROM {recollect.REJECTED_REAUTHORIZATIONS}").fetchone()
            self.assertEqual((saved["source_attempt_id"], saved["approval"], json.loads(saved["receipt_json"])),
                             (attempt, APPROVAL, receipt))
            self.assertEqual(ledger.attempts_since_handoff(), used)
            self.assertEqual([tuple(row) for row in ledger.db.execute("SELECT * FROM production_requests ORDER BY run,sequence")],
                             original_rows)
            self.assertEqual([tuple(row) for row in ledger.db.execute("SELECT * FROM attempts ORDER BY id")], original_attempts)
            self.assertEqual(ledger.db.execute("SELECT COUNT(*) FROM released_attempts").fetchone()[0], 0)
        fixture.state.remove("page_cursor")
        engine, gate, behavior = await self.bind_recollection(fixture, "reviewed-replacement", lambda n:
            self.recollection_answer(fixture.dataset, n))
        async with gate:
            for _ in range(3):
                await engine.tick()
        self.assertEqual(behavior.pages, [2, 3])
        self.assertEqual(behavior.sent.count(SHARED), 2)
        task = engine.ledger.task(fixture.dataset, fixture.period)
        self.assertEqual((task["status"], task["reason"]), ("saved", "pages=3,records=42"))
        self.assertEqual([(row["page"], row["records"]) for row in engine.archive.records()], [(1, 20), (2, 20), (3, 2)])
        self.assertIsNone(fixture.state.blocked())

    async def test_rejected_replacement_requires_wrong_page_evidence(self):
        fixture = self.fixture("HL088", live_column=True)
        source, original = await self.stage_rejected_page(fixture)
        attempt, digest = source["id"], original["sha256"]
        self.assertEqual(self.authorize_recollection(fixture, attempt, digest)[0], 0)
        rejected = await self.reject_replacement(fixture, "wrong-column", self.recollection_answer("HL081", 2))
        before = tree_sha(fixture.instance)
        self.assertIn(recollect.WRONG_PAGE_UNVERIFIED,
                      self.authorize_recollection(fixture, attempt, digest, after_rejected=rejected)[2])
        self.assertEqual(tree_sha(fixture.instance), before)

    async def test_rejected_replacement_can_match_the_sha_of_another_accepted_page(self):
        fixture = self.fixture("HL088", live_column=True)
        legacy = self.recollection_answer(fixture.dataset, 1)
        del legacy["data"]["pageNum"]
        source, original = await self.stage_rejected_page(fixture, reviewed_prefix=True, first_response=legacy)
        attempt, digest = source["id"], original["sha256"]
        self.assertEqual(self.authorize_recollection(fixture, attempt, digest)[0], 0)
        archive = Archive(fixture.instance / "original", fixture.province.id)
        first, = archive.records()
        path = archive.root / first["path"]
        raw = path.read_bytes()
        identity = task_identity(fixture.province.id, fixture.identity.account_alias, fixture.spec, fixture.period, page=2)
        # Record the legacy wrong response that was sent before native page tracing.
        with closing(Ledger(fixture.database)) as ledger:
            ledger.clock = lambda: fixture.clock + 1
            wrong = ledger.begin("collect", fixture.dataset, fixture.period, "p0002", identity=identity,
                                 directory_page_recollection=attempt)
            log = ProductionLog(ledger, "legacy-wrong-replacement")
            log.attempt = wrong
            log.append({"event": "business_request", "sequence": 1, "method": "POST", "path": SHARED})
            log.append({"event": "business_response", "sequence": 1, "outcome": "finished", "http_status": 200})
            ledger.finish(wrong, "failed", http_status=200, business_status="0", reason=ownership.LEGACY_FIELDS_CHANGED)
        isolated = Archive(fixture.instance / "quarantine", fixture.province.id).store(
            fixture.dataset, fixture.period, raw, ".bin", scope=f"attempt_{wrong}", reason=ownership.LEGACY_FIELDS_CHANGED)
        rejected = (wrong, isolated["sha256"])
        self.reject_directory_page(fixture, *rejected)
        path.unlink()
        self.assertIn(recollect.WRONG_PAGE_UNVERIFIED,
                      self.authorize_recollection(fixture, attempt, digest, after_rejected=rejected)[2])
        path.write_bytes(raw)
        code, output, error = self.authorize_recollection(fixture, attempt, digest, after_rejected=rejected)
        self.assertEqual((code, error), (0, ""))
        receipt = json.loads(output)["rejected_reauthorization"]
        self.assertEqual((receipt["reason"], receipt["matched_page"], receipt["matched_attempt_id"], receipt["rejected_sha256"]),
                         ("accepted_page_sha_match", 1, first["source_attempt_id"], first["sha256"]))

    async def test_rejecting_the_manually_reauthorized_replacement_keeps_the_table_held(self):
        fixture = self.fixture("HL088", live_column=True)
        source, original = await self.stage_rejected_page(fixture)
        attempt, digest = source["id"], original["sha256"]
        self.assertEqual(self.authorize_recollection(fixture, attempt, digest)[0], 0)
        rejected = await self.reject_replacement(fixture, "wrong-first-replacement")
        self.assertEqual(self.authorize_recollection(fixture, attempt, digest, after_rejected=rejected)[0], 0)
        repeated = await self.reject_replacement(fixture, "wrong-manual-replacement")
        before = tree_sha(fixture.instance)
        self.assertIn(recollect.REJECTED_LIMIT,
                      self.authorize_recollection(fixture, attempt, digest, after_rejected=repeated)[2])
        self.assertIn(recollect.SPENT, self.authorize_recollection(fixture, *repeated)[2])
        self.assertEqual(tree_sha(fixture.instance), before)
        with closing(Ledger(fixture.database)) as ledger:
            self.assertEqual(ledger.task(fixture.dataset, fixture.period)["reason"], ownership.REJECTED)
            self.assertEqual(recollect.plans_for(ledger, fixture.dataset, fixture.period, "")[2]["replacement_attempt_id"], repeated[0])
        hold = fixture.state.read("dataset_holds")[fixture.dataset]
        self.assertEqual((hold["status"], hold["reason"], hold["attempt"]), ("quarantined", ownership.PENDING, repeated[0]))
        engine, gate, behavior = await self.bind_recollection(fixture, "no-third-authorization", lambda n:
            self.recollection_answer(fixture.dataset, n))
        async with gate:
            await engine.tick()
        self.assertEqual(behavior.sent, [])

    async def test_rejected_replacement_requires_native_continuation_a_stopped_worker_and_one_completed_target(self):
        fixture = self.fixture("HL088", live_column=True)
        source, original = await self.stage_rejected_page(fixture)
        attempt, digest = source["id"], original["sha256"]
        self.assertEqual(self.authorize_recollection(fixture, attempt, digest)[0], 0)
        rejected = await self.reject_replacement(fixture, "rejected-target-evidence")

        def refused(reason):
            before = tree_sha(fixture.instance)
            self.assertIn(reason, self.authorize_recollection(fixture, attempt, digest, after_rejected=rejected)[2])
            self.assertEqual(tree_sha(fixture.instance), before)

        with patch.object(ProductionGate, "directory_page_continuation", None):
            refused(recollect.CONTINUATION_REQUIRED)
        with quarantine._stopped_worker(fixture.instance):
            refused("production_instance_worker_owned")
        with closing(Ledger(fixture.database)) as ledger:
            ledger.db.execute("INSERT INTO production_requests SELECT run,sequence+100,attempt_id,started_at,NULL,"
                              "charged,'pending',method,path,NULL,NULL FROM production_requests WHERE attempt_id=? AND path=?",
                              (rejected[0], SHARED))
        refused("production_unsettled_requires_review")
        with closing(Ledger(fixture.database)) as ledger:
            ledger.db.execute("UPDATE production_requests SET outcome='finished',http_status=200,ended_at=started_at "
                              "WHERE attempt_id=? AND sequence>100", (rejected[0],))
        refused("directory_page_recollection_target_unverified")

    @skipUnless(os.environ.get("PMOS_LOCAL_UI_TEST") == "1", "local browser fixture is opt-in")
    async def test_browser_continuation_reuses_accepted_first_page_and_sends_only_native_pages_two_and_three(self):
        from test_navigation_inspection_fixture import NavigationInspectionFixture

        fixture = self.fixture("HL088", live_column=True)
        dataset = fixture.dataset
        binder = "heilongjiang_bind_query"
        call = "__pmosHeilongjiangQuery"
        key = "__pmosHeilongjiangDataset"
        fixture.spec.request.update(component="*", call=call, match={key: dataset})
        fixture.spec.request["prepare"][0]["args"].update(
            dataset=dataset, documentPath="/report/", route="/fixture", component="FixtureDirectory", queryText="查询",
            periodKind="snapshot", preparePageSize=20, dateLabels=[], wirePageFields=None,
            menuIdentitySha256=ownership.sha(dataset.encode()))
        source, original = await self.stage_rejected_page(fixture, reviewed_prefix=True)
        attempt, digest = source["id"], original["sha256"]
        self.assertEqual(self.authorize_recollection(fixture, attempt, digest)[0], 0)
        failed = await self.fail_replacement_before_send(fixture, "browser-missing-pager")
        self.assertEqual(self.authorize_recollection(fixture, attempt, digest, after_unsent=failed)[0], 0)
        code, _, error = fixture.invoke("release-hold", dataset, "--reason", "unsent:" + ownership.PENDING,
                                        "--approval", APPROVAL)
        self.assertEqual((code, error), (0, ""))
        rejected = await self.reject_replacement(fixture, "browser-wrong-page")
        self.assertEqual(self.authorize_recollection(fixture, attempt, digest, after_rejected=rejected)[0], 0)
        fixture.state.remove("page_cursor")

        root = Path(__file__).resolve().parents[1]
        province_binder = root / "provinces" / "heilongjiang" / "scripts" / f"{binder}.js"
        binder_source = province_binder.read_text(encoding="utf-8") if province_binder.is_file() else f"""args => {{
            const vm = document.querySelector('main').__vue__;
            vm.{key} = args.dataset;
            vm.{call} = () => vm.$el.querySelector('button').click();
        }}"""
        (fixture.province.directory / "scripts" / f"{binder}.js").write_text(binder_source, encoding="utf-8")
        html = (root / "tests" / "fixtures" / "response_pinned_continuation.html").read_bytes()
        frame_path = fixture.spec.request["frame"]
        portal = f'<html><link rel="icon" href="data:,"><iframe name="report" src="{frame_path}"></iframe>'.encode()
        wire, received_digests, answer = [], {}, self.recollection_answer

        class Site(BaseHTTPRequestHandler):
            def do_GET(self):
                return self.reply(portal if self.path == "/fixture-portal" else html, "text/html")

            def do_POST(self):
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                body = json.loads(raw)
                if self.path == SHARED:
                    body = json.loads(b64decode(body["opaque"]))
                    received_digests[body["page"]] = ownership.sha(raw)
                wire.append((self.path, body.get("page"), body.get("action")))
                if self.path == DIRECTORY_CONFIG:
                    value = {"status": 0, "data": [{"guid": "column-" + dataset}]}
                elif self.path == SHARED and body["column"] == "column-" + dataset:
                    value = answer(dataset, body["page"])
                else:
                    return self.send_error(404)
                self.reply(canonical(value), "application/json")

            def reply(self, raw, content_type):
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *args):
                pass

        async with NavigationInspectionFixture().browser_fixture(Site) as (page, origin):
            fixture.province.origin = origin
            await page.goto(origin + "/fixture-portal")
            frame = page.frame(name="report")
            self.assertIsNotNone(frame)
            engine = ProductionEngine(fixture.province, fixture.identity.account_alias, liaoning)
            self.addCleanup(engine.release)
            log = ProductionLog(engine.ledger, "browser-continuation")
            gate = ProductionGate(page, engine, log, asyncio.Event(), dataset_paths={SHARED},
                                  background_paths=(), telemetry_paths=())
            engine.policy = replace(engine.policy, response_interval_seconds=0)
            gate.interval = 0
            native = ProductionComponent(page, fixture.province, gate)
            engine.transport = ProductionTransport(native, gate)

            async def select(request):
                if gate._ownership_config is None:
                    async with gate.navigation("leaf", request):
                        await frame.evaluate("openReport", {"menu": dataset, "configPath": DIRECTORY_CONFIG, "targetPath": SHARED})
                gate.query_report_ready(frame, request, "fixture-epoch", "fixture-view", None)
                return frame

            native.select_frame = select
            async with guard_browser(page, gate), gate:
                await engine.tick()
                self.assertEqual(wire, [])
                await engine.tick()
                await engine.tick()
            self.assertIsNone(engine.state.blocked())
            task = engine.ledger.task(dataset, fixture.period)
            self.assertEqual((task["status"], task["reason"]), ("saved", "pages=3,records=42"),
                             (wire, engine.state.read("dataset_holds"), engine.state.read("status")))
            self.assertEqual(wire, [(DIRECTORY_CONFIG, None, None), (SHARED, 2, "pager"), (SHARED, 3, "pager")])
            self.assertEqual(await frame.evaluate("actions"), [["previous_page_refresh", 1], ["pager", 2],
                                                               ["previous_page_refresh", 2], ["pager", 3]])
            requests = engine.ledger.db.execute("SELECT charged,outcome,reason FROM production_requests "
                                               "WHERE run=? AND path=? ORDER BY sequence", (log.run, SHARED)).fetchall()
            self.assertCountEqual([tuple(row) for row in requests], [(0, "not_sent", DIRECTORY_PAGE_UNPROVEN),
                                  (1, "finished", None)] * 2)
            selected = (e for e in self.evidence(fixture, "production_directory_target_selected") if e["run"] == log.run)
            self.assertEqual([(e["query_pager"], e["query_page_body_sha256"]) for e in selected],
                             [({"page": n, "size": 20}, received_digests[n]) for n in (2, 3)])
            self.assertEqual([(row["page"], row["records"]) for row in engine.archive.records()], [(1, 20), (2, 20), (3, 2)])

    async def test_legacy_isolated_first_page_can_be_rejected_but_a_rejected_replacement_cannot_be_authorized(self):
        fixture = self.fixture(live_column=True)
        self.configure_recollection(fixture)
        legacy = self.recollection_answer("HL081", 1, total=1)
        legacy["data"]["records"] = legacy["data"].pop("list")
        attempt, digest = self.record_legacy_original(fixture, legacy)
        self.reject_directory_page(fixture, attempt, digest)
        self.assertEqual(self.authorize_recollection(fixture, attempt, digest)[0], 0)
        engine, gate, behavior = await self.bind_recollection(fixture, "recollect-wrong-column", lambda n:
            self.recollection_answer("HL081", n, total=1))
        async with gate:
            await engine.tick()
            await engine.tick()
        self.assertEqual(behavior.pages, [1])
        replacement = engine.ledger.last_attempt("collect")
        isolated = next(row for row in engine.quarantine.records() if row["scope"] == f"attempt_{replacement['id']}")
        self.assertEqual(isolated["ownership_reason"], "response_column_mismatch")
        engine.release()
        self.reject_directory_page(fixture, replacement["id"], isolated["sha256"])
        self.assertIn(recollect.SPENT, self.authorize_recollection(fixture, replacement["id"], isolated["sha256"])[2])
        self.assertIn(recollect.SPENT, self.authorize_recollection(fixture, attempt, digest)[2])

    async def test_recollection_stops_on_total_drift_or_repeated_records_even_on_a_later_page(self):
        for case, at_page, error in (("total", 2, "production_pagination_total_inconsistent"),
                                     ("page 2 overlap", 2, "directory_snapshot_record_repeated"),
                                     ("page 3 overlap", 3, "directory_snapshot_record_repeated")):
            with self.subTest(case=case), closing(self.fixture("HL088", live_column=True)) as fixture:
                source, original = await self.stage_rejected_page(fixture)
                self.assertEqual(self.authorize_recollection(fixture, source["id"], original["sha256"])[0], 0)
                engine, gate, behavior = await self.bind_recollection(fixture, "recollect-drift", lambda n:
                    self.recollection_answer(fixture.dataset, n, total=43 if case == "total" else 42,
                                              first_id=17 if n == at_page and case != "total" else None))
                async with gate:
                    for _ in range(3):
                        await engine.tick()
                self.assertEqual(behavior.pages, list(range(2, at_page + 1)))
                task = engine.ledger.task(fixture.dataset, fixture.period)
                self.assertEqual((task["status"], task["reason"], task["artifact_sha256"]), ("failed", recollect.DRIFT, None))
                self.assertEqual([row["page"] for row in engine.archive.records()], list(range(1, at_page)))
                hold = fixture.state.read("dataset_holds")[fixture.dataset]
                self.assertEqual((hold["reason"], hold["continuity_reason"], hold["page"]), (recollect.DRIFT, error, at_page))
                self.assertTrue(any(record["sha256"] == hold["source_sha256"] for record in engine.responses.records()))
                self.assertIsNone(fixture.state.blocked())
                engine.release()

    async def test_recollection_keeps_its_claim_when_a_worker_stops_before_the_result(self):
        fixture = self.fixture(live_column=True)
        source, original = await self.stage_rejected_page(fixture, page=1)
        self.assertEqual(self.authorize_recollection(fixture, source["id"], original["sha256"])[0], 0)
        with closing(Ledger(fixture.database, clock=lambda: fixture.clock)) as ledger:
            replacement = ledger.begin("collect", fixture.dataset, fixture.period, fixture.attempt_scope,
                                       identity=fixture.identity, directory_page_recollection=source["id"])
            ledger.settle_unknown(replacement)
        engine, gate, behavior = await self.bind_recollection(fixture, "recollect-interrupted", lambda n:
            self.recollection_answer(fixture.dataset, n))
        async with gate:
            await engine.tick()
            await engine.tick()
        self.assertEqual(behavior.sent, [])
        self.assertEqual(engine.ledger.last_attempt("collect")["id"], replacement)
        self.assertEqual(fixture.state.read("dataset_holds")[fixture.dataset]["reason"], recollect.SPENT)
        self.assertTrue(engine.ledger.consumed_identity(fixture.identity.key))

    async def test_recollection_checks_the_archived_prefix_before_dispatch(self):
        fixture = self.fixture("HL088", live_column=True)
        source, original = await self.stage_rejected_page(fixture)
        self.assertEqual(self.authorize_recollection(fixture, source["id"], original["sha256"])[0], 0)
        engine, gate, behavior = await self.bind_recollection(fixture, "recollect-bad-prefix", lambda n:
            self.recollection_answer(fixture.dataset, n))
        prefix, = engine.archive.records()
        (engine.archive.root / prefix["path"]).write_bytes(b"{}")
        async with gate:
            await engine.tick()
        self.assertEqual(behavior.sent, [])
        self.assertEqual(engine.ledger.task(fixture.dataset, fixture.period)["reason"], recollect.DRIFT)
        self.assertEqual(fixture.state.read("dataset_holds")[fixture.dataset]["continuity_reason"],
                         "directory_snapshot_prefix_original_changed")

    async def test_known_empty_configurations_refuse_startup(self):
        for dataset in ("HL098", "HL174", "HL175", "HL176", "HL177", "HL180", "HL182", "HL183", "HL184"):
            with self.subTest(dataset=dataset), closing(self.fixture(dataset, live_column=True)) as fixture:
                attach = AsyncMock(side_effect=AssertionError("browser attachment"))
                with self.assertRaisesRegex(ValueError, ownership.EMPTY_CONFIGURATION + ":" + dataset):
                    await accept(fixture.province, {"scope": [fixture.dataset]}, attach=attach, stopped=asyncio.Event())
                attach.assert_not_awaited()

    def test_configuration_column_declaration_requires_pinned_mode_and_exact_paths(self):
        fixture = self.fixture(live_column=True)
        declaration = fixture.spec.source["decoder_contract"]["directory_ownership"]
        good = declaration["configuration_column"]
        for invalid in (None, {"array_path": "data[]", "field": "guid"}, {"array_path": "data"},
                        {"array_path": "data", "field": "publishType"}):
            with self.subTest(invalid=invalid):
                declaration["configuration_column"] = invalid
                with self.assertRaisesRegex(ValueError, ownership.CONTRACT_INVALID):
                    ownership.validate_pins(registration("heilongjiang"), {fixture.dataset: fixture.spec})
        declaration["configuration_column"] = good
        del declaration["mode"]
        with self.assertRaisesRegex(ValueError, ownership.CONTRACT_INVALID):
            ownership.validate_pins(registration("heilongjiang"), {fixture.dataset: fixture.spec})

    async def test_first_target_binds_after_leaf_configuration_and_extra_requests_are_outside_scope(self):
        fixture = self.fixture()
        engine, gate, behavior = await self.bind_pinned(fixture)

        async def query():
            self.assertIsNone(await behavior.mark())
            self.assertEqual((await behavior.wire(SHARED, body=encrypted("old native default"))).abort_calls, 1)
            self.assertIs(await self.arm(behavior), True)
            self.assertIsNone(await behavior.hook("ownership_request", self.model(behavior)))
            async with gate._serial:
                selected = asyncio.create_task(behavior.wire(SHARED, body=encrypted("native query"), payload=self.answer()))
                await asyncio.sleep(0)
                self.assertIsNotNone(gate.target)
                self.assertFalse(gate.target_sent)
                for body in ("native query", "another serialization"):
                    extra = await behavior.wire(SHARED, body=encrypted(body))
                    self.assertEqual((extra.continue_calls, extra.abort_calls), (0, 1))
            self.assertEqual((await selected).continue_calls, 1)
            after = await behavior.wire(SHARED, body=encrypted("extra after response"))
            self.assertEqual((after.continue_calls, after.abort_calls), (0, 1))
            wrong_method = Request(fixture.province.origin + SHARED, method="GET", resource_type="document")
            wrong_method.frame = gate.page
            extra = Route(wrong_method)
            await gate.handle(extra)
            self.assertEqual((extra.continue_calls, extra.abort_calls), (0, 1))

        behavior.component_wire = query
        async with gate:
            await engine.tick()
        self.assertEqual(behavior.sent, [DIRECTORY_CONFIG, SHARED])
        self.assertEqual(engine.ledger.attempts_since_handoff(), 2)
        row = engine.ledger.task(fixture.dataset, fixture.period)
        self.assertEqual(row["status"], "saved")
        proof = ownership.wire_proof(engine.ledger, engine.ledger.last_attempt("collect")["id"], row["artifact_sha256"])
        self.assertEqual((proof["mode"], proof["configuration_sequence"], proof["request_sequence"]), ("response_pinned", 1, 3))
        self.assertNotIn("request_body_sha256", proof)
        self.assertEqual([event["reason"] for event in self.evidence(fixture, "production_dataset_request_rejected")],
                         ["production_initial_default_not_sent", *([REQUEST_OUTSIDE_SCOPE] * 4)])

    async def test_stale_model_or_unbound_configuration_never_arms_the_target(self):
        for case in ("stale model", "entry configuration", "foreign frame", "frame changed", "inflight configuration",
                     "other column's configuration"):
            with self.subTest(case=case), closing(self.fixture()) as fixture:
                engine, gate, behavior = await self.bind_pinned(fixture)
                frame = type("Frame", (), {"url": gate.page.url, "page": gate.page})()
                config_task = None
                response = Response(payload={"status": 0, "data": {}}, hold=True)
                response.headers = {"content-type": "application/json"}
                if case == "entry configuration":
                    behavior.leaf_wire = None

                    async def entry(**_):
                        await behavior.wire(DIRECTORY_CONFIG)

                    gate.page.url = fixture.province.origin + "/report/#/fixture"
                    gate.page.reload.side_effect = entry
                elif case == "foreign frame":
                    behavior.leaf_wire = lambda: behavior.wire(DIRECTORY_CONFIG, frame=frame)
                elif case == "frame changed":
                    async def navigate():
                        await behavior.wire(DIRECTORY_CONFIG)
                        gate._invalidate_query_frame(gate.page)

                    behavior.leaf_wire = navigate
                elif case == "inflight configuration":
                    behavior.leaf_wire = None
                elif case == "other column's configuration":
                    self.declare(fixture, config_menu="data.menuId")
                    behavior.leaf_wire = lambda: behavior.wire(DIRECTORY_CONFIG, body={"data": {"menuId": "HL081"}})

                async def query():
                    nonlocal config_task
                    if case == "inflight configuration":
                        request = Request(fixture.province.origin + DIRECTORY_CONFIG, response=response)
                        request.frame = gate.page
                        route = Route(request)
                        config_task = asyncio.create_task(gate.handle(route))
                        await route.continued.wait()
                    try:
                        self.assertIsNone(await self.arm(behavior, "HL081" if case == "stale model" else "HL082"))
                        self.assertEqual((await behavior.wire(SHARED)).abort_calls, 1)
                    finally:
                        if config_task:
                            response.ended.set()
                            await config_task
                    raise RuntimeError("Frame.evaluate: Error: " + QUERY_HOOK_UNAVAILABLE)

                behavior.component_wire = query
                async with gate:
                    await engine.tick()
                attempt = engine.ledger.last_attempt("collect")
                self.assertEqual((attempt["outcome"], attempt["reason"]), ("not_sent", QUERY_HOOK_UNAVAILABLE))
                self.assertFalse(engine.ledger.consumed_identity(fixture.identity.key))
                self.assertNotIn(SHARED, behavior.sent)
                self.assertIsNone(fixture.state.blocked())
                engine.release()

    async def test_wrong_frame_cannot_be_selected_even_after_begin(self):
        fixture = self.fixture()
        engine, gate, behavior = await self.bind_pinned(fixture)

        async def query():
            self.assertIs(await self.arm(behavior), True)
            frame = SimpleNamespace(url=gate.page.url, page=gate.page)
            route = await behavior.wire(SHARED, frame=frame, payload=self.answer())
            self.assertEqual((route.continue_calls, route.abort_calls, gate.target), (0, 1, None))

        behavior.component_wire = query
        async with gate:
            await engine.tick()
        self.assertNotIn(SHARED, behavior.sent)
        self.assertEqual(engine.archive.records(), [])

    async def test_every_wire_row_must_match_after_begin(self):
        mixed = self.answer(total=2, rows=2)
        mixed["data"]["records"][1]["informationId"] = "column-HL081"
        missing = self.answer()
        del missing["data"]["records"][0]["informationId"]
        for case, answer in (("drifted after begin", self.answer("HL081")), ("mixed", mixed), ("missing", missing),
                             ("empty", self.answer(total=0, rows=0, envelope=True))):
            with self.subTest(case=case), closing(self.fixture()) as fixture:
                engine, gate, behavior = await self.bind_pinned(fixture)

                async def query():
                    self.assertIs(await self.arm(behavior), True)
                    await behavior.wire(SHARED, body=encrypted(case), payload=answer)

                behavior.component_wire = query
                async with gate:
                    await engine.tick()
                attempt = engine.ledger.last_attempt("collect")
                self.assertEqual((attempt["outcome"], attempt["reason"]), ("failed", ownership.PENDING))
                self.assertEqual(behavior.sent, [DIRECTORY_CONFIG, SHARED])
                self.assertEqual(engine.archive.records(), [])
                self.assertEqual(engine.ledger.task(fixture.dataset, fixture.period)["status"], "pending")
                kept, = engine.quarantine.records()
                self.assertEqual(kept["failure_stage"], "ownership")
                self.assertEqual(json.loads((engine.quarantine.root / kept["path"]).read_bytes()), answer)
                engine.release()

    async def test_rate_limit_on_the_target_keeps_the_province_block(self):
        fixture = self.fixture()
        engine, gate, behavior = await self.bind_pinned(fixture)

        async def query():
            self.assertIs(await self.arm(behavior), True)
            await behavior.wire(SHARED, status=429)

        behavior.component_wire = query
        async with gate:
            await engine.tick()
        self.assertEqual(behavior.sent, [DIRECTORY_CONFIG, SHARED])
        self.assertEqual(fixture.state.blocked()["reason"], "observation_http_429")
        self.assertEqual(engine.archive.records(), [])

    async def test_each_page_has_its_own_configuration_and_column_check(self):
        for second in ("HL082", "HL081"):
            with self.subTest(second=second), closing(self.fixture()) as fixture:
                engine, gate, behavior = await self.bind_pinned(fixture)

                async def query():
                    self.assertIs(await self.arm(behavior), True)
                    page = behavior.last_request["args"][1]
                    answer = self.answer("HL082" if page == 1 else second, page=page, total=21, rows=20 if page == 1 else 1)
                    await behavior.traced_wire(payload=answer)

                behavior.component_wire = query
                async with gate:
                    await engine.tick()
                    self.assertEqual(engine.ledger.task(fixture.dataset, fixture.period)["status"], "pending")
                    await engine.tick()
                self.assertEqual(behavior.sent, [DIRECTORY_CONFIG, SHARED, DIRECTORY_CONFIG, SHARED])
                selected = self.evidence(fixture, "production_directory_target_selected")
                self.assertEqual([(e["configuration_sequence"], e["sequence"]) for e in selected], [(1, 2), (3, 4)])
                task = engine.ledger.task(fixture.dataset, fixture.period)
                if second == fixture.dataset:
                    self.assertEqual((task["status"], task["reason"]), ("saved", "pages=2,records=21"))
                else:
                    self.assertEqual(task["status"], "pending")
                    self.assertEqual(engine.ledger.last_attempt("collect")["reason"], ownership.PENDING)
                engine.release()

    async def test_duplicate_column_refuses_startup_even_outside_handoff_scope(self):
        fixture = self.fixture()
        other = replace(fixture.spec, id="HL081", path=fixture.spec.path.with_name("HL081.json"), status="candidate")
        other.save()
        attach = AsyncMock(side_effect=AssertionError("browser attachment"))
        with self.assertRaisesRegex(ValueError, "production_directory_response_column_duplicate:HL081,HL082"):
            await accept(fixture.province, {"scope": [fixture.dataset]}, attach=attach, stopped=asyncio.Event())
        attach.assert_not_awaited()

    def test_envelope_only_pin_is_invalid_even_with_a_matching_digest(self):
        fixture = self.fixture()
        declared = fixture.spec.source["decoder_contract"]["directory_ownership"]
        del declared["response"]["row_field"]
        declared["response"]["envelope_field"] = "data.column"
        with self.assertRaisesRegex(ValueError, ownership.CONTRACT_INVALID):
            ownership.validate_pins(registration("heilongjiang"), {fixture.dataset: fixture.spec})

    def record_legacy_original(self, fixture, answer):
        answer["data"]["list"] = answer["data"].pop("records")
        fixture.spec.request["pagination"]["records"] = "data.list"
        fixture.spec.save()
        with closing(Ledger(fixture.database)) as ledger:
            ledger.clock = lambda: fixture.clock
            attempt = ledger.begin("collect", fixture.dataset, fixture.period, fixture.attempt_scope, identity=fixture.identity)
            log = ProductionLog(ledger, "legacy-fixture")
            log.attempt = attempt
            log.append({"event": "business_request", "sequence": 1, "method": "POST", "path": SHARED})
            log.append({"event": "business_response", "sequence": 1, "outcome": "finished", "http_status": 200})
            ledger.finish(attempt, "failed", http_status=200, business_status="0", reason=ownership.LEGACY_FIELDS_CHANGED)
        kept = Archive(fixture.instance / "quarantine", fixture.province.id).store(
            fixture.dataset, fixture.period, canonical(answer), ".bin", scope=f"attempt_{attempt}",
            reason=ownership.LEGACY_FIELDS_CHANGED)
        return attempt, kept["sha256"]

    def column_source(self, fixture, body):
        root = fixture.instance / "evidence" / "directory_column_sources"
        root.mkdir(parents=True, exist_ok=True)
        digest = ownership.sha(canonical(body))
        (root / digest).write_bytes(canonical(body))
        return {"sha256": digest, "menu_field": "data.menuId", "column_field": "data.informationId"}

    def review(self, fixture, attempt, digest):
        with patch.object(quarantine, "load_decoder", return_value=liaoning):
            return fixture.invoke("review-directory-ownership", str(attempt), "--decision", "accept",
                                  "--source-sha256", digest, "--approval", APPROVAL)

    async def record_four_step_original(self, fixture, *, dataset=None, total=42, rows=20):
        contract = fixture.spec.source["decoder_contract"]
        contract.update(shape="records", rows_path=["data", "list"],
                        field_sets=[["author", "authorChineseName", "informationId", "value"]])
        fixture.spec.request["pagination"]["records"] = "data.list"
        fixture.spec.save()
        engine, gate, behavior = await self.bind_live_column(fixture)
        engine.decoder = liaoning

        async def query():
            self.assertIs(await self.arm(behavior, fixture.dataset), True)
            answer = self.answer(dataset or fixture.dataset, total=total, rows=rows)
            answer["data"]["list"] = answer["data"].pop("records")
            await behavior.wire(SHARED, payload=answer)

        behavior.component_wire = query
        async with gate:
            await engine.tick()
        attempt = engine.ledger.last_attempt("collect")
        self.assertEqual((attempt["outcome"], attempt["reason"]), ("failed", ownership.PENDING))
        kept, = engine.quarantine.records()
        self.assertEqual(kept["decoder_reason"], ownership.LEGACY_FIELDS_CHANGED)
        proof = ownership.wire_proof(engine.ledger, attempt["id"], kept["sha256"])
        self.assertIsNotNone(proof)
        engine.release()
        return attempt["id"], kept["sha256"], proof

    async def test_four_step_review_accepts_updated_fields_and_resumes_without_asking_first_page(self):
        fixture = self.fixture("HL088", live_column=True)
        attempt, digest, proof = await self.record_four_step_original(fixture)
        self.assertIn(ownership.LEGACY_FIELDS_CHANGED, self.review(fixture, attempt, digest)[2])
        fixture.spec.source["decoder_contract"]["field_sets"].append(["informationId", "value"])
        fixture.spec.save()
        code, output, error = self.review(fixture, attempt, digest)
        self.assertEqual((code, error), (0, ""))
        accepted = json.loads(output)
        self.assertEqual((accepted["outcome"], accepted["page"], accepted["artifact_sha256"],
                          accepted["four_step_receipt_sha256"]), ("accepted_page", 1, digest, ownership.sha(canonical(proof))))

        fixture.clock += 1
        engine, gate, behavior = await self.bind_live_column(fixture, run="resume-fixture")
        engine.decoder = liaoning
        pages_sent = []

        async def query():
            self.assertIs(await self.arm(behavior, fixture.dataset), True)
            page = behavior.last_request["args"][1]
            pages_sent.append(page)
            answer = self.answer(fixture.dataset, page=page, total=42, rows=20 if page == 2 else 2)
            answer["data"]["list"] = answer["data"].pop("records")
            await behavior.traced_wire(payload=answer)

        behavior.component_wire = query
        async with gate:
            await engine.tick()
            self.assertEqual(behavior.sent, [])
            self.assertEqual(engine.ledger.last_attempt("collect")["id"], attempt)
            await engine.tick()
            behavior.keep_mounted = True
            await engine.tick()
        self.assertEqual(pages_sent, [2, 3])
        self.assertEqual(behavior.sent, [DIRECTORY_CONFIG, SHARED, SHARED])
        task = engine.ledger.task(fixture.dataset, fixture.period)
        self.assertEqual((task["status"], task["reason"]), ("saved", "pages=3,records=42"))
        self.assertTrue(engine.ledger.consumed_identity(fixture.identity.key))

    async def test_four_step_review_can_settle_a_complete_snapshot(self):
        fixture = self.fixture(live_column=True)
        attempt, digest, _ = await self.record_four_step_original(fixture, total=1, rows=1)
        fixture.spec.source["decoder_contract"]["field_sets"].append(["informationId", "value"])
        fixture.spec.save()
        code, output, error = self.review(fixture, attempt, digest)
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(json.loads(output)["outcome"], "saved")
        with closing(Ledger(fixture.database, read_only=True)) as ledger:
            self.assertTrue(ledger.consumed_identity(fixture.identity.key))
            self.assertEqual(ledger.task(fixture.dataset, fixture.period)["status"], "saved")

    async def record_continuation_original(self, fixture, *, repeated=False, changed_total=False):
        self.configure_recollection(fixture)

        def answer(page):
            result = self.recollection_answer(fixture.dataset, page, total=21 + int(changed_total and page == 2),
                                              first_id=0 if repeated and page == 2 else None)
            if page == 2:
                result["data"]["list"][0]["author"] = "fixture"
            return result

        engine, gate, behavior = await self.bind_recollection(fixture, "same-round-continuation", answer)
        async with gate:
            await engine.tick()
            first = engine.ledger.last_attempt("collect")["id"]
            behavior.keep_mounted = True
            await engine.tick()
        self.assertEqual(behavior.sent, [DIRECTORY_CONFIG, SHARED, SHARED])
        attempt = engine.ledger.last_attempt("collect")
        self.assertEqual((attempt["outcome"], attempt["reason"]), ("failed", ownership.PENDING))
        kept, = engine.quarantine.records()
        digest = kept["sha256"]
        proof = ownership.wire_proof(engine.ledger, attempt["id"], digest)
        self.assertEqual(proof["configuration_attempt_id"], first)
        engine.release()
        fixture.spec.source["decoder_contract"]["field_sets"].append(["author", "guid", "informationId", "value"])
        fixture.spec.save()
        return attempt["id"], digest, proof

    def legacy_continuation_click(self, fixture, attempt, proof, events, *, before):
        # GATE-63 already logged the traced pager at selection, but the click
        # logged pre-flip readiness instead of the confirmed destination page.
        click, = (event for event in events if (event["event"], event.get("official_attempt_id"))
                  == ("production_explicit_click", attempt))
        self.assertEqual(click.pop("query_action_pager"), proof.pop("query_action_pager"))
        click["pager_state"] = before
        selected, = (event for event in events if (event["event"], event.get("official_attempt_id"))
                     == ("production_directory_target_selected", attempt))
        del selected["query_action_pager"]
        with closing(Ledger(fixture.database)) as ledger:
            ledger.db.execute("UPDATE production_directory_ownership SET proof_json=? WHERE attempt_id=?",
                              (canonical(proof).decode(), attempt))

    async def verify_offline_continuation_review(self, fixture, *, legacy=False):
        attempt, digest, proof = await self.record_continuation_original(fixture)
        if legacy:
            journal = fixture.instance / "evidence/production_requests.jsonl"
            events = list(map(json.loads, journal.read_text().splitlines()))
            self.legacy_continuation_click(fixture, attempt, proof, events, before={"page": 1, "size": 20})
            journal.write_text("\n".join(map(json.dumps, events)) + "\n")
        code, output, error = self.review(fixture, attempt, digest)
        self.assertEqual((code, error), (0, ""))
        result = json.loads(output)
        self.assertEqual((result["outcome"], result["page"], result["artifact_sha256"], result["four_step_receipt_sha256"]),
                         ("accepted_page", 2, digest, ownership.sha(canonical(proof))))
        self.assertTrue(ownership.is_digest(result["continuation_snapshot_sha256"]))
        fixture.state.remove("page_cursor")
        engine, gate, behavior = await self.bind_recollection(fixture, "reviewed-no-wire", lambda _: self.fail("unexpected query"))
        async with gate:
            await engine.tick()
            await engine.tick()
        self.assertEqual(behavior.sent, [])
        self.assertEqual(engine.ledger.task(fixture.dataset, fixture.period)["reason"], "pages=2,records=21")
        self.assertEqual(engine.ledger.last_attempt("collect")["id"], attempt)
        engine.release()

    async def test_offline_review_accepts_continued_page_with_earlier_configuration(self):
        for legacy in (False, True):
            with self.subTest(legacy=legacy), closing(self.fixture("HL088", live_column=True)) as fixture:
                await self.verify_offline_continuation_review(fixture, legacy=legacy)

    async def test_offline_continuation_review_refuses_wrong_run_mount_order_pager_or_prefix(self):
        for case in ("run", "mount", "time", "journal_time", "config_original", "click_page", "legacy_size",
                     "target_page", "repeated", "total"):
            with self.subTest(case=case), closing(self.fixture("HL088", live_column=True)) as fixture:
                attempt, digest, proof = await self.record_continuation_original(fixture, repeated=case == "repeated",
                                                                                changed_total=case == "total")
                journal = fixture.instance / "evidence/production_requests.jsonl"
                events = list(map(json.loads, journal.read_text().splitlines()))
                if case in ("run", "mount"):
                    key, alternate = {"run": ("configuration_run", "other-run"), "mount": ("mount_generation", "other-mount")}[case]
                    proof[key] = alternate
                    with closing(Ledger(fixture.database)) as ledger:
                        ledger.db.execute("UPDATE production_directory_ownership SET proof_json=? WHERE attempt_id=?",
                                          (canonical(proof).decode(), attempt))
                    for event in events:
                        if event.get("official_attempt_id") == attempt and key in event:
                            event[key] = alternate
                elif case == "time":
                    with closing(Ledger(fixture.database)) as ledger:
                        ledger.db.execute("UPDATE production_requests SET ended_at=ended_at+10 WHERE run=? AND sequence=?",
                                          (proof["configuration_run"], proof["configuration_sequence"]))
                elif case == "journal_time":
                    config, = (event for event in events if event["event"] == "production_directory_configuration_observed")
                    config["at"] = "2099-01-01T00:00:00+00:00"
                elif case == "config_original":
                    config_file = fixture.instance / "evidence" / ownership.CONFIGURATION_EVIDENCE / proof["configuration_response_sha256"]
                    config_file.write_bytes(config_file.read_bytes() + b" ")
                elif case == "legacy_size":
                    self.legacy_continuation_click(fixture, attempt, proof, events, before={"page": 1, "size": 50})
                elif case in ("click_page", "target_page"):
                    action = "production_explicit_click" if case == "click_page" else "production_target_selected"
                    match, = (e for e in events if (e["event"], e.get("official_attempt_id")) == (action, attempt))
                    match["query_action_pager" if case == "click_page" else "pager_state"] = {"page": 1, "size": 20}
                journal.write_text("\n".join(map(json.dumps, events)) + "\n")
                expected = {"config_original": "directory_ownership_configuration_original_unverified",
                            "repeated": "directory_snapshot_record_repeated", "total": "directory_snapshot_page_metadata_mismatch"}
                before = tree_sha(fixture.instance)
                self.assertEqual(self.review(fixture, attempt, digest), (2, "", f"error: {expected.get(case, ownership.FOUR_STEP_UNVERIFIED)}\n"))
                self.assertEqual(tree_sha(fixture.instance), before)

    async def test_four_step_review_refuses_incomplete_or_inconsistent_evidence(self):
        journal_cases = {"leaf": "production_navigation_intent", "configuration": "production_directory_configuration_observed",
                         "target": "production_directory_target_selected", "mount": "production_explicit_click"}
        for case in (*journal_cases, "model", "wire", "hash", "duplicate", "wrong column", "pagination"):
            with self.subTest(case=case), closing(self.fixture(live_column=True)) as fixture:
                attempt, digest, proof = await self.record_four_step_original(
                    fixture, dataset="HL081" if case == "wrong column" else None, rows=19 if case == "pagination" else 20)
                fixture.spec.source["decoder_contract"]["field_sets"].append(["informationId", "value"])
                fixture.spec.save()
                journal = fixture.instance / "evidence/production_requests.jsonl"
                events = list(map(json.loads, journal.read_text().splitlines()))
                expected = ownership.FOUR_STEP_UNVERIFIED
                if case in journal_cases:
                    if case == "mount":
                        event, = (event for event in events if event["event"] == journal_cases[case])
                        event["mount_generation"] = "another-mount"
                    else:
                        events = [event for event in events if event["event"] != journal_cases[case]]
                elif case in ("model", "duplicate", "wire"):
                    if case == "model":
                        del proof["query_model_sha256"]
                    elif case == "duplicate":
                        raw = canonical({"status": 0, "data": [{"guid": "column-HL082"}] * 2})
                        new_digest = ownership.sha(raw)
                        (fixture.instance / "evidence" / ownership.CONFIGURATION_EVIDENCE / new_digest).write_bytes(raw)
                        proof["configuration_response_sha256"] = new_digest
                        for event in events:
                            if event["event"] == "production_directory_target_selected":
                                event["configuration_response_sha256"] = new_digest
                            if event["event"] == "production_directory_configuration_observed":
                                event["response_sha256"] = new_digest
                        expected = "directory_ownership_configuration_column_unverified"
                    with closing(Ledger(fixture.database)) as ledger:
                        ledger.db.execute("UPDATE production_directory_ownership SET proof_json=? WHERE attempt_id=?",
                                          (canonical(proof).decode(), attempt))
                        if case == "wire":
                            ledger.db.execute("UPDATE production_requests SET http_status=201 WHERE run=? AND sequence=?",
                                              (proof["configuration_run"], proof["configuration_sequence"]))
                elif case == "hash":
                    (fixture.instance / "evidence" / ownership.CONFIGURATION_EVIDENCE /
                     proof["configuration_response_sha256"]).write_bytes(b"wrong bytes")
                    expected = "directory_ownership_configuration_original_unverified"
                elif case == "wrong column":
                    expected = ownership.PENDING
                else:
                    expected = "quarantined_answer_incomplete"
                journal.write_text("\n".join(map(json.dumps, events)) + "\n")
                code, _, error = self.review(fixture, attempt, digest)
                self.assertEqual(code, 2)
                self.assertIn(expected, error)
                self.assertFalse((fixture.instance / "operations.jsonl").exists())
                with closing(Ledger(fixture.database, read_only=True)) as ledger:
                    self.assertTrue(ledger.consumed_identity(fixture.identity.key))
                    self.assertFalse(ledger._table_exists("production_directory_ownership_reviews"))

    async def test_pinned_preparation_receipt_keeps_the_original_stage_and_error(self):
        for case in ("stale model", "begin denied", "mount not ready"):
            with self.subTest(case=case), closing(self.fixture(live_column=True)) as fixture:
                engine, gate, behavior = await self.bind_live_column(fixture)
                if case == "mount not ready":
                    async def select(request):
                        async with gate.navigation("leaf", request):
                            await behavior.leaf_wire()
                            raise Fault("heilongjiang_report_content_not_ready", "local", unsent=True)
                    engine.transport.native.select_frame = select
                else:
                    original_evaluate = gate.page.evaluate

                    async def evaluate(script, args=None):
                        if script != PINNED_CALL:
                            return await original_evaluate(script, args)
                        facts = {"mount_ready": True, "model_checked": True, "menu_matches_view": False,
                                 "loading_mask_visible": False, "component_elapsed_ms": 10_000,
                                 "menuId": "fixture-private-value", "token": "fixture-private-value"}
                        if case == "begin denied":
                            model = self.model(behavior)
                            sequence = await behavior.hook("ownership_configuration", model)
                            self.assertIsNone(await behavior.hook("ownership_begin", {**model, "configuration_sequence": sequence + 1}))
                            facts.update(menu_matches_view=True, ownership_begin_rejection="bridge_denied")
                        return facts
                    gate.page.evaluate = evaluate
                async with gate:
                    await engine.tick()
                self.assert_pending_without_target(fixture, engine)
                event, = self.evidence(fixture, "production_directory_preparation_failed")
                attempt = engine.ledger.last_attempt("collect")["id"]
                self.assertEqual(event["official_attempt_id"], attempt)
                facts = (event["preparation_stage"], event["preparation_code"], event["mount_ready"],
                         event["model_checked"], event["menu_matches_view"], event["configuration_bridge_returned"],
                         event["ownership_begin_called"], event["ownership_begin_accepted"], event["ownership_begin_rejection"])
                self.assertEqual(facts, {
                    "stale model": ("component_call", QUERY_HOOK_UNAVAILABLE, True, True, False, False, False, False, None),
                    "begin denied": ("component_call", QUERY_HOOK_UNAVAILABLE, True, True, True, True, True, False, "configuration_unverified"),
                    "mount not ready": ("leaf", "heilongjiang_report_content_not_ready", False, False, False, False, False, False, None),
                }[case])
                self.assertGreaterEqual(event["preparation_elapsed_ms"], event["preparation_stage_elapsed_ms"])
                self.assertNotIn("fixture-private-value", canonical(event).decode())
                self.assertEqual(behavior.sent, [DIRECTORY_CONFIG])

    async def test_leaf_selection_diagnostics_record_independent_readings(self):
        defaults = {"visible_target_component_count": 1, "component_view_id_matches_menu": True,
                    "tree_selection_matches_menu": True, "loading_mask_visible": False, "report_frame_unique": True}
        cases = ({"visible_target_component_count": 0, "component_view_id_matches_menu": None},
                 {"component_view_id_matches_menu": False}, {"tree_selection_matches_menu": False},
                 {"loading_mask_visible": True}, {"report_frame_unique": False})
        for overrides in cases:
            with self.subTest(overrides=overrides), closing(self.fixture("HL089", live_column=True)) as fixture:
                engine, gate, behavior = await self.bind_live_column(fixture)
                readings = {**defaults, **overrides}

                async def select(request):
                    async with gate.navigation("leaf", request):
                        await behavior.leaf_wire()
                        raise Fault("heilongjiang_report_selection_not_ready", "local", unsent=True, detail={
                            "pinned_preparation": {**readings, "viewId": "fixture-private-value",
                                                   "preparation_stage": "forged", "component_elapsed_ms": -1}})

                engine.transport.native.select_frame = select
                async with gate:
                    await engine.tick()
                self.assert_pending_without_target(fixture, engine)
                event, = self.evidence(fixture, "production_directory_preparation_failed")
                self.assertEqual((event["preparation_stage"], event["preparation_code"], event["ownership_begin_called"]),
                                 ("leaf", "heilongjiang_report_selection_not_ready", False))
                for key, value in readings.items():
                    if value is None:
                        self.assertNotIn(key, event)
                    else:
                        self.assertEqual((type(event[key]), event[key]), (type(value), value))
                self.assertNotIn("component_elapsed_ms", event)
                self.assertNotIn("fixture-private-value", canonical(event).decode())
                self.assertEqual(behavior.sent, [DIRECTORY_CONFIG])
                engine.release()

    async def test_disclosure_home_request_settles_only_the_unsent_leaf(self):
        with closing(self.fixture("HL220", live_column=True)) as fixture:
            engine, gate, behavior = await self.bind_live_column(fixture)
            gate.page.main_frame = gate.page
            home = next(path for path in HOME_PATHS if path.endswith("getLatest"))
            gate.dataset_paths.add(home)

            async def select(request):
                async with gate.navigation("leaf", request):
                    leaf = gate.disclosure_leaf = DisclosureLeaf(request, {"disclosure_tree_node_found": True,
                        "disclosure_tree_node_level": 3, "disclosure_ancestors_expanded": 2})
                    await behavior.leaf_wire()
                    await behavior.wire(home)  # No click yet.
                    self.assertFalse(leaf.home_request_seen)
                    leaf.clicking = True
                    other_frame = SimpleNamespace(url=gate.page.url, page=gate.page)
                    await behavior.wire(home, frame=other_frame)
                    self.assertFalse(leaf.home_request_seen)
                    denied = await behavior.wire(home)
                    self.assertEqual((denied.continue_calls, denied.abort_calls), (0, 1))
                    self.assertTrue(leaf.home_request_seen)
                    snapshot = {"visible_target_component_count": 0, "loading_mask_visible": False,
                                "report_frame_unique": True, "settled": True, "visible_view_component_counts": {"FixtureHome": 1}}
                    self.assertIsNone(leaf.mismatch(snapshot, quiet=True, now=0))
                    reason = leaf.mismatch(snapshot, quiet=True, now=.5)
                    self.assertEqual(reason, HOME_VIEW)
                    raise Fault(reason, "local", unsent=True, detail={"pinned_preparation": leaf.diagnostic()})

            engine.transport.native.select_frame = select
            async with gate:
                await engine.tick()
            self.assert_pending_without_target(fixture, engine)
            event, = self.evidence(fixture, "production_directory_preparation_failed")
            self.assertEqual((event["preparation_code"], event["preparation_stage"], event["disclosure_home_request_seen"]),
                             (HOME_VIEW, "leaf", True))
            self.assertEqual(event["visible_view_component_counts"], {"FixtureHome": 1})
            self.assertEqual(behavior.sent, [DIRECTORY_CONFIG])
            self.assertIsNone(gate.disclosure_leaf)
            engine.release()

    def test_disclosure_negative_mount_waits_for_selection_and_quiet(self):
        leaf = DisclosureLeaf({"path": SHARED})
        snapshot = {"visible_target_component_count": 0, "loading_mask_visible": False, "report_frame_unique": True,
                    "settled": True}
        self.assertIsNone(leaf.mismatch(snapshot, quiet=True, now=0))
        self.assertIsNone(leaf.mismatch(snapshot, quiet=True, now=100))  # Absence on its own proves nothing.
        snapshot["tree_selection_matches_menu"] = True
        self.assertIsNone(leaf.mismatch(snapshot, quiet=True, now=101))
        self.assertIsNone(leaf.mismatch(snapshot, quiet=False, now=104))
        self.assertIsNone(leaf.mismatch(snapshot, quiet=True, now=105))
        self.assertEqual(leaf.mismatch(snapshot, quiet=True, now=108), WRONG_VIEW)
        leaf.home_request_seen = True
        self.assertIsNone(leaf.mismatch({**snapshot, "loading_mask_visible": True}, quiet=True, now=120))
        self.assertIsNone(leaf.mismatch({**snapshot, "visible_target_component_count": 1}, quiet=True, now=121))

    def test_legacy_review_rejects_missing_circular_or_nonconfig_sources(self):
        fixture = self.fixture(live_column=True)
        answer = self.answer()
        attempt, digest = self.record_legacy_original(fixture, answer)
        # A matching array observed during a new attempt is still not the
        # independent, menu-bearing source required for the old original.
        raw = canonical({"status": 0, "data": [{"guid": "column-HL082"}]})
        current = fixture.instance / "evidence" / ownership.CONFIGURATION_EVIDENCE
        current.mkdir(parents=True)
        (current / ownership.sha(raw)).write_bytes(raw)
        self.assertIn("directory_ownership_column_source_required", self.review(fixture, attempt, digest)[2])
        same_endpoint = {"status": 0, "data": {"menuId": "HL082", "informationId": "column-HL082", "list": answer["data"]["list"]}}
        for body, reason in ((answer, "circular"), (same_endpoint, "unverified"),
                             ({"status": 0, "data": {"menuId": "HL081", "informationId": "column-HL082"}}, "unverified")):
            with self.subTest(reason=reason):
                self.declare(fixture, self.column_source(fixture, body))
                self.assertIn("directory_ownership_column_source_" + reason, self.review(fixture, attempt, digest)[2])
        self.assertFalse((fixture.instance / "operations.jsonl").exists())
        with closing(Ledger(fixture.database, read_only=True)) as ledger:
            self.assertEqual(ledger.task(fixture.dataset, fixture.period)["status"], "pending")
            self.assertTrue(ledger.consumed_identity(fixture.identity.key))
            self.assertEqual(ledger.attempts_since_handoff(), 1)

    def test_legacy_review_requires_current_field_contract_and_keeps_consumption(self):
        fixture = self.fixture(live_column=True)
        attempt, digest = self.record_legacy_original(fixture, self.answer())
        source = self.column_source(fixture, {"status": 0, "data": {"menuId": "HL082", "informationId": "column-HL082"}})
        self.declare(fixture, source, live_column=True)
        contract = fixture.spec.source["decoder_contract"]
        contract["shape"] = "records"
        contract["field_sets"] = [["informationId", "different"]]
        fixture.spec.save()
        self.assertIn(ownership.LEGACY_FIELDS_CHANGED, self.review(fixture, attempt, digest)[2])
        contract["field_sets"] = [["informationId", "value"]]
        fixture.spec.save()
        code, output, error = self.review(fixture, attempt, digest)
        self.assertEqual((code, error), (0, ""))
        result = json.loads(output)
        self.assertEqual((result["outcome"], result["artifact_sha256"], result["column_source_sha256"]),
                         ("saved", digest, source["sha256"]))
        with closing(Ledger(fixture.database, read_only=True)) as ledger:
            self.assertEqual(ledger.task(fixture.dataset, fixture.period)["status"], "saved")
            self.assertEqual(ledger.last_attempt("collect")["reason"], ownership.LEGACY_FIELDS_CHANGED)
            self.assertTrue(ledger.consumed_identity(fixture.identity.key))
            self.assertEqual(ledger.attempts_since_handoff(), 1)

    async def test_reviewed_legacy_first_page_resumes_without_sending_it_again(self):
        fixture = self.fixture()
        attempt, digest = self.record_legacy_original(fixture, self.answer(total=21, rows=20))
        config = {"status": 0, "data": {"menuId": "HL082", "informationId": "column-HL082"}}
        self.declare(fixture, self.column_source(fixture, config))
        fixture.spec.source["decoder_contract"]["shape"] = "records"
        fixture.spec.save()
        code, output, error = self.review(fixture, attempt, digest)
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(json.loads(output)["outcome"], "accepted_page")
        fixture.clock += 1
        engine, gate, behavior = await self.bind_pinned(fixture)
        from pmos.adapters import liaoning

        engine.decoder = liaoning
        behavior.leaf_wire = lambda: behavior.wire(DIRECTORY_CONFIG, payload=config)

        async def query():
            self.assertIs(await self.arm(behavior), True)
            self.assertEqual(behavior.last_request["args"][1], 2)
            answer = self.answer(page=2, total=21)
            answer["data"]["list"] = answer["data"].pop("records")
            await behavior.traced_wire(payload=answer)

        behavior.component_wire = query
        async with gate:
            await engine.tick()
            self.assertEqual(behavior.sent, [])
            await engine.tick()
        self.assertEqual(behavior.sent, [DIRECTORY_CONFIG, SHARED])
        task = engine.ledger.task(fixture.dataset, fixture.period)
        self.assertEqual((task["status"], task["reason"]), ("saved", "pages=2,records=21"))
