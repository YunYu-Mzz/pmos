"""Offline inspection against a fake Vue page and mock frame selection."""
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from pmos.browser.heilongjiang_directory_inspection import inspect_directory
from pmos.faults import Fault
from pmos.spec import DatasetSpec


PROVINCE = Path(__file__).resolve().parents[1] / "provinces" / "heilongjiang"
ORIGIN = "https://fixture.invalid"


class DirectoryInspectionTests(unittest.IsolatedAsyncioTestCase):
    def fixture(self, dataset="HL236"):
        spec = DatasetSpec.load(PROVINCE / "datasets" / f"{dataset}.json")
        item = {"generation": "fake", "fields": [{"path": "$data.menuId", "type": "string", "sha256": "a" * 64}]}
        handle = SimpleNamespace(evaluate=AsyncMock(return_value=item), dispose=AsyncMock())
        frame = SimpleNamespace(url=ORIGIN + spec.request["frame"], is_detached=lambda: False,
                                evaluate_handle=AsyncMock(return_value=handle))
        page = SimpleNamespace(frames=[frame], main_frame=frame)
        province = SimpleNamespace(origin=ORIGIN, directory=PROVINCE)
        return page, province, spec, frame, handle

    async def test_waits_between_two_reads_of_one_selected_frame(self):
        page, province, spec, frame, handle = self.fixture()
        wait = AsyncMock()
        result = await inspect_directory(page, province, spec, wait)
        self.assertTrue(result["same"])
        frame.evaluate_handle.assert_awaited_once()
        wait.assert_awaited_once()
        self.assertEqual([call.args for call in handle.evaluate.await_args_list],
                         [("probe => probe(false)",), ("probe => probe(true)",)])
        handle.dispose.assert_awaited_once()

    async def test_frame_ambiguity_and_replacement(self):
        page, province, spec, frame, handle = self.fixture("HL082")
        duplicate = SimpleNamespace(**vars(frame))
        page.frames.append(duplicate)
        with self.assertRaisesRegex(Fault, "frame_unconfirmed"):
            await inspect_directory(page, province, spec, AsyncMock())
        frame.evaluate_handle.assert_not_awaited()
        page.frames = [frame]

        async def replace_frame():
            page.frames = [duplicate]
            page.main_frame = duplicate

        with self.assertRaisesRegex(Fault, "frame_changed"):
            await inspect_directory(page, province, spec, replace_frame)
        handle.evaluate.assert_awaited_once()
        handle.dispose.assert_awaited_once()

    @unittest.skipUnless(shutil.which("node"), "node unavailable")
    def test_page_probe_with_synthetic_components(self):
        run = subprocess.run(["node", "--test", str(Path(__file__).with_suffix(".mjs"))],
                             capture_output=True, text=True, timeout=20)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
