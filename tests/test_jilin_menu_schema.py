import unittest

from pmos.browser.jilin_menu_schema import validate_menu_tree_response


NODE = {
    "guid": "fixture-guid",
    "label": "fixture",
    "children": [],
}


def tree(depth):
    node = {key: value for key, value in NODE.items() if key != "children"}
    if depth > 1:
        node["children"] = [tree(depth - 1)]
    return node


class JilinMenuSchemaTests(unittest.TestCase):
    def test_approved_four_level_tree_returns_only_skeleton(self):
        result = validate_menu_tree_response({"data": [tree(4)], "message": "ok", "status": 0})
        self.assertEqual(result["response_keys"], ["data", "message", "status"])
        self.assertEqual(result["node_keys"], ["children", "guid", "label"])
        self.assertEqual(result["max_depth"], 4)
        self.assertEqual(result["root_count"], 1)

    def test_unknown_record_key_is_rejected_at_any_level(self):
        value = {"data": [tree(4)], "message": "ok", "status": 0}
        value["data"][0]["children"][0]["title"] = "fixture"
        with self.assertRaisesRegex(ValueError, "menu_tree_unknown_keys:title"):
            validate_menu_tree_response(value)

    def test_ninth_level_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "menu_tree_depth_exceeded"):
            validate_menu_tree_response({"data": [tree(9)], "message": "ok", "status": 0})

    def test_children_must_be_a_list(self):
        value = {"data": [tree(4)], "message": "ok", "status": 0}
        value["data"][0]["children"] = {}
        with self.assertRaisesRegex(ValueError, "menu_tree_children_not_list"):
            validate_menu_tree_response(value)


if __name__ == "__main__":
    unittest.main()
