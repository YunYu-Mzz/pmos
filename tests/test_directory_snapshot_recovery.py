"""Preserve historical first pages and collect a separately authorized snapshot."""
from contextlib import closing
from datetime import date, datetime, timedelta
import fcntl
import json
from types import SimpleNamespace
from unittest.mock import patch

from pmos import periods, production_directory_evidence as evidence, production_directory_recollect as recollect
from pmos import production_directory_snapshot as snapshot, production_ownership as ownership
from pmos import production_quarantine as quarantine
from pmos.adapters import liaoning
from pmos.archive import Archive
from pmos.contracts import canonical
from pmos.engine import task_identity
from pmos.ledger import Ledger
from pmos.production_accounting import ProductionLog
from pmos.production_candidates import SCHEMA as CANDIDATE_SCHEMA
from pmos.production_navigation_inspection import REQUESTS
from pmos.province_registry import GateRegistration, registration
from pmos.faults import Fault
from pmos.sampling_decoders import load_decoder
from pmos.state import PAGE_CURSOR
import test_directory_ownership as pinned_fixtures
from test_production_review import ACCOUNT, APPROVAL, DIRECTORY_CONFIG


DAY = date(2026, 11, 27)
RUN = "a" * 32
TARGET = pinned_fixtures.SHARED
MENU_SHA = "a" * 64


class DirectorySnapshotRecoveryTests(pinned_fixtures.QueryHookFixture):
    # Share the existing synthetic production hook/pager; no production or
    # candidate outcomes are stubbed out in the worker.
    declare = pinned_fixtures.ResponsePinnedTests.declare
    model_digest = staticmethod(pinned_fixtures.ResponsePinnedTests.model_digest)
    column_digest = staticmethod(pinned_fixtures.ResponsePinnedTests.column_digest)
    answer = staticmethod(pinned_fixtures.ResponsePinnedTests.answer)
    configuration = staticmethod(pinned_fixtures.ResponsePinnedTests.configuration)
    model = pinned_fixtures.ResponsePinnedTests.model
    arm = pinned_fixtures.ResponsePinnedTests.arm
    bind_pinned = pinned_fixtures.ResponsePinnedTests.bind_pinned
    bind_live_column = pinned_fixtures.ResponsePinnedTests.bind_live_column
    bind_recollection = pinned_fixtures.ResponsePinnedTests.bind_recollection
    recollection_answer = pinned_fixtures.ResponsePinnedTests.recollection_answer
    placeholder_answer = pinned_fixtures.ResponsePinnedTests.placeholder_answer

    def fixture(self, dataset="HL081"):
        fixture = pinned_fixtures.ResponsePinnedTests.fixture(self, dataset, live_column=True)
        pinned_fixtures.ResponsePinnedTests.configure_recollection(self, fixture)
        fixture.spec.source.update(menu_path=["综合披露", "Fixture", dataset], menu_identity_sha256=MENU_SHA)
        fixture.spec.source["decoder_contract"]["profile"] = "directory"
        fixture.spec.request["prepare"][0]["args"].update(component="operationOrganizationQuery", queryText="查 询")
        fixture.spec.save()
        fixture.resources.enter_context(patch.object(GateRegistration, "plan", new=lambda _, spec: {
            "dataset": spec.id, "entry": spec.request["frame"], "query_hook": True, "disclosure": True,
            "menu_sha256": MENU_SHA, "path": ["disclosure", "Fixture", spec.id], "binding": spec.request["prepare"][0]["args"]}))
        fixture.resources.enter_context(patch.object(periods, "today", return_value=DAY))
        fixture.clock = datetime(2026, 11, 24, 12, tzinfo=periods.CHINA).timestamp()
        fixture.state.write("dataset_holds", {dataset: {"status": "paused", "reason": "fixture_review", "source": "operator"}})
        return fixture

    def old_home(self, fixture, *, empty=False, legacy_success=False):
        data = {"pageNum": 1, "pageSize": 20, "total": 0, "list": None} if empty else self.recollection_answer(
            fixture.dataset, 1, total=27)["data"]
        raw = canonical({"status": 0, "message": "", "data": data})
        reason = None if empty else ownership.LEGACY_FIELDS_CHANGED
        with closing(Ledger(fixture.database, clock=lambda: fixture.clock)) as ledger:
            attempt = ledger.begin("collect", fixture.dataset, fixture.period, "p0001", identity=fixture.identity)
            log = ProductionLog(ledger, "historical")
            log.attempt = attempt
            log.append({"event": "business_request", "sequence": 1, "method": "POST", "path": TARGET})
            log.append({"event": "business_response", "sequence": 1, "outcome": "finished", "http_status": 200})
            outcome = "success" if legacy_success else "empty" if empty else "failed"
            ledger.finish(attempt, outcome, reason=reason, http_status=200, business_status="0")
            if empty:
                ledger.settle_task(fixture.dataset, fixture.period, "empty", reason="verified_empty_listing")
            spooled = empty or legacy_success
            original = Archive(fixture.instance / ("responses" if spooled else "quarantine"), fixture.province.id)
            fields = {"outcome": "saved" if legacy_success else "empty"} if spooled else {"reason": reason}
            stored = original.store(fixture.dataset, fixture.period, raw, ".json" if spooled else ".bin",
                                    scope=f"attempt_{attempt}", **fields)
            path = original.root / stored["path"]
            return attempt, stored["sha256"], path

    def candidate(self, fixture, *, total, reported_column=None):
        """Persist the existing evidence format with two finished native routes."""
        root = fixture.instance / "evidence" / "directory_inspections" / RUN
        root.mkdir(parents=True)
        when = datetime(2026, 11, 26, 12, tzinfo=periods.CHINA)
        start, end = when.isoformat(), (when + timedelta(seconds=10)).isoformat()
        with closing(Ledger(fixture.database, read_only=True)) as formal:
            handoff = formal.handoff()
            plan = evidence.plan_directory_evidence(registration(fixture.province.id), fixture.province.datasets(),
                                                   fixture.dataset, handoff, formal, fixture.state)
        intent = {"mode": evidence.MODE, "at": start, "province": fixture.province.id, "account_alias": ACCOUNT,
                  "run": RUN, "max_requests": 25, "require_ready_portal": True, "approval": APPROVAL,
                  "handoff_receipt_sha256": handoff["receipt_sha256"], "targets": [plan.receipt()]}
        raw = canonical(intent)
        intent_sha = ownership.sha(raw)
        (root / "intent.json").write_bytes(raw)

        def original(value, sequence):
            body = canonical(value)
            digest = ownership.sha(body)
            path = root / (digest + ".json")
            path.write_bytes(body)
            return {"sequence": sequence, "sha256": digest, "bytes": len(body), "original": path.relative_to(fixture.instance).as_posix(),
                    "http_status": 200, "business_status": 0, "document_sha256": "b" * 64}

        config = original({"status": 0, "message": "", "data": [{"guid": "column-" + fixture.dataset}]}, 1)
        match = {"index": 0, "guid_sha256": self.column_digest(fixture.dataset)}
        config.update(mount="c" * 32, rows=1, candidates=[match], match=match)
        count = min(20, total)
        rows = [{"guid": f"candidate-only-{i}", "informationId": reported_column or "column-" + fixture.dataset,
                 "value": i} for i in range(count)]
        target = original({"status": 0, "message": "", "data": {"pageNum": 1, "pageSize": 20, "list": rows, "total": total}}, 3)
        target.update(model={"mount": config["mount"], "model_sha256": self.model_digest(fixture.dataset), "page": 1,
                             "size": 20, "member_type_sha256": None}, configuration_sequence=1,
                      request_body_sha256="d" * 64, data_null=False, source_page=1, source_size=20, source_total=total,
                      rows=count, rows_matching_configuration=count, row_field="informationId",
                      row_values=[{"sha256": match["guid_sha256"], "indexes": list(range(count)), "other_datasets": []}])
        routes = [{"sequence": seq, "request_number": number, "dataset": fixture.dataset, "stage": stage, "category": category,
                   "method": "POST", "path": path, "at": (when + timedelta(seconds=seq)).isoformat(),
                   "ended_at": (when + timedelta(seconds=seq + 1)).isoformat() if number else None, "redirected": 0,
                   "outcome": "finished" if number else "not_sent", "reason": None if number else evidence.REASON + "target_not_armed",
                   "http_status": 200 if number else None}
                  for seq, number, stage, category, path in ((1, 1, "leaf", "configuration", DIRECTORY_CONFIG),
                    (2, None, "leaf", "target", TARGET), (3, 2, evidence.QUERY, "target", TARGET))]
        result = {"mode": evidence.MODE, "run": RUN, "receipt_sha256": intent_sha, "max_requests": 25,
                  "started_at": start, "finished_at": end, "receipt": (root / "receipt.json").relative_to(fixture.instance).as_posix(),
                  "menu": plan.receipt(), "outcome": "rows_bound", "reason": None, "targets_sent": 1, "requests_reserved": 2,
                  "requests": routes, "configuration": [config], "target": target, "block": None,
                  "navigation": {"disclosure_tree_node_found": True}}
        result_raw = canonical(result)
        (root / "receipt.json").write_bytes(result_raw)
        with closing(Ledger(root / "routes.sqlite3")) as log, log.db:
            log.db.execute(CANDIDATE_SCHEMA)
            log.db.execute(REQUESTS)
            log.db.execute("INSERT INTO production_candidate_runs VALUES(?,?,?,?,?)",
                           (RUN, raw.decode(), intent_sha, when.timestamp() + 10, result_raw.decode()))
            for row in routes:
                log.db.execute("INSERT INTO production_candidate_navigation_requests VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                               (RUN, *row.values()))
        return ownership.sha(result_raw), target["sha256"]

    @staticmethod
    def authorize(fixture, attempt, source, result, day=DAY):
        return fixture.invoke("recover-directory-snapshot", str(attempt), "--date", day.isoformat(), "--source-sha256", source,
                              "--evidence-run", RUN, "--result-sha256", result, "--approval", APPROVAL)

    def stage(self, fixture, *, total, empty=False, reported_column=None):
        attempt, digest, original = self.old_home(fixture, empty=empty)
        result, candidate_sha = self.candidate(fixture, total=total, reported_column=reported_column)
        return attempt, digest, original, result, candidate_sha

    async def test_two_old_home_types_authorize_and_collect_current_four_step_snapshots(self):
        for dataset, total, empty in (("HL081", 27, False), ("HL234", 3, True)):
            with self.subTest(dataset=dataset), closing(self.fixture(dataset)) as fixture:
                attempt, digest, original, result, candidate_sha = self.stage(fixture, total=total, empty=empty)
                with closing(Ledger(fixture.database)) as ledger:
                    old_task = dict(ledger.task(dataset, fixture.period))
                    old_attempt = dict(ledger.last_attempt("collect"))
                    old_budget = ledger.attempts_since_handoff()
                code, output, error = self.authorize(fixture, attempt, digest, result)
                self.assertEqual((code, error), (0, ""))
                grant = json.loads(output)
                self.assertEqual((grant["source"]["disposition"], grant["source"]["task_status"], grant["candidate"]["observed_total"]),
                                 ("evidence_insufficient", old_task["status"], total))
                self.assertIn(dataset, fixture.state.read("dataset_holds"))
                with closing(Ledger(fixture.database)) as ledger:
                    period = DAY.isoformat()
                    self.assertEqual(ledger.task(dataset, period)["reason"], snapshot.AUTHORIZED)
                    self.assertEqual(ledger.attempts_since_handoff(), old_budget)
                    saved_grant = ledger.db.execute(f"SELECT receipt_json FROM {snapshot.TABLE}").fetchone()[0]
                    self.assertEqual(json.loads(saved_grant), grant)
                self.assertIn("already_authorized", self.authorize(fixture, attempt, digest, result)[2])
                self.assertEqual(fixture.invoke("release-hold", dataset, "--reason", "fixture_review", "--approval", APPROVAL)[0], 0)
                # An old warm cursor must not win over the new period.
                fixture.state.write(PAGE_CURSOR, {"dataset": dataset, "period": fixture.period, "scope": "", "page": 1})
                engine, gate, behavior = await self.bind_recollection(fixture, "fresh", lambda n: self.recollection_answer(dataset, n, total=total))
                async with gate:
                    pages = [1] if empty else [1, 2]
                    for number in pages:
                        await engine.tick()
                        if number < len(pages):
                            self.assertEqual(engine.ledger.task(dataset, period)["status"], "pending")
                    await engine.tick()  # Never selects the old pending home again.
                self.assertEqual(behavior.pages, pages)
                self.assertEqual(behavior.sent.count(TARGET), len(pages))
                self.assertIsNone(engine.state.blocked())
                task = engine.ledger.task(dataset, period)
                self.assertEqual((task["status"], task["reason"]), ("saved", f"pages={len(pages)},records={total}"))
                self.assertEqual(dict(engine.ledger.task(dataset, fixture.period)), old_task)
                self.assertEqual(dict(engine.ledger.db.execute("SELECT * FROM attempts WHERE id=?", (attempt,)).fetchone()), old_attempt)
                self.assertTrue(engine.ledger.consumed_identity(fixture.identity.key))
                self.assertEqual(ownership.sha(original.read_bytes()), digest)
                archived = engine.archive.records()
                self.assertEqual([row["records"] for row in archived], [3] if empty else [20, 7])
                self.assertNotIn(candidate_sha, {row["sha256"] for row in archived})
                for number, record in enumerate(archived, 1):
                    identity = task_identity(fixture.province.id, ACCOUNT, fixture.spec, period, "", page=number)
                    entry = engine.ledger.db.execute("SELECT attempt_id FROM attempt_identities WHERE identity_key=?", (identity.key,)).fetchone()
                    proof = ownership.wire_proof(engine.ledger, entry[0], record["sha256"])
                    self.assertEqual((proof["mode"], proof["menu_sha256"], proof["response_column_sha256"], proof["configuration_path"]),
                                     (ownership.RESPONSE_PINNED, MENU_SHA, self.column_digest(dataset), DIRECTORY_CONFIG))
                    if number > 1:
                        self.assertEqual(proof["query_pager"], {"page": number, "size": 20})

    def test_legacy_success_requires_the_exact_verified_empty_task_and_original(self):
        for mismatch in (None, "task reason", "positive total"):
            with self.subTest(mismatch=mismatch), closing(self.fixture("HL234")) as fixture:
                attempt, digest, original = self.old_home(fixture, empty=mismatch != "positive total", legacy_success=True)
                with closing(Ledger(fixture.database)) as ledger:
                    ledger.settle_task(fixture.dataset, fixture.period, "empty", reason=(
                        "unproved" if mismatch == "task reason" else "verified_empty_listing"))
                    old_task = dict(ledger.task(fixture.dataset, fixture.period))
                    old_attempt = dict(ledger.last_attempt("collect"))
                    budget = ledger.attempts_since_handoff()
                result, _ = self.candidate(fixture, total=3)
                code, output, error = self.authorize(fixture, attempt, digest, result)
                with closing(Ledger(fixture.database)) as ledger:
                    if mismatch:
                        self.assertEqual(code, 2)
                        self.assertIn(snapshot.UNVERIFIED, error)
                        self.assertIsNone(ledger.task(fixture.dataset, DAY.isoformat()))
                    else:
                        self.assertEqual((code, error), (0, ""))
                        source = json.loads(output)["source"]
                        self.assertEqual((source["outcome"], source["task_reason"], source["disposition"]),
                                         ("success", "verified_empty_listing", "evidence_insufficient"))
                        self.assertEqual(ledger.task(fixture.dataset, DAY.isoformat())["reason"], snapshot.AUTHORIZED)
                    self.assertEqual(dict(ledger.task(fixture.dataset, fixture.period)), old_task)
                    self.assertEqual(dict(ledger.last_attempt("collect")), old_attempt)
                    self.assertEqual(ledger.attempts_since_handoff(), budget)
                self.assertEqual(ownership.sha(original.read_bytes()), digest)

    async def test_accept_new_snapshot_page_two_with_retained_configuration_and_no_resend(self):
        placeholder = "heilongjiang_disclosure_later_page_placeholder_unreviewed"

        def decode(raw, contract):
            if contract["request_page"] == 2 and not contract.get("reviewed_page_two_placeholders"):
                raise Fault(placeholder, "site_data")
            return liaoning.decode(raw, contract)

        try:
            decoder = load_decoder("heilongjiang")
        except ValueError as error:
            if str(error) != "sampling_decoder_unavailable:heilongjiang":
                raise
            decoder = SimpleNamespace(decode=decode)
        with closing(self.fixture()) as fixture:
            source, old_sha, _, evidence_sha, _ = self.stage(fixture, total=27)
            self.assertEqual(self.authorize(fixture, source, old_sha, evidence_sha)[0], 0)
            fixture.state.write("dataset_holds", {})
            engine, gate, behavior = await self.bind_recollection(fixture, "authorized-snapshot",
                lambda page: self.placeholder_answer(fixture.dataset, page, total=27))
            engine.decoder = decoder
            period = DAY.isoformat()
            async with gate:
                await engine.tick()
                first = engine.ledger.last_attempt("collect")["id"]
                behavior.keep_mounted = True
                await engine.tick()
            self.assertEqual(behavior.sent, [DIRECTORY_CONFIG, TARGET, TARGET])
            attempt = engine.ledger.last_attempt("collect")["id"]
            isolated, = (row for row in engine.quarantine.records() if row["scope"] == f"attempt_{attempt}")
            self.assertEqual(isolated["decoder_reason"], placeholder)
            proof = ownership.wire_proof(engine.ledger, attempt, isolated["sha256"])
            self.assertEqual(proof["configuration_attempt_id"], first)
            self.assertEqual(engine.ledger.task(fixture.dataset, period)["reason"], snapshot.AUTHORIZED)
            engine.release()

            fixture.spec.source["decoder_contract"]["reviewed_page_two_placeholders"] = True
            fixture.spec.save()
            with patch.object(quarantine, "load_decoder", return_value=decoder):
                fixture.spec.source["diagnosis"] = "unexpected_spec_change"
                fixture.spec.save()
                rejected = fixture.invoke("review-directory-ownership", str(attempt), "--decision", "accept",
                    "--source-sha256", isolated["sha256"], "--approval", APPROVAL)
                self.assertEqual(rejected[0], 2)
                self.assertIn(recollect.SPEC_CHANGED, rejected[2])
                del fixture.spec.source["diagnosis"]
                fixture.spec.save()
                code, output, error = fixture.invoke("review-directory-ownership", str(attempt), "--decision", "accept",
                    "--source-sha256", isolated["sha256"], "--approval", APPROVAL)
            self.assertEqual((code, error), (0, ""))
            result = json.loads(output)
            self.assertEqual((result["outcome"], result["page"], result["artifact_sha256"]),
                             ("accepted_page", 2, isolated["sha256"]))
            self.assertEqual(result["four_step_receipt_sha256"], ownership.sha(canonical(proof)))
            self.assertTrue(ownership.is_digest(result["continuation_snapshot_sha256"]))

            fixture.state.remove(PAGE_CURSOR)
            engine, gate, behavior = await self.bind_recollection(fixture, "restart-after-review", lambda _: self.fail("target replayed"))
            engine.decoder = decoder
            async with gate:
                # The accepted bytes can be settled after the authorized day.
                with patch.object(periods, "today", return_value=DAY + timedelta(days=1)):
                    await engine.tick()
                    await engine.tick()
            self.assertEqual(behavior.sent, [])
            self.assertEqual(engine.ledger.last_attempt("collect")["id"], attempt)
            task = engine.ledger.task(fixture.dataset, period)
            self.assertEqual((task["status"], task["reason"]), ("saved", "pages=2,records=27"))

    async def test_new_snapshot_refuses_drift_and_a_sent_page_is_not_reissued(self):
        for mode in ("total changed", "duplicate record", "stale day", "midnight before wire", "restart after archive"):
            with self.subTest(mode=mode), closing(self.fixture()) as fixture:
                attempt, digest, original, result, _ = self.stage(fixture, total=27)
                self.assertEqual(self.authorize(fixture, attempt, digest, result)[0], 0)
                fixture.state.write("dataset_holds", {})

                def response(page):
                    return self.recollection_answer(fixture.dataset, page, total=28 if page == 2 and mode == "total changed" else 27,
                                                    first_id=0 if page == 2 and mode == "duplicate record" else None)

                engine, gate, behavior = await self.bind_recollection(fixture, "fresh", response)
                query = behavior.component_wire

                async def after_midnight():
                    with patch.object(periods, "today", return_value=DAY + timedelta(days=1)):
                        await query()

                if mode == "midnight before wire":
                    behavior.component_wire = after_midnight
                async with gate:
                    with patch.object(periods, "today", return_value=DAY + timedelta(days=1) if mode == "stale day" else DAY):
                        await engine.tick()
                    if mode == "restart after archive":
                        # SQLite already consumed p0001. Losing the cursor can
                        # resume the proved page without another request.
                        engine.state.remove(PAGE_CURSOR)
                        engine._directory_snapshot_prefix = None
                        await engine.tick()
                    if mode in ("restart after archive", "total changed", "duplicate record"):
                        await engine.tick()
                    await engine.tick()
                expected = 0 if mode in ("stale day", "midnight before wire") else 2
                self.assertEqual(behavior.sent.count(TARGET), expected, behavior.sent)
                task = engine.ledger.task(fixture.dataset, DAY.isoformat())
                if mode == "restart after archive":
                    self.assertEqual((task["status"], task["reason"]), ("saved", "pages=2,records=27"))
                else:
                    self.assertEqual((task["status"], task["reason"]), ("failed", recollect.DRIFT))
                self.assertIsNone(engine.state.blocked())
                self.assertEqual(ownership.sha(original.read_bytes()), digest)

    def test_refusal_leaves_ledger_and_originals_intact(self):
        for mode in ("wrong result hash", "wrong source hash", "wrong rows", "wrong date", "worker active", "changed spec"):
            with self.subTest(mode=mode), closing(self.fixture()) as fixture:
                attempt, digest, original, result, _ = self.stage(fixture, total=27,
                    reported_column="wrong-column" if mode == "wrong rows" else None)
                if mode == "changed spec":
                    fixture.spec.source["diagnosis"] = "change_after_candidate"
                    fixture.spec.save()
                before = fixture.database.read_bytes()
                with fixture.worker.open("rb") as lock:
                    if mode == "worker active":
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    code, _, error = self.authorize(fixture, attempt, "e" * 64 if mode == "wrong source hash" else digest,
                                                    "e" * 64 if mode == "wrong result hash" else result,
                                                    DAY - timedelta(days=1) if mode == "wrong date" else DAY)
                self.assertEqual(code, 2, error)
                self.assertEqual(fixture.database.read_bytes(), before)
                self.assertEqual(ownership.sha(original.read_bytes()), digest)
                self.assertFalse((fixture.instance / "operations.jsonl").exists())
