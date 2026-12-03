"""Project occurrences from an already-bound Heilongjiang disclosure list row."""

from dataclasses import dataclass, field

from ..faults import Fault
from .heilongjiang import _read_json


@dataclass(frozen=True)
class DisclosureAttachmentReference:
    index: int
    id: str = field(repr=False)
    name: str = field(repr=False)


@dataclass(frozen=True)
class DisclosureDirectoryOccurrence:
    row_index: int
    guid: str = field(repr=False)
    title: str = field(repr=False)
    content: str = field(repr=False)
    operate_date: int | str = field(repr=False)
    valid_date: int | str | None = field(repr=False)
    fyear: str | None = field(repr=False)
    fmonth: str | None = field(repr=False)
    fday: str | None = field(repr=False)
    attachment_source: str = field(repr=False)
    attachment_refs: tuple[DisclosureAttachmentReference, ...]


def _text(value, code, *, allow_blank=False):
    if type(value) is not str or (not allow_blank and not value.strip()):
        raise Fault(code, "site_data")
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise Fault(code, "site_data") from None
    return value


def _time(value):
    if type(value) is int:
        return value
    return _text(value, "heilongjiang_disclosure_occurrence_time_field_invalid")


def _attachment_references(source):
    if source == "":
        return ()
    try:
        references = _read_json(source.encode("utf-8"))
    except Fault:
        raise Fault("heilongjiang_disclosure_occurrence_attachment_json_invalid", "site_data") from None
    if type(references) is not list:
        raise Fault("heilongjiang_disclosure_occurrence_attachment_list_required", "site_data")
    projected = []
    for index, reference in enumerate(references):
        code = "heilongjiang_disclosure_occurrence_attachment_fields_invalid"
        if type(reference) is not dict or set(reference) != {"id", "name"}:
            raise Fault(code, "site_data")
        projected.append(DisclosureAttachmentReference(index, _text(reference["id"], code),
                                                        _text(reference["name"], code)))
    return tuple(projected)


def project_disclosure_occurrence(row: dict, *, row_index: int) -> DisclosureDirectoryOccurrence:
    """Keep one ordered source row and its references as private evidence.

    The caller binds the page, source bytes and row order and checks the full
    row schema before projecting. Both indices are zero based. Time fields
    preserve their integer or text representation without calendar conversion.
    None denotes an absent optional field. Repeated references remain separate
    occurrences.
    """
    if type(row_index) is not int or row_index < 0:
        raise Fault("heilongjiang_disclosure_occurrence_row_index_required", "local")
    if type(row) is not dict or not {"guid", "title", "content", "operateDate", "attachment"} <= row.keys():
        raise Fault("heilongjiang_disclosure_occurrence_source_fields_required", "site_data")

    code = "heilongjiang_disclosure_occurrence_source_text_invalid"
    guid = _text(row["guid"], code)
    title = _text(row["title"], code)
    content = _text(row["content"], code, allow_blank=True)
    operate_date = _time(row["operateDate"])
    valid_date = _time(row["validDate"]) if "validDate" in row else None
    calendar = {
        key: _text(row[key], "heilongjiang_disclosure_occurrence_calendar_field_invalid")
        for key in ("fyear", "fmonth", "fday") if key in row
    }
    attachment_source = _text(row["attachment"], "heilongjiang_disclosure_occurrence_attachment_text_required",
                              allow_blank=True)
    return DisclosureDirectoryOccurrence(
        row_index=row_index, guid=guid, title=title, content=content, operate_date=operate_date,
        valid_date=valid_date, fyear=calendar.get("fyear"), fmonth=calendar.get("fmonth"), fday=calendar.get("fday"),
        attachment_source=attachment_source, attachment_refs=_attachment_references(attachment_source),
    )
