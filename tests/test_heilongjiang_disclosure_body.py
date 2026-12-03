"""Synthetic directory body rows; no original publication content."""

import unittest

from pmos.adapters.heilongjiang_disclosure_body import classify_disclosure_body
from pmos.faults import Fault


class HeilongjiangDisclosureBodyTests(unittest.TestCase):
    def test_empty_string_formatting_and_zero_are_distinct(self):
        for body, kind in (
            ("", "empty_string"), ("<p><span>&nbsp;</span><br/></p>", "formatting_only"),
            ("\u3000\n", "formatting_only"), ("<p>&#8203;&shy;</p>", "formatting_only"),
            ("0", "readable_non_title"),
        ):
            with self.subTest(kind=kind):
                evidence = classify_disclosure_body({"title": "Sample", "content": body})
                self.assertEqual(evidence.kind, kind)
                self.assertEqual(evidence.decoded_utf8_bytes, len(body.encode("utf-8")))

    def test_title_comparison_keeps_punctuation_and_only_decodes_body_entities_once(self):
        for body, title, kind in (
            ('<p class="fixture">示例 <strong>Ａ</strong><br>＃</p>', "示例 A#", "title_mirror"),
            ("<p>Sample</p>", "Sample!", "readable_non_title"),
            ("<p>&lt;table&gt;</p>", "<table>", "title_mirror"),
            ("<p>&amp;lt;</p>", "<", "readable_non_title"),
            ('<p style="fixture: x < y">x < 5</p>', "x < 5", "title_mirror"),
        ):
            with self.subTest(kind=kind):
                row = {"title": title, "content": body, "other": None}
                self.assertEqual(classify_disclosure_body(row).kind, kind)
                self.assertEqual(row, {"title": title, "content": body, "other": None})

    def test_missing_null_and_nonstring_fields_are_not_empty(self):
        for row in ({"title": "Sample"}, {"title": "Sample", "content": None},
                    {"title": "Sample", "content": False}, {"content": ""},
                    {"title": 0, "content": "0"}):
            with self.subTest(row=row), self.assertRaisesRegex(Fault, "string_fields_required"):
                classify_disclosure_body(row)
        for body, title in (("\ud800", "Sample"), ("", "\ud800"), ("\x00", "Sample")):
            with self.subTest(body=body, title=title), self.assertRaisesRegex(Fault, "invalid_unicode"):
                classify_disclosure_body({"title": title, "content": body})

    def test_unreviewed_markup_is_not_text_or_an_empty_body(self):
        for body in ("<table></table>", "<img>", '<a href="fixture">Sample</a>',
                     "<script>0</script>", "<p><span>x</p></span>", "<p>x", "</br>",
                     "<strong/>", '<p class="a" class="b"></p>', "<!--Sample-->",
                     "<table", "<p", "<p>Sample</p><table", "<p>Sample</p extra>"):
            with self.subTest(body=body), self.assertRaisesRegex(Fault, "body_markup_unreviewed"):
                classify_disclosure_body({"title": "Sample", "content": body})
