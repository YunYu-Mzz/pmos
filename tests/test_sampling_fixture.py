"""Run bounded sampling with real Edge components and synthetic local responses."""
import json
import os
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit

from pmos import sampling
from pmos.browser.sampling import SampleGate
from sampling_helpers import DECODER, plan, profile
import test_recon_fixture as recon_fixture


class LocalSampleGate(recon_fixture.LocalFileGate, SampleGate):
    """Use the real sampling gate and only replace the network destination."""


@unittest.skipUnless(os.environ.get("PMOS_LOCAL_UI_TEST") == "1", "local sampling browser fixture is opt-in")
class SamplingFixture(unittest.IsolatedAsyncioTestCase):
    cancel_finished_waiters = recon_fixture.ReconFixture.cancel_finished_waiters

    async def asyncSetUp(self):
        self.sample_pages = []
        self.sample_redirect = False
        await recon_fixture.ReconFixture.asyncSetUp(self)

    async def asyncTearDown(self):
        await recon_fixture.ReconFixture.asyncTearDown(self)

    async def fulfill_local(self, route):
        parsed = urlsplit(route.request.url)
        if f"{parsed.scheme}://{parsed.netloc}" == self.origin and parsed.path == "/sample-data":
            num = route.request.post_data_json["page"]
            self.sample_pages.append(num)
            if self.sample_redirect:
                return await route.fulfill(status=307, headers={"Location": "/unapproved-redirect"}, body="")
            return await route.fulfill(status=200, content_type="application/json",
                                       body=self.files[f"/sample-page-{num}.json"].read_bytes())
        await recon_fixture.ReconFixture.fulfill_local(self, route)

    async def run_sample(self, budget):
        province, path = profile(self.root, pages=(1, 2, 3), origin=self.origin)
        for num in (1, 2, 3):
            file = self.root / f"sample-page-{num}.json"
            file.write_text(json.dumps({"status": 0, "data": {
                "records": [{"synthetic_value": num}], "total": 3, "current": num, "size": 1}}))
            self.files[f"/sample-page-{num}.json"] = file
        await self.page.evaluate("""() => {
            window.fixtureSampleCalls = [];
            document.querySelector('[data-observe-data]').__vue__ = {
                $options: {name: 'Fixture'},
                query(date, page, size) {
                    window.fixtureSampleCalls.push([date, page, size]);
                    fetch('/sample-data', {method: 'POST', headers: {'Content-Type': 'application/json'},
                        body: JSON.stringify({page, size, date})}).catch(() => {});
                }
            };
        }""")
        with patch.dict(os.environ, PMOS_DATA=str(self.root / "sampling")):
            instance = province.instance()
            result = await sampling.run_session(
                province, plan(province, path), budget, "合成用户原话", "fixture-account",
                attach=AsyncMock(return_value=(SimpleNamespace(stop=AsyncMock()), self.page)),
                record_intent=lambda: None, decoder_module=DECODER, install_signals=False,
                gate_factory=lambda *args, **kwargs: LocalSampleGate(*args, **kwargs, fulfill_local=self.fulfill_local),
            )
            return result, instance

    async def test_sampling_stops_at_second_page_budget_without_invoking_the_third(self):
        result, instance = await self.run_sample(2)
        self.assertFalse(result["ok"], result)
        self.assertFalse(result["completed_all"])
        self.assertEqual(result["reason"], "observation_budget_exhausted")
        self.assertEqual(result["requests"]["max_inflight"], 1)
        self.assertEqual(result["requested"], 3)
        self.assertEqual([row["page"] for row in result["completed"]], [1, 2])
        self.assertEqual(self.sample_pages, [1, 2])
        self.assertEqual(await self.page.evaluate("fixtureSampleCalls.map(args => args[1])"), [1, 2])
        self.assertFalse((instance / "state/block.json").exists())

    async def test_sampling_redirect_cannot_launch_an_unaccounted_second_request(self):
        self.sample_redirect = True
        result, instance = await self.run_sample(1)
        self.assertFalse(result["ok"])
        self.assertEqual(result["reason"], "sampling_redirect_refused")
        self.assertEqual(result["requests"]["business"], 1)
        self.assertEqual(self.sample_pages, [1])
        self.assertEqual(result["completed"], [])
        self.assertTrue((instance / "state/block.json").exists())
