"""Exercise collection order on the real scheduler and ledger with fake site replies."""
from contextlib import closing
import unittest
from unittest.mock import AsyncMock, patch

from pmos.ledger import Ledger
from pmos.production import ProductionEngine
from pmos.state import LAST_PAGE_CURSOR, PAGE_CURSOR

from test_production_reopen import DAY, PREVIOUS, ProductionCollectionFixture

NODE, OTHER_NODE, THIRD_NODE, ORDINARY = "HL024", "HL025", "HL062", "HL022"
RECENT_EDGE, OLD_EDGE = "2026-11-23", "2026-11-22"
OLD = "2026-11-20"


class ScheduleFixture(ProductionCollectionFixture):
    def seed_choice(self, name, days=(PREVIOUS,)):
        (scope, _), = self.province.datasets()[name].scope_items()
        with closing(Ledger(self.database)) as ledger:
            ledger.seed(name, days, scope)
        return scope


class ScheduleTierTests(ScheduleFixture, unittest.IsolatedAsyncioTestCase):
    async def test_recent_registered_option_items_go_before_their_old_items(self):
        self.write_spec(ORDINARY, choices=("corridor",))
        self.write_spec("HL030", choices=("channel",))
        self.write_spec("HL061")
        self.handoff({ORDINARY: [], "HL030": [], "HL061": [DAY]})
        self.seed_choice(ORDINARY, (DAY, OLD))
        self.seed_choice("HL030", (PREVIOUS, OLD))

        for expected in (ORDINARY, "HL030", "HL061", ORDINARY, "HL030"):
            await self.tick(expected, rows=[])

        self.assertEqual(self.wire, [(ORDINARY, DAY, 1), ("HL030", PREVIOUS, 1), ("HL061", DAY, 1),
                                     (ORDINARY, OLD, 1), ("HL030", OLD, 1)])
        self.assertEqual(self.wire_choices, ["corridor", "channel", None, "corridor", "channel"])

    async def test_recent_window_boundary_is_inclusive_and_old_items_wait_for_unregistered_tables(self):
        self.write_spec(ORDINARY, choices=("corridor",))
        self.write_spec("HL061")
        self.handoff({ORDINARY: [], "HL061": [DAY]})
        self.seed_choice(ORDINARY, (RECENT_EDGE, OLD_EDGE))

        await self.tick(ORDINARY, rows=[])
        await self.tick("HL061", rows=[])
        await self.tick(ORDINARY, rows=[])
        self.assertEqual(self.wire, [(ORDINARY, RECENT_EDGE, 1), ("HL061", DAY, 1), (ORDINARY, OLD_EDGE, 1)])

    async def test_recent_window_also_applies_in_the_last_tier(self):
        self.write_spec(NODE, choices=("node",))
        self.write_spec(OTHER_NODE, choices=("other node",))
        self.write_spec(THIRD_NODE, choices=("third node",))
        self.handoff({NODE: [], OTHER_NODE: [], THIRD_NODE: []})
        self.seed_choice(NODE, (OLD,))
        self.seed_choice(OTHER_NODE, (RECENT_EDGE,))
        self.seed_choice(THIRD_NODE, (PREVIOUS,))

        for expected in (OTHER_NODE, THIRD_NODE, NODE):
            await self.tick(expected, rows=[])
        self.assertEqual(self.wire, [(OTHER_NODE, RECENT_EDGE, 1), (THIRD_NODE, PREVIOUS, 1), (NODE, OLD, 1)])

    async def test_default_only_fallback_runs_before_nodes_and_yields_to_new_ordinary_work(self):
        default, channel = "HL006", "HL030"
        self.write_spec(default, choices=("option",))
        self.write_spec(channel)
        self.write_spec(NODE, choices=("node",))
        self.handoff({default: [DAY, PREVIOUS], NODE: [], channel: [PREVIOUS]})
        self.seed_choice(default)
        self.seed_choice(NODE)

        await self.tick(default, rows=[{"value": 1}])
        await self.tick(channel, rows=[])
        await self.tick(default, rows=[])
        with closing(Ledger(self.database)) as ledger:
            ledger.seed(channel, [DAY])
        await self.tick(channel, rows=[])
        await self.tick(default, rows=[])
        await self.tick(NODE, rows=[])
        self.assertEqual(self.wire, [(default, PREVIOUS, 1), (channel, PREVIOUS, 1), (default, DAY, 1),
                                     (channel, DAY, 1), (default, PREVIOUS, 1), (NODE, PREVIOUS, 1)])
        self.assertEqual(self.wire_choices, ["option", None, None, None, None, "node"])

    async def test_default_recheck_and_cursor_stay_in_fallback(self):
        default = "HL009"
        self.write_spec(default, choices=("option",), automatic=True, paginated=True)
        self.write_spec(ORDINARY)
        self.handoff({default: [DAY], ORDINARY: []})
        for value in (1, 2):
            await self.tick(default, rows=[{"value": value}], total=2)
        self.set_time("2026-11-26T02:00:00")
        with closing(Ledger(self.database)) as ledger:
            ledger.seed(ORDINARY, [PREVIOUS])
        await self.tick(ORDINARY, rows=[])
        self.assertEqual(self.entries("production_early_rechecks")[0]["status"], "pending")
        await self.tick(default, rows=[{"value": 1}], total=2)
        self.assertEqual(self.state.read(LAST_PAGE_CURSOR)["page"], 2)
        self.assertIsNone(self.state.read(PAGE_CURSOR))
        with closing(Ledger(self.database)) as ledger:
            ledger.seed(ORDINARY, [DAY])
        await self.tick(ORDINARY, rows=[])
        self.assertEqual(self.state.read(LAST_PAGE_CURSOR)["page"], 2)
        await self.tick(default, rows=[{"value": 2}], total=2)
        self.assertEqual(self.entries("production_early_rechecks")[0]["status"], "unchanged")
        self.assertIsNone(self.state.read(LAST_PAGE_CURSOR))

    async def test_ordinary_includes_legacy_default_backfill_and_unregistered_scope(self):
        self.write_spec(NODE, choices=("node",))
        self.write_spec(OTHER_NODE, choices=("other node",))
        self.write_spec(THIRD_NODE, choices=("third node",))
        self.write_spec(ORDINARY, choices=("corridor",))
        self.write_spec("HL063", choices=("listed station",))
        self.handoff({NODE: [PREVIOUS], OTHER_NODE: [], THIRD_NODE: [], ORDINARY: [], "HL063": []})
        self.seed_choice(NODE, (DAY,))
        self.seed_choice(OTHER_NODE)
        self.seed_choice(THIRD_NODE)
        self.seed_choice(ORDINARY)
        self.seed_choice("HL063")
        self.state.write("backfill_before", {ORDINARY: DAY})
        self.state.write("priority_datasets", [{"dataset": NODE}])

        for expected in (NODE, "HL063", ORDINARY, NODE, OTHER_NODE, THIRD_NODE):
            await self.tick(expected, rows=[{"value": 1}])
        self.assertEqual(self.wire, [(NODE, PREVIOUS, 1), ("HL063", PREVIOUS, 1), (ORDINARY, PREVIOUS, 1),
                                     (NODE, DAY, 1), (OTHER_NODE, PREVIOUS, 1), (THIRD_NODE, PREVIOUS, 1)])
        self.assertEqual(self.wire_choices, [None, "listed station", "corridor", "node", "other node", "third node"])

    async def test_paused_cooling_and_not_yet_due_do_not_hide_fallback(self):
        self.write_spec(NODE, choices=("node",))
        self.write_spec(ORDINARY)
        self.write_spec("HL030")
        self.write_spec("HL003", lag=1)
        self.handoff({NODE: [], ORDINARY: [PREVIOUS], "HL030": [PREVIOUS], "HL003": [DAY]})
        self.seed_choice(NODE, (PREVIOUS, DAY, "2026-11-23"))
        expires = self.clock + 120
        paused = {"reason": "manual_hold", "status": "paused"}
        self.state.write("dataset_holds", {ORDINARY: {"reason": "unsent:component_missing", "status": "paused", "until": expires},
                                           "HL030": paused})

        await self.tick(NODE, rows=[])
        self.clock = expires - 1
        await self.tick(ORDINARY, rows=[])
        self.assertNotIn(ORDINARY, self.state.read("dataset_holds"))
        self.assertEqual(self.task("HL003", DAY)["status"], "pending")

        self.set_time("2026-11-26T00:00:00")
        await self.tick("HL003", rows=[])
        self.state.write("dataset_holds", {})
        await self.tick("HL030", rows=[])
        await self.tick(NODE, rows=[])
        self.assertEqual(self.wire, [(NODE, DAY, 1), (ORDINARY, PREVIOUS, 1), ("HL003", DAY, 1),
                                     ("HL030", PREVIOUS, 1), (NODE, PREVIOUS, 1)])

    async def test_normal_early_recheck_preempts_last_cursor_and_keeps_its_own_cursor(self):
        self.write_spec(NODE, choices=("node",), paginated=True)
        self.write_spec(ORDINARY, automatic=True, paginated=True)
        self.handoff({NODE: [], ORDINARY: [DAY]})
        node_scope = self.seed_choice(NODE)
        for value in (1, 2):
            await self.tick(ORDINARY, rows=[{"value": value}], total=2)
        with closing(Ledger(self.database)) as ledger:
            ledger.seed(ORDINARY, [PREVIOUS])
        self.state.write("dataset_holds", {ORDINARY: {"reason": "manual_hold", "status": "paused"}})
        await self.tick(NODE, rows=[{"value": 3}], total=2)
        legacy = self.state.read(LAST_PAGE_CURSOR)
        self.assertEqual(legacy["page"], 2)
        # Simulate the same cursor written by the running version before the upgrade.
        self.state.write(PAGE_CURSOR, legacy)
        self.state.remove(LAST_PAGE_CURSOR)

        self.set_time("2026-11-26T02:00:00")
        self.state.write("dataset_holds", {})
        await self.tick(ORDINARY, rows=[{"value": 1}], total=2)
        self.assertEqual(self.state.read(LAST_PAGE_CURSOR), legacy)
        self.assertEqual(self.state.read(PAGE_CURSOR)["page"], 2)
        await self.tick(ORDINARY, rows=[{"value": 2}], total=2)
        await self.tick(ORDINARY, rows=[{"value": 5}], total=1)
        await self.tick(NODE, rows=[{"value": 4}], total=2)
        self.assertEqual(self.wire, [(ORDINARY, DAY, 1), (ORDINARY, DAY, 2), (NODE, PREVIOUS, 1),
                                     (ORDINARY, DAY, 1), (ORDINARY, DAY, 2), (ORDINARY, PREVIOUS, 1), (NODE, PREVIOUS, 2)])
        self.assertEqual(self.entries("production_early_rechecks")[0]["status"], "unchanged")
        self.assertEqual(self.task(NODE, PREVIOUS, node_scope)["reason"], "pages=2,records=2")
        self.assertIsNone(self.state.read(PAGE_CURSOR))
        self.assertIsNone(self.state.read(LAST_PAGE_CURSOR))

    async def test_due_node_recheck_stays_in_last_tier(self):
        self.write_spec(NODE, choices=("node",), automatic=True)
        self.write_spec(ORDINARY)
        self.handoff({NODE: [], ORDINARY: []})
        self.seed_choice(NODE, (DAY,))
        await self.tick(NODE, rows=[{"value": 1}])
        with closing(Ledger(self.database)) as ledger:
            ledger.seed(NODE, [PREVIOUS])  # The older default task is still ordinary.
            ledger.seed(ORDINARY, [PREVIOUS])
        self.set_time("2026-11-26T02:00:00")
        await self.tick(NODE, rows=[])
        await self.tick(ORDINARY, rows=[])
        self.assertEqual(self.entries("production_early_rechecks")[0]["status"], "pending")
        await self.tick(NODE, rows=[{"value": 1}])
        self.assertEqual(self.wire, [(NODE, DAY, 1), (NODE, PREVIOUS, 1), (ORDINARY, PREVIOUS, 1), (NODE, DAY, 1)])
        self.assertEqual(self.wire_choices, ["node", None, None, "node"])

    async def test_existing_directory_queue_gets_its_turn_before_fallback(self):
        self.write_spec(NODE, choices=("node",))
        self.handoff({NODE: []})
        self.seed_choice(NODE)
        with patch.object(ProductionEngine, "_idle_collection", new_callable=AsyncMock, side_effect=[.2, None]):
            await self.tick(NODE, rows=[])
            self.assertEqual(self.wire, [])
            await self.tick(NODE, rows=[])
        self.assertEqual(self.wire, [(NODE, PREVIOUS, 1)])


class JilinScheduleTests(ScheduleFixture, unittest.IsolatedAsyncioTestCase):
    province_id = "jilin"

    def test_unregistered_province_checks_each_task_queue_once(self):
        self.write_spec(NODE)
        self.write_spec(ORDINARY)
        self.handoff({NODE: [], ORDINARY: []})
        engine = self.engine()
        specs = engine.collection_specs()
        with (patch.object(engine, "_next_pending_task", wraps=engine._next_pending_task) as pending,
              patch.object(engine.ledger, "next_date_scoped_task", wraps=engine.ledger.next_date_scoped_task) as date_scoped,
              patch("pmos.engine.period_options.enabled", side_effect=lambda spec: spec.id == ORDINARY)):
            task, missing = engine._next_in_tier(specs, last=False)
        self.assertIsNone(task)
        self.assertEqual(missing, set())
        self.assertEqual(pending.call_count, 1)
        self.assertEqual(date_scoped.call_count, 1)

    async def test_unregistered_fetch_template_missing_still_reaches_early_turn(self):
        fetch = "HL030"
        early = "HL061"
        self.write_spec(fetch)
        fetch_spec = self.province.datasets()[fetch]
        fetch_spec.request = {"transport": "fetch", "method": "POST", "path": fetch_spec.request["path"],
                              "template_body_set": {"date": "{date}"}}
        fetch_spec.save()
        self.write_spec(early)
        self.handoff({fetch: [], early: []})
        self.seed_choice(fetch, (DAY,))
        self.seed_choice(early, (OLD,))
        self.state.write("backfill_before", {fetch: DAY, early: DAY})

        await self.tick(early, rows=[])

        self.assertEqual(self.wire, [(early, OLD, 1)])

    async def test_unregistered_province_keeps_handoff_order(self):
        self.write_spec(NODE, choices=("synthetic choice",))
        self.write_spec(ORDINARY)
        self.handoff({NODE: [], ORDINARY: [PREVIOUS]})
        self.seed_choice(NODE)
        await self.tick(NODE, rows=[{"value": 1}])
        self.assertEqual(self.wire, [(NODE, PREVIOUS, 1)])
        self.assertEqual(self.wire_choices, ["synthetic choice"])
