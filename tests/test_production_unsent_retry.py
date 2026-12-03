"""Registered preparation failures through the production worker and wire gate."""
import json
import unittest
from unittest.mock import patch

from pmos import cli, production
from pmos.faults import Fault
from pmos.production_unsent_retry import STATE
from observation_helpers import Request, Response, Route
from test_production import CODE as FIXTURE_REVISION
from test_production_reopen import APPROVAL, DAY, ProductionCollectionFixture, tree_sha

DATASET = "HL022"
CODE = "heilongjiang_report_content_not_ready"


async def not_ready(_gate, _request):
    raise Fault(CODE, "local")


class UnsentRetryTests(ProductionCollectionFixture, unittest.IsolatedAsyncioTestCase):
    def status(self):
        with patch.object(production.time, "time", return_value=self.clock):
            code, payload, error = self.invoke("status")
        self.assertEqual((code, error), (0, ""))
        entry, = json.loads(payload)["unsent_retries"]
        return entry

    def events(self, phase):
        lines = (self.instance / "state" / "events.jsonl").read_text(encoding="utf-8").splitlines()
        return [event for line in lines if (event := json.loads(line))["phase"] == phase]

    async def test_third_failure_still_cools_and_restarted_worker_respects_due_time(self):
        self.fixture(DATASET, [DAY])
        for n in range(1, 4):
            # The fixture creates a new owner/engine on every tick.
            await self.tick(DATASET, navigation=1, prepare=not_ready)
            self.assertEqual(self.task(DATASET, DAY)["status"], "pending")
            self.assertIsNone(self.state.read("unsent_streaks"))
            self.assertIsNone(self.state.read("dataset_holds"))
            entry = self.status()
            self.assertEqual((entry["dataset"], entry["code"], entry["beijing_date"], entry["attempt"], entry["used"],
                              entry["next_due_at"], entry["no_retry_reason"]),
                             (DATASET, CODE, DAY, n, n, self.clock + 600, None))
            await self.tick(DATASET, rows=[{"fixture": 1}])
            self.assertEqual(len(self.entries("attempts")), n)
            self.assertEqual(self.status(), entry)
            self.clock = entry["next_due_at"] - 1
        self.assertEqual(self.wire, [])
        self.assertEqual([(wire["path"], wire["charged"], wire["outcome"]) for wire in self.entries("production_requests")],
                         [("/fixture/navigation", 1, "finished")] * 3)
        await self.tick(DATASET, rows=[{"fixture": 1}])
        self.assertEqual(self.wire, [(DATASET, DAY, 1)])
        self.assertEqual(self.task(DATASET, DAY)["status"], "saved")
        self.assertEqual(self.status()["used"], 3)  # A success does not reset the day's budget.

    async def test_seventh_failure_alerts_and_beijing_midnight_restores_quota(self):
        self.fixture(DATASET, [DAY])
        self.set_time("2026-11-25T22:00:00")
        for n in range(1, 8):
            await self.tick(DATASET, prepare=not_ready)
            entry = self.status()
            self.assertEqual(entry["used"], min(n, 6))
            if n <= 6:
                self.clock = entry["next_due_at"] - 1
        self.set_time("2026-11-26T00:00:00")
        midnight = self.clock
        alert, = self.events("unsent_retry_daily_cap")
        self.assertEqual((alert["alert"], alert["dataset"], alert["beijing_date"], alert["attempt"],
                          alert["used"], alert["next_due_at"], alert["no_retry_reason"]),
                         (True, DATASET, DAY, 7, 6, midnight, "unsent_daily_cap:" + CODE))
        self.clock = midnight - 2
        await self.tick(DATASET, prepare=not_ready)
        self.assertEqual(len(self.entries("attempts")), 7)
        self.clock = midnight
        status = self.status()
        self.assertEqual((status["beijing_date"], status["used"], status["next_due_at"], status["no_retry_reason"]),
                         ("2026-11-26", 0, None, None))
        await self.tick(DATASET, prepare=not_ready)
        self.assertEqual((self.status()["used"], self.status()["attempt"]), (1, 8))
        self.assertEqual(self.status()["next_due_at"], self.clock + 600)

    async def test_quota_is_per_dataset(self):
        self.write_spec(DATASET)
        self.write_spec("HL030")
        self.handoff({DATASET: [DAY], "HL030": [DAY]})
        await self.tick(DATASET, prepare=not_ready)
        await self.tick("HL030", prepare=not_ready)
        self.assertEqual([(e["dataset"], e["used"]) for e in self.events("unsent_retry_scheduled")],
                         [(DATASET, 1), ("HL030", 1)])

    async def test_unregistered_failure_uses_existing_streak(self):
        self.fixture(DATASET, [DAY])
        for _ in range(3):
            await self.tick(DATASET, unsent=True)
            hold = self.state.read("dataset_holds")[DATASET]
            if until := hold.get("until"):
                self.clock = until - 1
        self.assertEqual(hold["reason"], "unsent:component_missing")
        self.assertNotIn("until", hold)
        self.assertEqual(self.state.read("unsent_streaks"), {DATASET: 3})
        self.assertIsNone(self.state.read(STATE))

    async def test_released_unsent_hold_gets_two_cooldowns_before_pausing_again(self):
        dataset = "HL030"
        reason = "unsent:production_target_not_sent"
        self.fixture(dataset, [DAY])
        self.state.write("dataset_holds", {dataset: {"reason": reason, "status": "paused", "streak": 3}})
        self.state.write("unsent_streaks", {dataset: 3})

        with patch.object(cli, "_adapting_code_revision", return_value=(FIXTURE_REVISION, "release")):
            code, _, error = self.invoke("release-hold", dataset, "--reason", reason, "--approval", APPROVAL)
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(self.state.read("dataset_holds"), {})
        self.assertEqual(self.state.read("unsent_streaks"), {})
        released, = self.events("dataset_released")
        self.assertEqual((released["dataset"], released["unsent_streak_cleared"]), (dataset, 3))

        for streak in (1, 2, 3):
            await self.tick(dataset, unsent=True)
            hold = self.state.read("dataset_holds")[dataset]
            self.assertEqual((hold["reason"], hold["streak"]), ("unsent:component_missing", streak))
            self.assertEqual(self.state.read("unsent_streaks"), {dataset: streak})
            if streak < 3:
                self.assertEqual(hold["until"], self.clock + 600)
                self.clock = hold["until"] - 1  # tick advances the fixture clock by one second
            else:
                self.assertNotIn("until", hold)
        self.assertEqual(self.wire, [])
        self.assertEqual(self.task(dataset, DAY)["status"], "pending")

    async def assert_refused(self, reason):
        self.fixture(DATASET, [DAY])
        async def inconsistent_receipt(gate, request):
            db, attempt = gate.engine.ledger.db, gate.attempt
            if reason == "identity_consumed":
                dataset, period, scope, started = db.execute(
                    "SELECT dataset,period,scope,started_at FROM attempts WHERE id=?", (attempt,)).fetchone()
                prior = db.execute("INSERT INTO attempts(kind,dataset,period,scope,started_at,finished_at,outcome) "
                                   "VALUES('collect',?,?,?,?,?,'success')",
                                   (dataset, period, scope, started, started)).lastrowid
                db.execute("INSERT INTO attempt_identities SELECT ?,identity_key,identity_json FROM attempt_identities "
                           "WHERE attempt_id=?", (prior, attempt))
            else:
                sent = reason == "target_sent"
                db.execute("INSERT INTO production_requests VALUES(?,1,?,?,?,1,?,'POST',?,?,NULL)",
                           (gate.log.run, attempt, self.clock, self.clock if sent else None,
                            "finished" if sent else "pending", request["path"] if sent else "/fixture/navigation",
                            200 if sent else None))
            # Model a page helper's unsent flag disagreeing with the ledger.
            raise Fault(CODE, "local", unsent=True)

        await self.tick(DATASET, prepare=inconsistent_receipt)
        entry = self.status()
        self.assertEqual((entry["no_retry_reason"], entry["used"], entry["next_due_at"]), (reason, 0, None))
        self.assertEqual(len(self.events("unsent_retry_refused")), 1)

    async def test_charged_target_keeps_identity_consumed(self):
        await self.assert_refused("target_sent")
        self.assertEqual(self.entries("attempts")[0]["outcome"], "unknown")
        self.assertEqual(self.state.blocked()["reason"], "observation_unknown_request")

    async def test_unsettled_route_keeps_identity_consumed(self):
        await self.assert_refused("request_evidence_unproved")
        self.assertEqual(self.entries("attempts")[0]["outcome"], "unknown")
        self.assertEqual(self.state.blocked()["reason"], "observation_unknown_request")

    async def test_consumed_identity_uses_existing_hold(self):
        await self.assert_refused("identity_consumed")
        self.assertEqual(self.state.read("dataset_holds")[DATASET]["reason"], "unsent:" + CODE)
        self.assertEqual(self.state.read("unsent_streaks"), {DATASET: 1})

    async def test_tolerated_navigation_business_code_refuses_retry(self):
        self.fixture(DATASET, [DAY])

        async def tolerated(gate, request):
            async with gate.navigation("leaf", request):
                nav = Request(gate.origin + "/fixture/navigation", response=Response(payload={"status": 500, "data": []}))
                nav.frame = gate.page
                nav.answer.headers = {"content-type": "application/json"}
                await gate.handle(Route(nav))
            await not_ready(gate, request)

        await self.tick(DATASET, prepare=tolerated)
        self.assertEqual(self.status()["no_retry_reason"], "navigation_business_error")
        self.assertIsNone(self.state.blocked())
        self.assertEqual(self.state.read("unsent_streaks"), {DATASET: 1})

    async def assert_protection(self, reason, *, http=200, business=0):
        self.fixture(DATASET, [DAY])
        async def protected(gate, request):
            async with gate.navigation("leaf", request):
                nav = Request(gate.origin + "/fixture/navigation", response=Response(status=http, payload={"status": business}))
                nav.frame = gate.page
                nav.answer.headers = {"content-type": "application/json"}
                await gate.handle(Route(nav))
            if reason == "observation_captcha":
                gate.page.flags["captcha"] = True
            await not_ready(gate, request)

        await self.tick(DATASET, prepare=protected)
        self.assertEqual(self.state.blocked()["reason"], reason)
        self.assertIsNone(self.state.read(STATE))

    async def test_http_412_still_blocks(self):
        await self.assert_protection("observation_http_412", http=412)

    async def test_http_429_still_blocks(self):
        await self.assert_protection("observation_http_429", http=429)

    async def test_captcha_still_blocks(self):
        await self.assert_protection("observation_captcha")

    async def test_business_authentication_failure_still_blocks(self):
        await self.assert_protection("observation_business_unauthenticated", business=401)

    async def test_early_recheck_reuses_source_after_cooldown_and_only_sends_once(self):
        self.fixture(DATASET, [DAY], automatic=True)
        await self.tick(DATASET, rows=[{"fixture": 1}])
        old = self.task(DATASET, DAY)
        before = tree_sha(self.instance / "original")
        source, = self.entries("production_early_rechecks")
        self.set_time("2026-11-26T02:00:00")
        await self.tick(DATASET, navigation=1, prepare=not_ready)
        pending, = self.entries("production_early_rechecks")
        self.assertEqual((pending["status"], pending["due_at"], pending["source_attempt_id"]),
                         ("pending", self.clock + 600, source["source_attempt_id"]))
        self.assertEqual(self.entries("production_settled_recollection_attempts"), [])
        self.assertEqual(self.entries("attempts")[-1]["outcome"], "not_sent")
        self.assertEqual(self.task(DATASET, DAY), old)
        self.assertEqual(tree_sha(self.instance / "original"), before)
        await self.tick(DATASET, rows=[{"fixture": 2}])
        self.assertEqual(len(self.wire), 1)
        self.clock = pending["due_at"] - 1
        await self.tick(DATASET, rows=[{"fixture": 2}])
        self.assertEqual(self.wire, [(DATASET, DAY, 1)] * 2)
        self.assertEqual(self.entries("production_early_rechecks")[0]["status"], "replaced")
        self.assertEqual(self.entries("production_settled_recollection_attempts")[0]["source_attempt_id"],
                         source["source_attempt_id"])

    async def test_early_recheck_with_a_sent_page_keeps_both_claims(self):
        self.fixture(DATASET, [DAY], automatic=True, paginated=True)
        for value in (1, 2):
            await self.tick(DATASET, rows=[{"fixture": value}], total=2)
        old = self.task(DATASET, DAY)
        self.set_time("2026-11-26T02:00:00")
        await self.tick(DATASET, rows=[{"fixture": 3}], total=2)
        await self.tick(DATASET, prepare=not_ready)
        self.assertEqual(self.entries("production_early_rechecks")[0]["status"], "not_sent")
        self.assertEqual(self.status()["no_retry_reason"], "early_recheck_permission_spent")
        self.assertEqual(len(self.entries("production_settled_recollection_attempts")), 2)
        self.assertEqual(self.task(DATASET, DAY), old)
        self.assertEqual([p for _, _, p in self.wire], [1, 2, 1])

    async def test_early_recheck_can_requeue_with_retained_empty_original(self):
        self.fixture(DATASET, [DAY], automatic=True)
        await self.tick(DATASET, rows=[])
        old = self.task(DATASET, DAY)
        self.set_time("2026-11-26T02:00:00")
        await self.tick(DATASET, prepare=not_ready)
        pending, = self.entries("production_early_rechecks")
        self.assertEqual((pending["status"], pending["due_at"]), ("pending", self.clock + 600))
        self.assertEqual(self.task(DATASET, DAY), old)

    async def test_early_recheck_refuses_to_requeue_when_original_changes(self):
        self.fixture(DATASET, [DAY], automatic=True)
        await self.tick(DATASET, rows=[{"fixture": 1}])
        old = self.task(DATASET, DAY)
        source, = (self.instance / "original" / DATASET / DAY).glob("*.json")
        changed = source.with_suffix(".tmp")
        changed.write_bytes(b"{}")
        changed.replace(source)
        self.set_time("2026-11-26T02:00:00")
        await self.tick(DATASET, prepare=not_ready)
        self.assertEqual(self.status()["no_retry_reason"], "early_recheck_original_changed")
        self.assertEqual(self.entries("production_early_rechecks")[0]["status"], "not_sent")
        self.assertEqual(len(self.entries("production_settled_recollection_attempts")), 1)
        self.assertEqual(self.task(DATASET, DAY), old)


class JilinUnsentRetryTest(ProductionCollectionFixture, unittest.IsolatedAsyncioTestCase):
    province_id = "jilin"

    async def test_retry_code_is_not_registered_for_jilin(self):
        self.fixture("JL022", [DAY])

        async def known_unsent(_gate, _request):
            raise Fault(CODE, "local", unsent=True)

        await self.tick("JL022", prepare=known_unsent)
        self.assertEqual(self.state.read("unsent_streaks"), {"JL022": 1})
        self.assertIsNone(self.state.read(STATE))
