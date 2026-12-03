"""Operator dataset pauses share the worker's state and keep existing reasons."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
import json
from threading import Event
from unittest.mock import patch

from pmos.ledger import Ledger
from pmos.production import DATASET_HELD
from pmos.state import StateStore
from test_production_review import APPROVAL, ProductionRouteFixture, ReviewFixture


REASON = "directory_owner_review"
UNSENT_REASON = "unsent:production_target_not_sent"


class OperatorHoldTests(ProductionRouteFixture):
    def test_release_all_clears_and_audits_only_matching_unsent_streaks(self):
        fixture = ReviewFixture(self, dataset="HL030")
        matching = (fixture.dataset, "HL042", "HL025")
        different = {"reason": "unsent:component_missing", "status": "paused"}
        holds = {name: {"reason": UNSENT_REASON, "status": "paused"} for name in matching}
        fixture.state.write("dataset_holds", {**holds, "HL051": different})
        remaining = {"HL051": 1, "HL052": 2}
        fixture.state.write("unsent_streaks", {fixture.dataset: 3, "HL042": 2, **remaining})

        code, out, error = fixture.invoke("release-hold", "--all", "--reason", UNSENT_REASON, "--approval", APPROVAL)
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(json.loads(out), {"released": list(matching), "reason": UNSENT_REASON})
        self.assertEqual(fixture.state.read("dataset_holds"), {"HL051": different})
        self.assertEqual(fixture.state.read("unsent_streaks"), remaining)
        events = [json.loads(line) for line in (fixture.state.root / "events.jsonl").read_text().splitlines()]
        self.assertEqual({row["dataset"]: row["unsent_streak_cleared"] for row in events
                          if row["phase"] == "dataset_released"}, {fixture.dataset: 3, "HL042": 2, "HL025": 0})

    def test_release_preserves_streak_for_other_reasons_and_jilin(self):
        for province, reason, status in (
            ("heilongjiang", "decoder_rejected", "quarantined"),
            ("heilongjiang", REASON, "paused"),
            ("jilin", UNSENT_REASON, "paused"),
        ):
            with self.subTest(province=province, reason=reason), closing(ReviewFixture(self, province)) as fixture:
                fixture.state.write("dataset_holds", {fixture.dataset: {"reason": reason, "status": status}})
                fixture.state.write("unsent_streaks", {fixture.dataset: 3})
                code, _, error = fixture.invoke("release-hold", fixture.dataset, "--reason", reason, "--approval", APPROVAL)
                self.assertEqual((code, error), (0, ""))
                self.assertEqual(fixture.state.read("dataset_holds"), {})
                self.assertEqual(fixture.state.read("unsent_streaks"), {fixture.dataset: 3})
                events = [json.loads(line) for line in (fixture.state.root / "events.jsonl").read_text().splitlines()]
                released, = (row for row in events if row["phase"] == "dataset_released")
                self.assertNotIn("unsent_streak_cleared", released)

    async def test_batch_pause_preserves_existing_reasons_and_works_with_worker_owned(self):
        for province in ("heilongjiang", "jilin"):
            with self.subTest(province=province), closing(ReviewFixture(self, province)) as fixture:
                other = "already_held"
                replace(fixture.spec, id=other, path=fixture.spec.path.with_name(other + ".json")).save()
                with closing(Ledger(fixture.database)) as ledger:
                    ledger.extend_scope([fixture.dataset, other], [], APPROVAL)
                existing = {"reason": "previous_review", "status": "quarantined", "attempt": 20}
                fixture.state.write("dataset_holds", {other: existing})
                engine, _, _ = await self.bind(fixture)
                engine.acquire()
                # Reject a malformed batch before applying any part of it.
                self.assertIn("hold_datasets_must_be_distinct_and_in_handoff_scope",
                              fixture.invoke("hold-dataset", f"{fixture.dataset},unknown", "--reason", REASON,
                                             "--approval", APPROVAL)[2])
                self.assertEqual(fixture.state.read("dataset_holds"), {other: existing})
                code, out, error = fixture.invoke("hold-dataset", f"{fixture.dataset},{other}", "--reason", REASON,
                                                   "--approval", APPROVAL)
                self.assertEqual((code, error), (0, ""))
                self.assertEqual(json.loads(out), {"held": [fixture.dataset], "already_held": {other: existing["reason"]},
                                                  "reason": REASON})
                self.assertEqual(fixture.state.read("dataset_holds")[other], existing)
                self.assertEqual(fixture.invoke("release-hold", fixture.dataset, "--reason", REASON,
                                                "--approval", APPROVAL)[0], 0)
                self.assertEqual(fixture.state.read("dataset_holds"), {other: existing})
                operations = [json.loads(line) for line in (fixture.instance / "operations.jsonl").read_text().splitlines()]
                self.assertEqual([(row["command"], row["approval"]) for row in operations],
                                 [("hold-dataset", APPROVAL), ("release-hold", APPROVAL)])
                engine.release()

    async def test_operator_edit_and_worker_edit_of_same_snapshot_are_serialized(self):
        fixture = ReviewFixture(self)
        state = fixture.state
        worker_read, allow_worker_write, operator_entered = Event(), Event(), Event()

        def worker():
            with state.edit_dataset_holds() as holds:
                worker_read.set()
                if not allow_worker_write.wait(5):
                    raise TimeoutError("worker synchronization")
                holds["worker_dataset"] = {"reason": "worker_review", "status": "paused"}

        class ObservedState(StateStore):
            def edit_dataset_holds(self):
                operator_entered.set()
                return super().edit_dataset_holds()

        with ThreadPoolExecutor(max_workers=2) as pool:
            work = pool.submit(worker)
            self.assertTrue(worker_read.wait(5))
            with patch("pmos.cli.StateStore", ObservedState):
                operator = pool.submit(fixture.invoke, "hold-dataset", fixture.dataset, "--reason", REASON,
                                       "--approval", APPROVAL)
                try:
                    self.assertTrue(operator_entered.wait(5))
                finally:
                    allow_worker_write.set()
                self.assertEqual(operator.result(timeout=5)[0], 0)
            work.result(timeout=5)
        self.assertEqual({name: row["reason"] for name, row in state.read("dataset_holds").items()},
                         {fixture.dataset: REASON, "worker_dataset": "worker_review"})

    async def test_pause_written_while_route_waits_refuses_the_unsent_target(self):
        fixture = ReviewFixture(self)
        engine, gate, behavior = await self.bind(fixture, navigation_probe=False)
        behavior.error = None

        async def call():
            async with gate._serial:
                waiting = asyncio.create_task(behavior.wire(fixture.path))
                await asyncio.sleep(0)
                self.assertIsNotNone(gate.target)
                self.assertFalse(gate.target_sent)
                self.assertEqual(fixture.invoke("hold-dataset", fixture.dataset, "--reason", REASON,
                                                "--approval", APPROVAL)[0], 0)
            route = await waiting
            self.assertEqual((route.continue_calls, route.abort_calls), (0, 1))

        behavior.component_wire = call
        async with gate:
            await engine.tick()
        attempt = engine.ledger.last_attempt("collect")
        self.assertEqual((attempt["outcome"], attempt["reason"]), ("not_sent", DATASET_HELD))
        self.assertEqual(engine.ledger.task(fixture.dataset, fixture.period)["status"], "pending")
        self.assertEqual(fixture.state.read("dataset_holds")[fixture.dataset]["reason"], REASON)
        self.assertIsNone(fixture.state.blocked())
