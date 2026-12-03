"""Replay a dated empty list across scopes, using only synthetic browser routes."""
from contextlib import closing
from dataclasses import replace
import hashlib
import json
import shutil
import subprocess
import unittest

from pmos.browser.option_list_mount import OPTION_LIST_MOUNT_JS
from pmos.engine import task_identity
from pmos.ledger import Ledger
from pmos.province_registry import OPTION_LIST_EMPTY_FAULT
from test_production_review import ACCOUNT, OPTION_LIST, PERIOD, PREPARE_SCRIPT, ProductionRouteFixture, ReviewFixture


class OptionListMountTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "offline DOM fixture requires Node")
    def test_probe_distinguishes_date_control_remount_and_document(self):
        fixture = "const probe = eval(" + json.dumps(OPTION_LIST_MOUNT_JS) + ");\n" + r"""
            const assert = require('node:assert/strict');
            const node = () => ({isConnected: true, getClientRects: () => [1], closest: () => null});
            const input = {...node(), name: '日期', value: '2026-11-20', getAttribute: () => null};
            const select = {$options: {name: 'ElSelect'}, $el: node()};
            const owner = {$options: {name: 'Report'}, $el: node(), $children: [select]};
            const button = {...node(), textContent: '查 询', __vue__: owner};
            const makeDocument = () => ({querySelectorAll: selector =>
              selector === '*' ? [button] : selector.startsWith('button') ? [button] : [input]});
            global.document = makeDocument();
            global.location = {href: 'https://example.invalid/report'};
            global.getComputedStyle = () => ({visibility: 'visible'});
            const read = generation => probe({queryText: '查 询', dateLabels: ['日期'], period: '2026-11-20', generation});
            assert.deepEqual(read('initial'), {mount: 'initial', date_matches: true});
            assert.deepEqual(read('ignored'), {mount: 'initial', date_matches: true});
            input.value = '2026-11-21';
            assert.deepEqual(read('ignored'), {mount: 'initial', date_matches: false});
            select.$el = node();
            assert.deepEqual(read('remounted'), {mount: 'remounted', date_matches: false});
            global.document = makeDocument();
            assert.deepEqual(read('new-document'), {mount: 'new-document', date_matches: false});
        """
        result = subprocess.run(["node"], input=fixture, text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)


class EmptyOptionListReuseTests(ProductionRouteFixture):
    async def bind_list(self, fixture, *, run="dated-empty-list", scoped=True):
        fixture.spec.request["prepare"][0]["args"].update(periodKind="day", queryText="查询", dateLabels=["日期"])
        if scoped:
            options = fixture.add_options()
        else:
            fixture.spec.save()
            options = fixture.spec.scope_items()
        engine, gate, behavior = await self.bind(fixture, run=run, navigation_probe=False)
        engine.policy = replace(engine.policy, response_interval_seconds=0)
        gate.interval = 0
        behavior.preparation_path, behavior.error = OPTION_LIST, OPTION_LIST_EMPTY_FAULT
        behavior.prepare_count, behavior.applied_date = 0, None
        behavior.mount, behavior.navigate = "a" * 32, False
        page, native = gate.page, engine.transport.native
        page.main_frame = page
        page.on, page.remove_listener = page.context.on, page.context.remove_listener
        evaluate = page.evaluate

        async def select_frame(request):
            if behavior.navigate:
                async with gate.navigation("leaf", request):
                    pass  # A cached portal tab can be reselected without making a request.
            return page

        async def observe(script, args=None):
            if script == OPTION_LIST_MOUNT_JS:
                return {"mount": behavior.mount, "date_matches": behavior.applied_date == args["period"]}
            if script == PREPARE_SCRIPT:
                behavior.prepare_count += 1
                behavior.applied_date = args["preparePeriod"]
            return await evaluate(script, args)

        native.select_frame, page.evaluate = select_frame, observe
        return engine, gate, behavior, [scope for scope, _ in options]

    @staticmethod
    def list_events(gate):
        return [e for e in map(json.loads, gate.log.path.read_text().splitlines())
                if e["event"] in ("production_option_list_source", "production_option_list_reused")]

    async def test_three_options_reuse_one_empty_list_and_review_reopens_only_one(self):
        fixture = ReviewFixture(self, periods=[], dataset="HL051", list_mount=True)
        engine, gate, behavior, scopes = await self.bind_list(fixture)
        ledger = engine.ledger
        for scope in scopes:
            ledger.seed(fixture.dataset, [PERIOD], scope)
        async with gate:
            for _ in scopes:
                await engine.tick()
        self.assertEqual((behavior.sent, behavior.prepare_count), ([OPTION_LIST], 1))
        attempts = ledger.db.execute("SELECT * FROM attempts WHERE kind='collect' ORDER BY id").fetchall()
        self.assertEqual([(a["outcome"], a["reason"]) for a in attempts], [("not_sent", OPTION_LIST_EMPTY_FAULT)] * 3)
        self.assertEqual(engine.dataset_holds(), {})
        self.assertIsNone(fixture.state.blocked())
        for scope in scopes:
            task = ledger.task(fixture.dataset, PERIOD, scope)
            identity = task_identity(fixture.province.id, ACCOUNT, fixture.spec, PERIOD, scope)
            self.assertEqual((task["status"], task["reason"], task["artifact_sha256"]), ("deferred", "option_list_empty", None))
            self.assertFalse(ledger.consumed_identity(identity.key))
        wire, = ledger.db.execute("SELECT * FROM production_requests")
        self.assertEqual((wire["attempt_id"], wire["path"], wire["charged"], wire["http_status"]),
                         (attempts[0]["id"], OPTION_LIST, 1, 200))
        stored = list(ledger.db.execute("SELECT * FROM production_option_list_deferrals ORDER BY attempt_id"))
        digest = stored[0]["response_sha256"]
        self.assertEqual([row["attempt_id"] for row in stored], [a["id"] for a in attempts])
        self.assertEqual({(row["request_run"], row["request_sequence"], row["response_sha256"]) for row in stored},
                         {(wire["run"], wire["sequence"], digest)})
        raw = fixture.instance / "evidence" / digest
        self.assertEqual(hashlib.sha256(raw.read_bytes()).hexdigest(), digest)
        source, *reuses = self.list_events(gate)
        self.assertEqual((source["official_attempt_id"], source["option_list_empty"], source["request_period"]),
                         (attempts[0]["id"], True, PERIOD))
        for received, attempt in zip(reuses, attempts[1:], strict=True):
            self.assertEqual(received["event"], "production_option_list_reused")
            self.assertEqual((received["official_attempt_id"], received["source_attempt_id"], received["source_run"],
                              received["source_sequence"], received["response_sha256"], received["mount_generation"]),
                             (attempt["id"], attempts[0]["id"], wire["run"], wire["sequence"], digest, source["mount_generation"]))
        engine.release()

        fixture.attempt = attempts[1]["id"]
        original = gate.log.path.read_text()
        altered = {**reuses[0], "mount_generation": "0" * 32}
        gate.log.path.write_text(original.replace(json.dumps(reuses[0]), json.dumps(altered)))
        self.assertNotEqual(gate.log.path.read_text(), original)
        self.assertEqual(fixture.review("retry"), (2, "", "error: review_request_evidence_mismatch\n"))
        gate.log.path.write_text(original)
        code, output, error = fixture.review("retry")
        self.assertEqual((code, error), (0, ""))
        reviewed = json.loads(output)["reviewed"]
        self.assertEqual((reviewed["source_attempt_id"], reviewed["source_run"], reviewed["source_sequence"], reviewed["response_sha256"]),
                         (attempts[0]["id"], wire["run"], wire["sequence"], digest))
        with closing(Ledger(fixture.database, read_only=True)) as ledger:
            self.assertEqual([ledger.task(fixture.dataset, PERIOD, a["scope"])["status"] for a in attempts],
                             ["deferred", "pending", "deferred"])

    async def test_date_navigation_mount_and_missing_body_require_a_fresh_list(self):
        for changed in ("date", "date_control", "mount", "navigate", "framenavigated", "body"):
            with self.subTest(changed=changed), closing(ReviewFixture(self, periods=[], dataset="HL051", list_mount=True)) as fixture:
                engine, gate, behavior, scopes = await self.bind_list(fixture)
                ledger = engine.ledger
                ledger.seed(fixture.dataset, [PERIOD], scopes[0])
                async with gate:
                    await engine.tick()
                    first, = self.list_events(gate)
                    second_day = "2026-11-19" if changed == "date" else PERIOD
                    if changed == "date_control":
                        behavior.applied_date = None
                    elif changed == "mount":
                        behavior.mount = "b" * 32
                    elif changed == "navigate":
                        behavior.navigate = True
                    elif changed == "framenavigated":
                        gate.page.context.emit("framenavigated", gate.page)
                    elif changed == "body":
                        (fixture.instance / "evidence" / first["response_sha256"]).unlink()
                    ledger.seed(fixture.dataset, [second_day], scopes[1])
                    await engine.tick()
                self.assertEqual((behavior.sent, behavior.prepare_count), ([OPTION_LIST, OPTION_LIST], 2))
                self.assertEqual([event["event"] for event in self.list_events(gate)], [first["event"]] * 2)
                self.assertEqual(ledger.task(fixture.dataset, second_day, scopes[1])["reason"], "option_list_empty")
                self.assertIsNone(fixture.state.blocked())

    async def test_wrong_dated_list_does_not_create_a_source(self):
        fixture = ReviewFixture(self, periods=[], dataset="HL051", list_mount=True)
        engine, gate, behavior, scopes = await self.bind_list(fixture)
        engine.ledger.seed(fixture.dataset, [PERIOD], scopes[0])
        behavior.preparation_date = "2026-11-19"
        async with gate:
            await engine.tick()
        self.assertEqual(behavior.sent, [OPTION_LIST])
        self.assertEqual(self.list_events(gate), [])
        self.assertEqual(engine.ledger.task(fixture.dataset, PERIOD, scopes[0])["status"], "pending")

    async def test_default_first_empty_list_is_reused_before_scoped_preparation(self):
        fixture = ReviewFixture(self, periods=[], dataset="HL051", list_mount=True)
        fixture.spec.request["prepare"][0]["args"]["dateOptionValueField"] = "name"
        engine, gate, behavior, scopes = await self.bind_list(fixture)
        period = "2026-10-04"
        behavior.applied_date = "2026-10-05"
        engine.ledger.seed(fixture.dataset, [period])
        engine.ledger.seed(fixture.dataset, [period], scopes[0])
        async with gate:
            await engine.tick()
            first = engine.ledger.last_attempt("collect")
            self.assertEqual((first["scope"], first["reason"]), ("", OPTION_LIST_EMPTY_FAULT))
            # On the already applied date the native change handler does not
            # issue another list. Its preparation would time out unconfirmed.
            behavior.preparation_path = None
            behavior.error = "heilongjiang_query_option_list_not_confirmed"
            await engine.tick()
        second = engine.ledger.last_attempt("collect")
        self.assertEqual((second["scope"], second["reason"]), (scopes[0], OPTION_LIST_EMPTY_FAULT))
        self.assertEqual((behavior.sent, behavior.prepare_count), ([OPTION_LIST], 1))
        source, reused = self.list_events(gate)
        self.assertEqual((source["official_attempt_id"], reused["source_attempt_id"]), (first["id"], first["id"]))
        self.assertEqual(reused["official_attempt_id"], second["id"])
        self.assertEqual(engine.dataset_holds(), {})
        self.assertIsNone(fixture.state.blocked())
        engine.release()
        fixture.attempt = second["id"]
        self.assertEqual(fixture.review("retry")[0], 0)
