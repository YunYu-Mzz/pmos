"""A user-approved first period for a dataset added after the handoff (Anhui 2026-11-25).

The standard-delivery catalog already holds the legacy archive's originals of 47 sampled Anhui reports up to
their last legacy day, but this ledger never imported them, so a scope extension would seed every period from
2026-01-01 again. ``seed_from`` in the extension plan starts such a dataset at the given period.
"""
import json
from argparse import Namespace

from pmos import cli
from pmos.state import StateStore

from test_scope_extension import DAYS, Fixture


class SeedFrom(Fixture):
    def plan(self, **extra):
        path = self.tmp.path / "plan.json"
        path.write_text(json.dumps({"order": ["load", "export", "native"], "seeded": ["export", "native"], **extra}),
                        encoding="utf-8")
        return path

    def test_the_engine_seeds_from_the_given_period_only(self):
        engine = self.engine()
        engine.ledger.extend_scope(["load", "export", "native"], ["export", "native"], "同意")
        engine.state.write("seed_from", {"native": DAYS[1]})
        engine.seed()

        def seeded(name):
            return sorted(r["period"] for r in engine.ledger.db.execute("SELECT period FROM tasks WHERE dataset=?", (name,)))
        self.assertEqual(seeded("native"), [DAYS[1]], "legacy covered the newest day; the start drops the older ones")
        self.assertEqual(seeded("export"), sorted(DAYS[1:]), "no start: every open period, as before")

    def test_the_plan_records_the_start_with_the_users_words(self):
        cli.cmd_extend_scope(self.province, Namespace(plan=self.plan(seed_from={"native": DAYS[1]}), approval="开始"))
        state = StateStore(self.province.instance() / "state")
        self.assertEqual(state.read("seed_from"), {"native": DAYS[1]})
        events = (self.province.instance() / "state" / "events.jsonl").read_text(encoding="utf-8")
        self.assertIn("seed_from_set", events)
        self.assertIn("开始", events)

    def test_a_start_outside_the_seeded_set_or_in_the_wrong_shape_is_refused_before_anything_changes(self):
        for starts in ({"load": DAYS[1]}, {"native": "2026-11"}, {"native": 20261101}, {"unknown": DAYS[1]}):
            with self.assertRaisesRegex(ValueError, "seed_from_invalid"):
                cli.cmd_extend_scope(self.province, Namespace(plan=self.plan(seed_from=starts), approval="开始"))
        self.assertEqual(self.engine().ledger.handoff()["seeded"], [], "nothing was extended")
        self.assertIsNone(StateStore(self.province.instance() / "state").read("seed_from"))
