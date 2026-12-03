import json
import unittest

from pmos.heilongjiang_recon_image import bind_query_image


class DisclosureImageBinding(unittest.TestCase):
    def setUp(self):
        self.menu = {"id": "synthetic-directory", "source": "loaded_disclosure_component"}
        self.plan = {"alias": "HL001", "attempt_id": "fixture-attempt"}
        self.controls = {"controls": [{"label": "合成范围", "value": "chosen"}], "dropdowns": []}
        self.pager = {"currentPage": 1, "pageSize": 20, "total": 1}
        self.survey = {"data_selector": ".el-table", "pagination_details": [self.pager]}
        self.events = [
            {"event": "menu_query_intent", "controls": self.controls["controls"], **self.plan},
            {"event": "business_request", "sequence": 2, "method": "POST", "path": "/fixture"},
            {"event": "business_response", "sequence": 2, "http_status": 200, "business_status": "0", "outcome": "finished"},
        ]
        for event in self.events:
            event["menu_id"] = self.menu["id"]
        self.data = {"loading": False, "charts": [], "tables": [{
            "rows": [["合成 标题"]], "viewport_rows": 1,
            "native_data": [{"title": "合成\n标题", "attachment": [{"id": "fixture-id"}], "index": 0}],
        }]}

    def bind(self, payload, status="queried_nonempty", *, before_data=None):
        raw = json.dumps({"status": 0, "data": payload}).encode()
        return bind_query_image(self.menu, self.plan, {"status": status}, self.data, self.survey, self.events,
                                [({"menu_id": self.menu["id"]}, "POST", "/fixture", 200, raw, None)], self.controls,
                                before_data=before_data)

    def test_directory_image_binds_source_rows_and_pager_but_rejects_pager_drift(self):
        payload = {"pageNum": 1, "pageSize": 20, "total": 1,
                   "list": [{"title": "合成\n标题", "attachment": '[{"id":"fixture-id"}]'}]}
        proof = self.bind(payload)
        self.assertEqual((proof["request_sequence"], proof["source_rows"], proof["source_total"]), (2, 1, 1))
        self.pager["pageSize"] = 50
        self.assertIsNone(self.bind(payload))

    def test_directory_without_source_total_needs_visible_zero_and_empty_marker(self):
        self.data["tables"] = [{"rows": [], "native_data": [], "empty_text": ["暂无数据"]}]
        self.pager["total"] = 0
        proof = self.bind(None, "queried_empty")
        self.assertEqual(proof["source_rows"], 0)
        self.assertIsNone(proof["source_total"])
        self.pager["total"] = 1
        self.assertIsNone(self.bind(None, "queried_empty"))

    def test_missing_attachment_only_binds_to_an_empty_native_attachment_list(self):
        payload = {"pageNum": 1, "pageSize": 20, "total": 1, "list": [{"title": "合成\n标题"}]}
        native_row = self.data["tables"][0]["native_data"][0]
        self.assertIsNone(self.bind(payload))

        native_row["attachment"] = []
        self.assertEqual(self.bind(payload)["source_rows"], 1)
        native_row["title"] = "旧结果"
        self.assertIsNone(self.bind(payload))

    def test_unchanged_visible_table_with_new_source_rows_cannot_bind_the_png(self):
        payload = {"pageNum": 1, "pageSize": 20, "total": 1,
                   "list": [{"title": "合成\n标题", "attachment": '[{"id":"fixture-id"}]'}]}
        old_rows = {"tables": [{"rows": [["合成 标题"]], "native_data": [{"title": "合成 标题", "attachment": []}]}]}
        self.assertIsNone(self.bind(payload, before_data=old_rows))

    def test_subject_directory_binds_displayed_name_and_date_with_null_attachment(self):
        row = {"title": "合成报告", "sourceName": "合成主体", "operateDate": "2026-11-23 09:00:00",
               "attachment": None}
        payload = {"pageNum": 1, "pageSize": 20, "total": 1, "list": [row]}
        table = self.data["tables"][0]
        table.update(headers=["主体名称", "更新时间", ""], rows=[["合成主体", "2026-11-23"]],
                     native_data=[{**row, "attachment": []}])
        self.assertEqual(self.bind(payload)["source_rows"], 1)
        for cells in (["其他主体", "2026-11-23"], ["合成主体", "2026-11-22"]):
            with self.subTest(cells=cells):
                table["rows"] = [cells]
                self.assertIsNone(self.bind(payload))

    def test_unchanged_title_display_binds_when_only_hidden_authors_changed(self):
        row = {"title": "合成标题", "author": "fixture-new", "authorChineseName": "合成作者"}
        payload = {"pageNum": 1, "pageSize": 20, "total": 1, "list": [row]}
        table = self.data["tables"][0]
        table.update(headers=["标题", "更新时间", ""], rows=[["合成标题", "2026-11-23"]],
                     native_data=[{**row, "attachment": []}])
        previous = {"tables": [{"rows": table["rows"],
                                "native_data": [{**row, "author": "fixture-old", "attachment": []}]}]}
        self.assertEqual(self.bind(payload, before_data=previous)["source_rows"], 1)
        previous["tables"][0]["native_data"][0]["title"] = "合成旧标题"
        self.assertIsNone(self.bind(payload, before_data=previous))

    def test_pinned_disclosure_title_requires_exact_badge_and_matching_source_pin(self):
        row = {"title": "合成\n标题", "attachment": '[{"id":"fixture-id"}]', "topDate": 123}
        payload = {"pageNum": 1, "pageSize": 20, "total": 1, "list": [row]}
        table = self.data["tables"][0]
        table["native_data"][0]["topDate"] = 123
        table["rows"] = [["[置顶] 合成 标题"]]
        self.assertEqual(self.bind(payload)["source_rows"], 1)
        for title in ("[推荐] 合成 标题", "[置顶] 合成 标题 已更新"):
            with self.subTest(title=title):
                table["rows"] = [[title]]
                self.assertIsNone(self.bind(payload))
        table["rows"] = [["[置顶] 合成 标题"]]
        del table["native_data"][0]["topDate"]
        del row["topDate"]
        self.assertIsNone(self.bind(payload))

    def test_multiple_responses_require_unique_match_from_latest_response_on_its_route(self):
        matching = {"pageNum": 1, "pageSize": 20, "total": 1,
                    "list": [{"title": "合成\n标题", "attachment": '[{"id":"fixture-id"}]'}]}
        different = {**matching, "list": [{"title": "旧结果", "attachment": "[]"}]}

        def bind_two(first, second):
            later = [dict(e, sequence=3) for e in self.events[1:]]
            sources = [({"menu_id": self.menu["id"]}, "POST", "/fixture", 200,
                        json.dumps({"status": 0, "data": payload}).encode(), None) for payload in (first, second)]
            return bind_query_image(self.menu, self.plan, {"status": "queried_nonempty"}, self.data, self.survey,
                                    self.events + later, sources, self.controls)

        proof = bind_two(different, matching)
        self.assertEqual((proof["request_sequence"], proof["business_requests_in_click_window"]), (3, 2))
        self.assertIsNone(bind_two(matching, different))
        self.assertIsNone(bind_two(matching, matching))
