"""Synthetic fixtures for the Heilongjiang disclosure occurrence projection."""

import unittest

from pmos.adapters.heilongjiang_disclosure_occurrences import project_disclosure_occurrence
from pmos.faults import Fault


def source_row(**fields):
    return {"guid": "fixture-guid", "title": " Fixture notice ", "content": "<p>Fixture body</p>",
            "operateDate": 12000, "attachment": "", **fields}


class HeilongjiangDisclosureOccurrenceTests(unittest.TestCase):
    def test_preserves_source_types_calendar_presence_and_duplicate_occurrences(self):
        attachment = '[ {"id":"fixture-ref","name":"Fixture.pdf"}, {"id":"fixture-ref","name":"Fixture.pdf"} ]'
        row = source_row(operateDate="012000", validDate=12000, fmonth="02", fday="3", attachment=attachment)
        first = project_disclosure_occurrence(row, row_index=0)
        second = project_disclosure_occurrence(row, row_index=1)
        self.assertEqual((first.guid, first.title, first.content), (row["guid"], row["title"], row["content"]))
        self.assertEqual((first.operate_date, first.valid_date), ("012000", 12000))
        self.assertEqual((first.fyear, first.fmonth, first.fday), (None, "02", "3"))
        self.assertEqual(first.attachment_source, attachment)
        self.assertEqual([(ref.index, ref.id, ref.name) for ref in first.attachment_refs],
                         [(0, "fixture-ref", "Fixture.pdf"), (1, "fixture-ref", "Fixture.pdf")])
        self.assertEqual(first.attachment_refs, second.attachment_refs)
        self.assertEqual((first.row_index, second.row_index), (0, 1))
        self.assertNotIn(first.guid, repr(first))
        self.assertNotIn(first.attachment_refs[0].name, repr(first))

    def test_preserves_empty_attachment_representation_and_absent_metadata(self):
        for attachment in ("", " [] "):
            with self.subTest(attachment=attachment):
                occurrence = project_disclosure_occurrence(source_row(attachment=attachment, content=""), row_index=0)
                self.assertEqual(occurrence.attachment_source, attachment)
                self.assertEqual(occurrence.attachment_refs, ())
                self.assertEqual(occurrence.operate_date, 12000)
                self.assertEqual((occurrence.valid_date, occurrence.fyear, occurrence.fmonth, occurrence.fday),
                                 (None, None, None, None))

    def test_rejects_invalid_attachment_text_json_and_field_shapes(self):
        for attachment, code in (
            (None, "attachment_text_required"), ([], "attachment_text_required"),
            (" ", "attachment_json_invalid"), ("[NaN]", "attachment_json_invalid"),
            ('[{"id":"fixture-a","id":"fixture-b","name":"Fixture.pdf"}]', "attachment_json_invalid"),
            ("null", "attachment_list_required"), ("{}", "attachment_list_required"),
            ('["fixture-ref"]', "attachment_fields_invalid"),
            ('[{"id":100,"name":"Fixture.pdf"}]', "attachment_fields_invalid"),
            ('[{"id":"fixture-ref","name":null}]', "attachment_fields_invalid"),
            ('[{"id":"fixture-ref"}]', "attachment_fields_invalid"),
            ('[{"id":"fixture-ref","name":"Fixture.pdf","size":9}]', "attachment_fields_invalid"),
            ('[{"id":"fixture-ref","name":"\\ud800"}]', "attachment_fields_invalid"),
        ):
            with self.subTest(attachment=attachment), self.assertRaisesRegex(Fault, code):
                project_disclosure_occurrence(source_row(attachment=attachment), row_index=0)

    def test_rejects_invalid_required_fields_calendar_and_row_index(self):
        missing = source_row()
        del missing["attachment"]
        for row, code in (
            (missing, "source_fields_required"),
            (source_row(guid=1), "source_text_invalid"),
            (source_row(content=None), "source_text_invalid"),
            (source_row(operateDate=True), "time_field_invalid"),
            (source_row(operateDate=12.0), "time_field_invalid"),
            (source_row(validDate=None), "time_field_invalid"),
            (source_row(fyear=None), "calendar_field_invalid"),
            (source_row(fmonth=2), "calendar_field_invalid"),
        ):
            with self.subTest(code=code), self.assertRaisesRegex(Fault, code):
                project_disclosure_occurrence(row, row_index=0)
        for row_index in (True, -1, "0"):
            with self.subTest(row_index=row_index), self.assertRaisesRegex(Fault, "row_index_required"):
                project_disclosure_occurrence(source_row(), row_index=row_index)
