"""Jilin's runtime isolation of one exact task after a sampling handoff."""
from contextlib import closing
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from pmos import production
from pmos.contracts import TaskIdentity, canonical
from pmos.engine import collection_page_scope, document_identity, task_identity
from pmos.ledger import Ledger
from sampling_helpers import DECODER, profile
from test_production import ACCOUNT, TRIAL, approve, sample, sample_instance, set_production


class ConsumedFallbackTests(unittest.IsolatedAsyncioTestCase):
    async def fixture(self, *, retained_page=True, scoped=False, file_alias=False):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        root = Path(scratch.name)
        province, plan = profile(root, pages=(1,) if retained_page else (3,), scoped=scoped, coverage_fixture=scoped)
        kept = await sample(province, plan, root, total=3)
        self.assertTrue(kept["completed_all"])
        spec = province.datasets()["fixture"]
        scope = spec.scope_items()[0][0]
        identity = (TaskIdentity("jilin", ACCOUNT, "outside", {"kind": "snapshot", "anchor": "undated"},
                                 {"file_id": "synthetic-file"}, operation="attachment") if file_alias else
                    task_identity("jilin", ACCOUNT, spec, TRIAL, scope, page=2))
        with closing(Ledger(sample_instance(province, root) / "ledger.sqlite3")) as sampling:
            attempt = sampling.begin("sample", identity.dataset, TRIAL,
                                     collection_page_scope(scope, 2) if not file_alias else "file", identity=identity)
            sampling.finish(attempt, "failed" if not file_alias else "unknown")
        set_production(province)
        env = patch.dict(os.environ, PMOS_DATA=str(root / "production"))
        env.start()
        self.addCleanup(env.stop)
        approve(province, root, 15)
        engine = production.ProductionEngine(province, ACCOUNT, DECODER)
        self.addCleanup(engine.release)
        engine.acquire()
        spec = province.datasets()["fixture"]
        engine.transport = SimpleNamespace(ready=lambda _: True, send=AsyncMock(side_effect=AssertionError("unexpected send")))
        return engine, spec, scope, f"sample-attempt:{attempt}"

    def formal_page(self, engine, spec, scope, page, outcome, *, wire, path=None):
        """Install durable formal attempt and request facts after an interrupted earlier run."""
        identity = engine.task_identity(spec, TRIAL, scope, page=page)
        with engine.ledger.db as db:
            db.execute("BEGIN IMMEDIATE")
            attempt = db.execute(
                "INSERT INTO attempts(kind,dataset,period,scope,started_at,finished_at,outcome,http_status) "
                "VALUES('collect',?,?,?,?,?,?,?)",
                (spec.id, TRIAL, collection_page_scope(scope, page), 10, 20, outcome,
                 200 if outcome in ("success", "empty") else None)).lastrowid
            db.execute("INSERT INTO attempt_identities VALUES(?,?,?)", (attempt, identity.key, canonical(identity.document()).decode()))
            if wire:
                db.execute("INSERT INTO production_requests VALUES('fixture',?,?,12,15,1,?,'POST',?,?,NULL)",
                           (attempt, attempt, wire, path or spec.request["path"], 200 if wire == "finished" else None))
        return attempt

    async def test_retained_first_page_and_failed_second_page_isolate_only_exact_scope(self):
        engine, spec, scope, source = await self.fixture(scoped=True)
        engine.ledger.seed(spec.id, [TRIAL], "another-scope")
        await engine.collect(spec, TRIAL, scope)
        self.assertEqual(engine.state.read("page_cursor")["page"], 2)
        first = engine.archive.records(spec.id)[0]
        await engine.tick()
        task = engine.ledger.task(spec.id, TRIAL, scope)
        self.assertEqual((task["status"], task["reason"]), ("failed", "isolated:consumed_identity_requires_review"))
        self.assertEqual(engine.ledger.task(spec.id, TRIAL, "another-scope")["status"], "pending")
        self.assertIsNone(engine.state.blocked())
        self.assertIsNone(engine.state.read("page_cursor"))
        notice = engine.state.read("isolated_items")[-1]
        self.assertEqual((notice["legacy_key"], notice["page"], notice["pages_saved"]), (source, 2, 1))
        self.assertEqual(engine.archive.records(spec.id), [first])
        self.assertFalse(engine.ledger.db.execute("SELECT 1 FROM attempts").fetchone())
        self.assertFalse(engine.ledger.db.execute("SELECT 1 FROM production_requests").fetchone())
        engine.transport.send.assert_not_awaited()

    async def test_verified_formal_earlier_page_permits_isolation(self):
        engine, spec, scope, _ = await self.fixture(retained_page=False)
        attempt = self.formal_page(engine, spec, scope, 1, "success", wire="finished")
        engine.responses.store(spec.id, TRIAL,
                               b'{"status":0,"data":{"current":1,"size":1,"records":[{"x":1}],"total":3}}',
                               ".bin", scope=f"attempt_{attempt}")
        await engine.collect(spec, TRIAL, scope)
        await engine.tick()
        self.assertIsNone(engine.state.blocked())
        self.assertEqual(engine.ledger.task(spec.id, TRIAL, scope)["status"], "failed")
        self.assertEqual(engine.ledger.db.execute("SELECT COUNT(*) FROM production_requests").fetchone()[0], 1)
        engine.transport.send.assert_not_awaited()

    async def test_formal_unknown_on_target_page_still_blocks(self):
        engine, spec, scope, _ = await self.fixture()
        self.formal_page(engine, spec, scope, 2, "unknown", wire="unknown")
        await engine.collect(spec, TRIAL, scope)
        await engine.tick()
        self.assertEqual(engine.state.blocked()["reason"], production.CONSUMED_QUERY)
        self.assertEqual(engine.ledger.task(spec.id, TRIAL, scope)["status"], "pending")
        self.assertIsNone(engine.state.read("isolated_items"))
        engine.transport.send.assert_not_awaited()

    async def test_unconfirmed_companion_on_earlier_page_prevents_isolation(self):
        engine, spec, scope, _ = await self.fixture(retained_page=False)
        attempt = self.formal_page(engine, spec, scope, 1, "success", wire="finished")
        engine.ledger.db.execute("INSERT INTO production_requests VALUES('companion',1,?,12,15,1,'unknown','POST',"
                                 "'/fixture-dictionary',NULL,NULL)", (attempt,))
        engine.responses.store(spec.id, TRIAL,
                               b'{"status":0,"data":{"current":1,"size":1,"records":[{"x":1}],"total":3}}',
                               ".bin", scope=f"attempt_{attempt}")
        await engine.collect(spec, TRIAL, scope)
        await engine.tick()
        self.assertEqual(engine.state.blocked()["reason"], production.CONSUMED_QUERY)
        self.assertEqual(engine.ledger.task(spec.id, TRIAL, scope)["status"], "pending")
        engine.transport.send.assert_not_awaited()

    async def test_legacy_file_alias_isolates_only_one_attachment(self):
        engine, spec, _, source = await self.fixture(file_alias=True)
        spec.documents = {"record_only": False}
        item = {"record_id": "fixture", "period": TRIAL, "scope": "file-one", "attachment": {"id": "synthetic-file"}}
        other = {**item, "scope": "file-two", "attachment": {"id": "different-file"}}
        engine.ledger.put_listing(spec.id, [item["record_id"]], [item, other])
        identity = document_identity("jilin", ACCOUNT, spec, item)
        self.assertFalse(engine.ledger.consumed_identity(identity.key))
        self.assertTrue(engine.ledger.consumed_file(identity.file_key))
        await engine.collect(spec, TRIAL, item["scope"])
        row = engine.ledger.task(spec.id, TRIAL, item["scope"])
        self.assertEqual((row["status"], row["reason"]), ("failed", "isolated:consumed_file_requires_review"))
        self.assertEqual(engine.ledger.task(spec.id, TRIAL, other["scope"])["status"], "pending")
        self.assertEqual(engine.state.read("isolated_items")[-1]["legacy_key"], source)
        self.assertIsNone(engine.state.blocked())
        engine.transport.send.assert_not_awaited()
