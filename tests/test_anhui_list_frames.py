"""Anhui's article-list reports live in the 综合查询 work page itself (no iframe).

2026-11-17: the listener's 57 tries at 51 list reports all ended in report_frame_missing after 47 s. Their
``frame`` was one placeholder, an oinfpubgrid ``spotGoods/spotGoods?infoCode=`` iframe address written when the
specs were migrated in October. A read-only probe on the live work page (clicking three leaves of different top
menus) showed the list in the main frame (``#/pxf-settlement-outnetpub/columnHomeLeftMenuNew``, a table and a
pager) and one blank iframe. The legacy collector read them from the page's own table as well.
"""
import asyncio
import json
import unittest
from pathlib import Path

from pmos.browser import ui
from pmos.faults import Fault

LIST_FRAME = "#/pxf-settlement-outnetpub/columnHomeLeftMenuNew"
WORK_PAGE = "https://pmos.ah.sgcc.com.cn/pxf-settlement-outnetpub/?k=v#/pxf-settlement-outnetpub/columnHomeLeftMenuNew"
EXPORT_FRAME = "https://pmos.ah.sgcc.com.cn/pxf-phdah-settlement-oinfpubgrid/#/pxf-phdah-settlement-oinfpubgrid/spotGoods/spotGoods?infoCode=xnyzclly_r"
DATASETS = Path(__file__).resolve().parents[1] / "provinces" / "anhui" / "datasets"


class Frame:
    def __init__(self, url, shown=(True,)):
        self.url, self.shown, self.calls = url, list(shown), 0

    def is_detached(self):
        return False

    async def evaluate(self, script, label):
        self.calls += 1
        return self.shown.pop(0) if len(self.shown) > 1 else self.shown[0]


class Page:
    def __init__(self, main, *frames):
        self.main_frame, self.frames = main, [main, *frames]


class Specs(unittest.TestCase):
    def specs(self):
        for path in sorted(DATASETS.glob("*.json")):
            yield json.loads(path.read_text(encoding="utf-8"))

    def test_every_ui_list_report_points_at_the_work_page(self):
        lists = [s for s in self.specs() if s.get("request", {}).get("transport") == "ui"
                 and s["request"].get("action") == "list"]
        self.assertEqual(len(lists), 73)   # 72 migrated, plus 年度发电设备检修计划 written on 2026-11-27
        for spec in lists:
            self.assertEqual(spec["request"]["frame"], LIST_FRAME, spec["id"])
            self.assertEqual(spec["documents"]["download"]["frame"], LIST_FRAME, spec["id"])

    def test_the_needle_finds_the_work_page_and_nothing_else(self):
        work, blank, export = Frame(WORK_PAGE), Frame("about:blank"), Frame(EXPORT_FRAME)
        found = ui.frames_matching(Page(work, blank, export), LIST_FRAME)
        self.assertEqual(found, [work])

    def test_export_reports_keep_their_own_frames(self):
        exports = [s for s in self.specs() if s.get("request", {}).get("transport") == "ui"
                   and s["request"].get("action") == "export"]
        self.assertTrue(exports)
        for spec in exports:
            self.assertNotEqual(spec["request"]["frame"], LIST_FRAME, spec["id"])


class TitleConfirmation(unittest.IsolatedAsyncioTestCase):
    async def test_an_iframe_report_needs_no_check(self):
        main, frame = Frame(WORK_PAGE), Frame(EXPORT_FRAME, shown=(False,))
        await ui.confirm_main_page_report(Page(main, frame), frame, "报表", 1)
        self.assertEqual(frame.calls, 0)

    async def test_the_work_page_waits_for_the_leaf_label(self):
        main = Frame(WORK_PAGE, shown=(False, False, True))
        await ui.confirm_main_page_report(Page(main), main, "年、月度跨区跨省电力电量交换情况", 5)
        self.assertEqual(main.calls, 3)

    async def test_a_page_that_never_names_the_leaf_is_this_reports_unsent_failure(self):
        main = Frame(WORK_PAGE, shown=(False,))
        with self.assertRaises(Fault) as caught:
            await ui.confirm_main_page_report(Page(main), main, "年、月度跨区跨省电力电量交换情况", 0.5)
        fault = caught.exception
        self.assertEqual((fault.code, fault.category, fault.unsent), ("listing_title_not_confirmed", "local", True))


if __name__ == "__main__":
    unittest.main()
