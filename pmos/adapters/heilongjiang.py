"""Pure decoders for bound Heilongjiang directory and table responses."""

from __future__ import annotations

from calendar import monthrange
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
import re

from ..contracts import ParsedArtifact
from ..faults import Fault
from ..validate import Response, classify_envelope, evaluate
from .liaoning import LIMIT, decode as decode_records
from .shanxi import decode as decode_publication

ENVELOPE_FIELDS = {"status", "message", "data"}
PAGE_COUNTS = {
    "endRow", "navigateFirstPage", "navigateLastPage", "navigatePages", "nextPage",
    "pageNum", "pageSize", "pages", "prePage", "size", "startRow", "total",
}
PAGE_FLAGS = {"hasNextPage", "hasPreviousPage", "isFirstPage", "isLastPage"}
PAGE_FIELDS = PAGE_COUNTS | PAGE_FLAGS | {"list", "navigatepageNums"}
EMPTY_TEXT = re.compile(r"\s*(?:暂无数据|无数据|No data)\s*", re.IGNORECASE)
DECIMAL_TEXT = re.compile(r"[+-]?[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")
INTEGER_TEXT = re.compile(r"[+-]?[0-9]+")
BARE_DATE = re.compile(r"[0-9]{8}")
OFFSET_TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}[+-][0-9]{2}:[0-9]{2}")
LOCAL_MINUTE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}_[0-9]{2}:[0-9]{2}")
SMALL_FIELD_KINDS = {"text", "numeric_text", "offset_timestamp", "local_minute", "compact_date"}


@dataclass(frozen=True)
class EmptyReceiptBinding:
    """Expected evidence from the caller's independently bound query event."""

    menu_id: str
    attempt_id: str
    receipt_sha256: str
    source_sha256: str
    raw_receipt: bytes


def _read_json(raw):
    def fields(pairs):
        result = dict(pairs)
        if len(pairs) != len(result):
            raise ValueError("duplicate_key")
        return result

    def constant(_):
        raise ValueError("nonfinite_number")

    try:
        return json.loads(raw.decode("utf-8"), parse_float=Decimal, parse_constant=constant,
                          object_pairs_hook=fields)
    except (UnicodeError, ValueError, InvalidOperation, RecursionError):
        raise Fault("heilongjiang_disclosure_invalid_json", "site_data") from None


def _reviewed_fields(field_sets):
    if not isinstance(field_sets, (tuple, list)) or any(
        not isinstance(group, (tuple, list)) or not group
        or any(type(key) is not str or not key for key in group) or len(set(group)) != len(group)
        for group in field_sets
    ):
        raise Fault("heilongjiang_disclosure_invalid_field_contract", "local")
    exact = [sorted(group) for group in field_sets]
    if len({tuple(group) for group in exact}) != len(exact):
        raise Fault("heilongjiang_disclosure_invalid_field_contract", "local")
    return exact


def _require_bound_empty(raw, page, page_size, binding):
    fault = Fault("heilongjiang_disclosure_bound_empty_receipt_required", "site_data")
    if (page != 1 or not isinstance(binding, EmptyReceiptBinding) or not binding.menu_id or not binding.attempt_id
            or sha256(raw).hexdigest() != binding.source_sha256 or type(binding.raw_receipt) is not bytes
            or not 0 < len(binding.raw_receipt) <= LIMIT
            or sha256(binding.raw_receipt).hexdigest() != binding.receipt_sha256):
        raise fault
    try:
        receipt = _read_json(binding.raw_receipt)
        pager, = receipt["survey"]["pagination_details"]
        table, = receipt["data"]["tables"]
        marker, = table["empty_text"]
        if (receipt["menu_id"] != binding.menu_id or receipt["attempt_id"] != binding.attempt_id
                or receipt["status"] != "queried_empty" or receipt["data"]["loading"] is not False
                or not all(type(pager[key]) is int for key in ("currentPage", "pageSize", "total"))
                or (pager["currentPage"], pager["pageSize"], pager["total"]) != (page, page_size, 0)
                or table["rows"] != [] or table["native_data"] != []
                or not EMPTY_TEXT.fullmatch(marker)
                or not any(item["menu_id"] == binding.menu_id and item["http_status"] == 200
                           and item["sha256"] == binding.source_sha256 for item in receipt["response_snapshots"])):
            raise fault
    except (KeyError, TypeError, ValueError):
        raise fault from None


def _business_data(raw, http_status):
    if type(http_status) is not int:
        raise Fault("heilongjiang_http_status_required", "local")
    if not 200 <= http_status < 300:
        evaluate({"kind": "json"}, Response(http_status, "application/json", raw))
    if http_status != 200:
        raise Fault("heilongjiang_http_200_required", "unknown", http_status=http_status)
    if type(raw) is not bytes or not 0 < len(raw) <= LIMIT:
        raise Fault("heilongjiang_response_size_invalid", "site_data")
    body = _read_json(raw)
    fault = classify_envelope(body, http_status)
    if fault is not None:
        raise fault
    if type(body) is not dict or set(body) != ENVELOPE_FIELDS or type(body["message"]) is not str:
        raise Fault("heilongjiang_envelope_changed", "site_data")
    if type(body["status"]) is not int or body["status"] != 0:
        raise Fault("heilongjiang_success_code_changed", "site_data")
    return body["data"]


def decode_disclosure_page(raw: bytes, *, http_status: int, page: int, page_size: int,
                           field_sets, empty_receipt: EmptyReceiptBinding | None = None,
                           reviewed_page_two_placeholders: bool = False,
                           reviewed_later_page_placeholders: bool = False,
                           reviewed_pagehelper_variant: bool = False) -> ParsedArtifact:
    """Read one already bound directory page; no navigation or request construction.

    The caller supplies the reviewed menu's exact row field sets and page/size from
    the bound operation. For a null body container the caller must supply a receipt
    independently bound to the exact query event, menu and original. This decoder
    cross-checks that receipt against the original and its explicit empty UI state.
    A missing source total stays unknown. Arithmetic is not coverage verification.
    """
    if type(page) is not int or page < 1 or type(page_size) is not int or page_size < 1:
        raise Fault("heilongjiang_disclosure_page_binding_required", "local")
    data = _business_data(raw, http_status)
    exact_fields = _reviewed_fields(field_sets)
    if data is None:
        _require_bound_empty(raw, page, page_size, empty_receipt)
        parsed = decode_publication(raw, {"kind": "json", "shape": "publication_list", "success_statuses": [0]},
                                    http_status=http_status)
        return ParsedArtifact(parsed.rows, parsed.empty, pagination={
            "page": page, "page_size": page_size, "reported_total": None, "reported_pages": None,
            "expected_pages": None, "last": None, "selected_page_complete": None, "all_pages_verified": False,
            "reported_total_covered_by_selected_rows": None, "total_basis": "absent_in_source_ui_empty_verified",
        }, semantic_state="disclosure_directory_source_fields_only")
    if empty_receipt is not None:
        raise Fault("heilongjiang_disclosure_unexpected_empty_receipt", "local")
    if type(data) is not dict or set(data) != PAGE_FIELDS:
        raise Fault("heilongjiang_disclosure_page_fields_changed", "site_data")
    if (any(type(data[key]) is not int or data[key] < 0 for key in PAGE_COUNTS)
            or any(type(data[key]) is not bool for key in PAGE_FLAGS)):
        raise Fault("heilongjiang_disclosure_page_types_changed", "site_data")
    total, reported_pages, rows = data["total"], data["pages"], data["list"]
    navigation = data["navigatepageNums"]
    pagehelper_empty = (reviewed_pagehelper_variant is True and page == 1 and total == reported_pages == 0
                        and rows in (None, []) and navigation == [])
    if navigation is not None and not pagehelper_empty and (type(navigation) is not list or not navigation
                                  or any(type(n) is not int or n < 1 for n in navigation)):
        raise Fault("heilongjiang_disclosure_navigation_shape_changed", "site_data")
    if data["pageNum"] != page or data["pageSize"] != page_size:
        raise Fault("heilongjiang_disclosure_page_binding_changed", "site_data")

    inferred_pages = (total + page_size - 1) // page_size
    # Member directory count responses use PageHelper fields for a single
    # page. The `pages` field repeats the record total instead of page count.
    observed_row_counter = (
        reviewed_pagehelper_variant is True and page == 1 and total > 0 and reported_pages == total
        and navigation == [1] and data["navigateFirstPage"] == data["navigateLastPage"] == 1
        and data["isFirstPage"] and data["isLastPage"]
        and not data["hasPreviousPage"] and not data["hasNextPage"]
        and data["prePage"] == data["nextPage"] == 0
    )
    if reported_pages not in (0, inferred_pages) and not observed_row_counter:
        raise Fault("heilongjiang_disclosure_page_total_conflict", "site_data")
    placeholder = reported_pages == 0 and total > 0
    if placeholder and page != 1:
        reviewed_last_page = reviewed_page_two_placeholders is True and page == 2 and inferred_pages == 2
        reviewed_paged_listing = reviewed_later_page_placeholders is True and page <= inferred_pages
        if not (reviewed_last_page or reviewed_paged_listing):
            raise Fault("heilongjiang_disclosure_later_page_placeholder_unreviewed", "site_data")
        if (navigation is not None or any(data[key] for key in PAGE_FLAGS)
                or any(data[key] for key in PAGE_COUNTS - {"total", "pageNum", "pageSize"})):
            raise Fault("heilongjiang_disclosure_page_two_placeholders_changed", "site_data")
    if reported_pages > 0 and not observed_row_counter:
        more = page < inferred_pages
        if (data["hasNextPage"] != more or data["nextPage"] != (page + 1 if more else 0)
                or navigation is not None and any(n > inferred_pages for n in navigation)):
            raise Fault("heilongjiang_disclosure_navigation_counters_conflict", "site_data")
    contract = {"shape": "records", "rows_path": ["data", "list"], "success_statuses": [0],
                "pagination_path": ["data"], "request_page": page, "page_size": page_size}
    if rows is None:
        if total != 0:
            raise Fault("heilongjiang_disclosure_null_list_with_positive_total", "site_data")
        contract["null_list_empty_reviewed"] = True
    else:
        if type(rows) is not list or (not rows and not pagehelper_empty):
            raise Fault("heilongjiang_disclosure_list_shape_changed", "site_data")
        if rows and not exact_fields:
            raise Fault("heilongjiang_disclosure_reviewed_fields_required", "local")
        contract["field_sets"] = exact_fields

    parsed = decode_records(raw, contract, http_status=http_status)
    # The legacy counters can be zero with a full first page and a positive total.
    # Count pages using the verified page number, capacity and total instead.
    return ParsedArtifact(parsed.rows, parsed.empty, pagination={
        **parsed.pagination, "total_basis": "source_total",
        "all_pages_verified": False,
        "reported_total_covered_by_selected_rows": page == 1 and len(parsed.rows) == total,
        "reported_pages_placeholder": placeholder,
        "reported_has_next_page": data["hasNextPage"],
        **({"reported_pages_repeats_total": True} if observed_row_counter else {}),
    }, semantic_state="disclosure_directory_source_fields_only")


def replay_disclosure_first_page(raw: bytes, alias: str, contract: dict, *, http_status: int,
                                 empty_receipt: EmptyReceiptBinding | None = None) -> ParsedArtifact:
    """Apply a frozen alias profile after the caller binds the original to that menu.

    The observed shape is a replay expectation for that sample, not a claim that
    the same menu always has that shape or those rows.
    """
    try:
        profile = contract["menus"][alias]
        if (type(contract["schema_version"]) is not int or contract["schema_version"] != 1
                or contract["scope"] != "reviewed_page_one_shape_only"
                or type(contract["observed_page"]) is not int or contract["observed_page"] != 1
                or type(contract["observed_page_size"]) is not int or contract["observed_page_size"] < 1
                or type(profile["field_sets"]) is not list):
            raise ValueError("invalid_contract")
        fields = [contract["row_field_sets"][key] for key in profile["field_sets"]]
        expected_shape = profile["sample_shape"]
        if (expected_shape not in ("nonempty_data_list", "explicit_zero_total_null_list", "null_data_without_total")
                or bool(fields) != (expected_shape == "nonempty_data_list")):
            raise ValueError("invalid_contract_shape")
    except (KeyError, TypeError, ValueError):
        raise Fault("heilongjiang_disclosure_reviewed_alias_required", "local") from None
    parsed = decode_disclosure_page(raw, http_status=http_status, page=1, page_size=contract["observed_page_size"],
                                    field_sets=fields, empty_receipt=empty_receipt)
    shape = ("nonempty_data_list" if not parsed.empty else "explicit_zero_total_null_list"
             if parsed.pagination["reported_total"] == 0 else "null_data_without_total")
    if shape != expected_shape:
        raise Fault("heilongjiang_disclosure_replay_shape_changed", "site_data")
    return parsed


def replay_hourly_day(raw: bytes, alias: str, contract: dict, *, selected_date: str,
                      http_status: int) -> ParsedArtifact:
    """Verify the 24 observed wall-clock slots; retain source strings and row order.

    The selected date comes from the bound page controls. No timezone, unit or
    missing-day behavior is inferred from these three nonempty sample shapes.
    """
    try:
        day = date.fromisoformat(selected_date)
        if day.isoformat() != selected_date:
            raise ValueError("noncanonical_day")
        tomorrow = day + timedelta(days=1)
        profile = contract["menus"][alias]
        fields, numerical = profile["dom_fields"], profile["finite_numeric_strings"]
        if (type(contract["schema_version"]) is not int or contract["schema_version"] != 1
                or contract["scope"] != "hourly_selected_day_through_next_midnight"
                or type(fields) is not list or type(numerical) is not list
                or not numerical or len(set(numerical)) != len(numerical)
                or set(fields) != {"DATA_TIME", "NAME", *numerical} or len(fields) != len(set(fields))
                or {"DATA_TIME", "NAME"}.intersection(numerical)):
            raise ValueError("invalid_hourly_contract")
    except (KeyError, TypeError, ValueError, OverflowError):
        raise Fault("heilongjiang_hourly_reviewed_date_and_alias_required", "local") from None

    rows = _business_data(raw, http_status)
    expected = {f"{day.isoformat()}_{hour:02d}:00:00" for hour in range(1, 24)}
    expected.add(f"{tomorrow.isoformat()}_00:00:00")
    if type(rows) is not list or len(rows) != 24:
        raise Fault("heilongjiang_hourly_grid_changed", "site_data")
    exact = set(fields)
    if any(type(row) is not dict or set(row) != exact or any(type(val) is not str for val in row.values())
           for row in rows):
        raise Fault("heilongjiang_hourly_row_fields_changed", "site_data")
    if {row["DATA_TIME"] for row in rows} != expected:
        raise Fault("heilongjiang_hourly_grid_changed", "site_data")
    labels = {row["NAME"] for row in rows}
    if len(labels) != 1 or not next(iter(labels)).strip():
        raise Fault("heilongjiang_hourly_label_changed_within_grid", "site_data")
    parsed = decode_records(raw, {"shape": "records", "rows_path": ["data"], "success_statuses": [0],
                                  "field_sets": [sorted(fields)], "finite_numeric_fields": numerical},
                            http_status=http_status)
    return ParsedArtifact(parsed.rows, parsed.empty, semantic_state="hourly_wall_clock_grid_source_fields_only")


def _finite_number_text(value):
    if type(value) is not str or DECIMAL_TEXT.fullmatch(value) is None:
        return False
    try:
        return Decimal(value).is_finite()
    except InvalidOperation:
        return False


def _table_profile(contract, alias, scope):
    if (type(contract["schema_version"]) is not int or contract["schema_version"] != 1
            or contract["scope"] != scope):
        raise ValueError("unreviewed_scope")
    return contract["profiles"][contract["menus"][alias]]


def _exact_source_rows(rows, fields):
    exact = set(fields)
    return type(rows) is list and bool(rows) and all(type(row) is dict and set(row) == exact for row in rows)


def _finite_json_number(value):
    return type(value) is int or (type(value) is Decimal and value.is_finite())


def _replay_table(raw, fields, http_status, semantic_state):
    parsed = decode_records(raw, {"shape": "records", "rows_path": ["data"], "success_statuses": [0],
                                  "field_sets": [sorted(fields)]}, http_status=http_status)
    return ParsedArtifact(parsed.rows, parsed.empty, semantic_state=semantic_state)


@dataclass(frozen=True)
class PartialQuarterHourCurve(ParsedArtifact):
    missing_points: tuple[str, ...] = ()

    def summary(self) -> dict:
        return {**super().summary(), "missing_points": list(self.missing_points)}


def replay_quarter_hour_curve(raw: bytes, alias: str, contract: dict, *, http_status: int) -> ParsedArtifact:
    """Replay one bound row with columns 00:15 through 24:00, without changing values.

    HL063 may publish a partial grid. Preserve that row and report its missing
    points. Other menus still require all 96 points. The caller binds the date
    and scope to the external query.
    """
    try:
        profile = _table_profile(contract, alias, "quarter_hour_bound_nonempty_row")
        prefix, representation = profile["field_prefix"], profile["source_value_kind"]
        if prefix not in ("p", "v") or representation not in ("numeric_string", "json_number"):
            raise ValueError("unreviewed_curve_profile")
        allow_partial = profile.get("allow_partial_grid", False)
        if allow_partial is not False and (allow_partial is not True or alias != "HL063"
                                           or prefix != "v" or representation != "numeric_string"):
            raise ValueError("unreviewed_partial_curve_profile")
    except (KeyError, TypeError, ValueError):
        raise Fault("heilongjiang_curve_reviewed_alias_required", "local") from None

    fields = [f"{prefix}{minute // 60:02d}{minute % 60:02d}" for minute in range(15, 1441, 15)]
    rows = _business_data(raw, http_status)
    if type(rows) is not list or len(rows) != 1 or type(rows[0]) is not dict or not rows[0]:
        raise Fault("heilongjiang_curve_grid_changed", "site_data")
    actual = set(rows[0])
    if not actual.issubset(fields) or (not allow_partial and len(actual) != len(fields)):
        raise Fault("heilongjiang_curve_grid_changed", "site_data")
    for cell in rows[0].values():
        if representation == "numeric_string":
            valid = _finite_number_text(cell)
        else:
            valid = _finite_json_number(cell)
        if not valid:
            raise Fault("heilongjiang_curve_value_changed", "site_data")
    if len(actual) == len(fields):
        return _replay_table(raw, fields, http_status, "quarter_hour_curve_source_fields_only")
    parsed = _replay_table(raw, actual, http_status, "quarter_hour_curve_partial_source_fields")
    return PartialQuarterHourCurve(parsed.rows, parsed.empty, semantic_state=parsed.semantic_state,
                                  missing_points=tuple(field for field in fields if field not in actual))


def replay_large_table(raw: bytes, alias: str, contract: dict, *, http_status: int,
                       selected_month: str | None = None) -> ParsedArtifact:
    """Replay the reviewed nonempty long tables, retaining only source fields.

    The caller must first bind the original to the alias and selected period;
    the daily layouts have no date echo. The reviewed monthly shape has 30 day
    fields in a 31-day month. The directional layouts have three empty display
    columns absent from the response. ID only represents the displayed ordinal.
    """
    try:
        profile = _table_profile(contract, alias, "large_bound_nonempty_table")
        layout = profile["layout"]
        if layout == "two_hour_grid":
            labels, numeric = ["DEVICE"], [f"V{hour:02d}00" for hour in range(2, 25, 2)]
        elif layout == "directional_limits":
            labels, numeric = ["DEV"], ["F_LIMIT", "R_LIMIT"]
        elif layout == "selected_month_30_day_columns":
            labels = ["PLANTNAME", "GENERATORNAME"]
            numeric = ["CAPACITY", *(f"D{day:02d}" for day in range(1, 31))]
        else:
            raise ValueError("unreviewed_large_table_layout")
        monthly = layout == "selected_month_30_day_columns"
        if monthly:
            if type(selected_month) is not str or re.fullmatch(r"[0-9]{4}-(?:0[1-9]|1[0-2])", selected_month) is None:
                raise ValueError("canonical_month_required")
            month = date.fromisoformat(selected_month + "-01")
            if monthrange(month.year, month.month)[1] != 31:
                raise ValueError("unreviewed_calendar_length")
            fields = [*labels, "DYEAR", "DMONTH", *numeric]
        else:
            if selected_month is not None:
                raise ValueError("month_not_bound_for_layout")
            fields = ["ID", *labels, *numeric]
        if profile["dom_source_fields"] != fields:
            raise ValueError("unreviewed_large_table_fields")
    except (KeyError, TypeError, ValueError):
        raise Fault("heilongjiang_large_table_reviewed_alias_and_month_required", "local") from None

    rows = _business_data(raw, http_status)
    if not _exact_source_rows(rows, fields) or any(
        any(type(value) is not str for value in row.values()) or any(not row[label].strip() for label in labels)
        for row in rows
    ):
        raise Fault("heilongjiang_large_table_fields_changed", "site_data")
    ordinal = 0
    previous = None
    for row in rows:
        if monthly:
            if row["DYEAR"] != selected_month[:4] or row["DMONTH"] != selected_month[5:]:
                raise Fault("heilongjiang_large_table_month_changed", "site_data")
            valid = all(INTEGER_TEXT.fullmatch(row[field]) is not None for field in numeric)
        else:
            repeated = profile.get("allow_repeated_display_row") is True and previous == row
            if not repeated:
                ordinal += 1
            if row["ID"] != str(ordinal):
                raise Fault("heilongjiang_large_table_display_ordinal_changed", "site_data")
            valid = all(_finite_number_text(row[field]) for field in numeric)
            previous = row
        if not valid:
            raise Fault("heilongjiang_large_table_value_changed", "site_data")
    return _replay_table(raw, fields, http_status, "large_table_source_fields_only")


def replay_monthly_report(raw: bytes, alias: str, *, http_status: int, selected_month: str) -> ParsedArtifact:
    """Replay a query already bound to a portal monthly report and month.

    Keep source strings and row order, including duplicate rows. The two
    layouts are reviewed for 30- and 31-day months with nonempty results.
    """
    if alias not in ("HL065", "HL066"):
        raise Fault("heilongjiang_monthly_report_alias_unreviewed", "local")
    if type(selected_month) is not str or re.fullmatch(r"(?!0000)[0-9]{4}-(?:0[1-9]|1[0-2])", selected_month) is None:
        raise Fault("heilongjiang_monthly_report_month_required", "local")
    month = date.fromisoformat(selected_month + "-01")
    rows = _business_data(raw, http_status)
    semantic_state = "monthly_report_source_fields_only"
    if type(rows) is not list:
        raise Fault("heilongjiang_monthly_report_fields_changed", "site_data")
    if not rows:
        return ParsedArtifact([], True, semantic_state=semantic_state)

    calendar_days = monthrange(month.year, month.month)[1]
    if calendar_days < 30:
        raise Fault("heilongjiang_monthly_report_calendar_unreviewed", "site_data")
    day_count = 30 if alias == "HL065" else calendar_days
    labels = ["PLANTNAME", "GENERATORNAME"]
    numeric = ["CAPACITY", *(f"D{day:02d}" for day in range(1, day_count + 1))]
    fields = [*labels, "DYEAR", "DMONTH", *numeric]
    if alias == "HL066":
        numeric.append("NUM")
        fields.extend(("NUM", "AVERAGE"))
    if not _exact_source_rows(rows, fields):
        raise Fault("heilongjiang_monthly_report_fields_changed", "site_data")
    for row in rows:
        if row["DYEAR"] != selected_month[:4] or row["DMONTH"] != selected_month[5:]:
            raise Fault("heilongjiang_monthly_report_month_changed", "site_data")
        if (any(type(row[field]) is not str or not row[field].strip() for field in labels)
                or any(type(row[field]) is not str or INTEGER_TEXT.fullmatch(row[field]) is None for field in numeric)
                or (alias == "HL066" and not _finite_number_text(row["AVERAGE"]))):
            raise Fault("heilongjiang_monthly_report_value_changed", "site_data")
    return _replay_table(raw, fields, http_status, semantic_state)


def replay_positional_curves(raw: bytes, alias: str, contract: dict, *, http_status: int) -> ParsedArtifact:
    """Keep the bound source's 96 named numeric fields, with no clock projection.

    h01–h96 are source slots. The caller binds the original to the query; this
    shape cannot identify the menu, a date, a unit, or what a UI clock meant.
    """
    try:
        profile = _table_profile(contract, alias, "bound_positional_96_source_fields_only")
        if profile != {"field_prefix": "h", "source_value_kind": "json_number"}:
            raise ValueError("unreviewed_positional_profile")
    except (KeyError, TypeError, ValueError):
        raise Fault("heilongjiang_positional_reviewed_alias_required", "local") from None
    fields = [f"h{position:02d}" for position in range(1, 97)]
    rows = _business_data(raw, http_status)
    if not _exact_source_rows(rows, fields):
        raise Fault("heilongjiang_positional_fields_changed", "site_data")
    if any(not _finite_json_number(value) for row in rows for value in row.values()):
        raise Fault("heilongjiang_positional_number_changed", "site_data")
    return _replay_table(raw, fields, http_status, "positional_source_fields_clock_binding_unverified")


def _calendar_field(value, kind):
    if kind == "compact_date" and BARE_DATE.fullmatch(value):
        return date.fromisoformat(value)
    if kind == "local_minute" and LOCAL_MINUTE.fullmatch(value):
        return datetime.fromisoformat(value)
    if kind == "offset_timestamp" and OFFSET_TIMESTAMP.fullmatch(value):
        hour, minute = int(value[-5:-3]), int(value[-2:])
        if hour < 24 and minute < 60:
            return datetime.fromisoformat(value)
    raise ValueError("source_calendar_not_reviewed")


def replay_small_table(raw: bytes, alias: str, contract: dict, *, http_status: int,
                       selected_day: str | None = None, selected_choice: str | None = None) -> ParsedArtifact:
    """Replay bound scalars, schedules and descriptive text without deriving metrics.

    Date and choice checks are used only where the reviewed source echoed them.
    UI ordinals, metadata-only columns, and quantities in prose stay distinct.
    Unknown values or changed shapes are not converted to zero or empty.
    """
    try:
        profile = _table_profile(contract, alias, "bound_small_nonempty_table_source_fields_only")
        fields, count = profile["source_fields"], profile["row_shape"]
        if (type(fields) is not dict or not fields or any(
                type(field) is not str or not field or kind not in SMALL_FIELD_KINDS
                for field, kind in fields.items()) or count not in (
                    "single", "single_or_repeated", "nonempty", "same_name_values")):
            raise ValueError("unreviewed_small_table_fields")
        if count == "same_name_values" and (alias != "HL060" or fields != {"NAME": "text", "VALUE": "numeric_text"}):
            raise ValueError("unreviewed_same_name_values")
        day_check = profile.get("day_check")
        choice_field = profile.get("choice_field")
        if day_check == "selected_start_day":
            if fields.get("JHKGSJ") != "local_minute" or fields.get("JHWGSJ") != "local_minute":
                raise ValueError("unreviewed_plan_fields")
        elif day_check == "business_date_echo":
            if fields.get("BUSINESS_TIME") != "compact_date":
                raise ValueError("unreviewed_business_date_field")
        elif day_check is not None:
            raise ValueError("unreviewed_day_check")
        if day_check is not None:
            day = date.fromisoformat(selected_day)
            if selected_day != day.isoformat():
                raise ValueError("selected_day_not_canonical")
        elif selected_day is not None:
            raise ValueError("no_source_day_echo")
        if choice_field is not None:
            if fields.get(choice_field) != "text" or type(selected_choice) is not str or not selected_choice.strip():
                raise ValueError("selected_choice_required")
        elif selected_choice is not None:
            raise ValueError("no_source_choice_echo")
    except (KeyError, TypeError, ValueError):
        raise Fault("heilongjiang_small_table_reviewed_profile_and_bindings_required", "local") from None

    rows = _business_data(raw, http_status)
    if (not _exact_source_rows(rows, fields) or (count == "single" and len(rows) != 1)
            or (count == "single_or_repeated" and any(row != rows[0] for row in rows[1:]))):
        raise Fault("heilongjiang_small_table_fields_changed", "site_data")
    for row in rows:
        parsed_time = {}
        for field, kind in fields.items():
            value = row[field]
            if type(value) is not str or not value.strip():
                raise Fault("heilongjiang_small_table_string_required", "site_data")
            if kind == "numeric_text" and not _finite_number_text(value):
                raise Fault("heilongjiang_small_table_number_changed", "site_data")
            if kind not in ("text", "numeric_text"):
                try:
                    parsed_time[field] = _calendar_field(value, kind)
                except ValueError:
                    raise Fault("heilongjiang_small_table_calendar_changed", "site_data") from None
        if day_check == "selected_start_day":
            start, end = parsed_time["JHKGSJ"], parsed_time["JHWGSJ"]
            if start.date() != day or end <= start:
                raise Fault("heilongjiang_small_table_plan_interval_changed", "site_data")
        elif day_check == "business_date_echo" and parsed_time["BUSINESS_TIME"] != day:
            raise Fault("heilongjiang_small_table_business_date_changed", "site_data")
        if choice_field is not None and row[choice_field] != selected_choice:
            raise Fault("heilongjiang_small_table_choice_changed", "site_data")
    semantic_state = "small_table_source_fields_only"
    if count == "same_name_values":
        if any(row["NAME"] != rows[0]["NAME"] for row in rows[1:]):
            raise Fault("heilongjiang_small_table_choice_changed", "site_data")
        if len({Decimal(row["VALUE"]) for row in rows}) > 1:
            semantic_state = "small_table_same_name_multiple_values"
    return _replay_table(raw, fields, http_status, semantic_state)


def decode_candidate(raw: bytes, alias: str, contract: dict, *, http_status: int,
                     selected_period: str | None = None, selected_choice: str | None = None,
                     page: int | None = None, page_size: int | None = None,
                     empty_receipt: EmptyReceiptBinding | None = None) -> ParsedArtifact:
    """Decode a candidate after the caller has bound the original to its native query.

    Browsing, receipt binding and task admission belong to the caller. An empty
    flat response never supplies a schema for a later nonempty response.
    """
    profile = contract.get("profile")
    if profile not in {"directory", "flat", "monthly", "quarter_hour", "positional_curves",
                       "hourly", "large_tables", "small_tables", "whole_day_candidate"}:
        raise Fault("heilongjiang_candidate_profile_unreviewed", "local")
    if profile == "whole_day_candidate":
        if (not re.fullmatch(r"HL(?:024|025|062|063|022|030)WE?", alias)
                or selected_period != "2026-10-31" or page is not None):
            raise Fault("heilongjiang_whole_day_candidate_unreviewed", "local")
        rows = _business_data(raw, http_status)
        if type(rows) is not list or any(type(row) is not dict or not row for row in rows):
            raise Fault("heilongjiang_whole_day_records_required", "site_data")
        return ParsedArtifact(rows, not rows, semantic_state="whole_day_source_rows_coverage_unverified")
    if profile == "directory":
        return decode_disclosure_page(
            raw, http_status=http_status, page=page, page_size=page_size,
            field_sets=contract["field_sets"], empty_receipt=empty_receipt,
            reviewed_page_two_placeholders=contract.get("reviewed_page_two_placeholders", False),
            reviewed_later_page_placeholders=contract.get("reviewed_later_page_placeholders", False),
            reviewed_pagehelper_variant=contract.get("reviewed_pagehelper_variant", False),
        )
    data = _business_data(raw, http_status)
    if type(data) is not list:
        raise Fault("heilongjiang_candidate_flat_list_required", "site_data")
    if not data:
        return ParsedArtifact([], True, semantic_state="candidate_bound_empty_source_list")
    if profile == "monthly":
        return replay_monthly_report(raw, alias, http_status=http_status, selected_month=selected_period)
    if profile == "flat":
        fields = _reviewed_fields(contract["field_sets"])
        if not fields:
            raise Fault("heilongjiang_nonempty_schema_not_yet_observed", "site_data")
        string_fields = contract.get("string_fields", ())
        if contract.get("month_echo"):
            if not isinstance(selected_period, str) or not re.fullmatch(r"(?!0000)[0-9]{4}-(?:0[1-9]|1[0-2])", selected_period):
                raise Fault("heilongjiang_flat_month_binding_required", "local")
            if contract.get("calendar_day_fields"):
                last_day = monthrange(int(selected_period[:4]), int(selected_period[5:]))[1]
                trailing_fields = {f"D{day:02d}" for day in range(last_day + 1, 32)}
                fields = [[key for key in row_fields if key not in trailing_fields] for row_fields in fields]
                string_fields = set(string_fields) - trailing_fields
        options = {"shape": "records", "rows_path": ["data"], "success_statuses": [0], "field_sets": fields}
        if contract.get("finite_numeric_fields"):
            options["finite_numeric_fields"] = contract["finite_numeric_fields"]
        parsed = decode_records(raw, options, http_status=http_status)
        if any(type(row.get(key)) is not str for row in parsed.rows for key in string_fields):
            raise Fault("heilongjiang_flat_string_field_changed", "site_data")
        if contract.get("month_echo"):
            if any(row.get("DYEAR") != selected_period[:4] or row.get("DMONTH") != selected_period[5:]
                   for row in parsed.rows):
                raise Fault("heilongjiang_flat_month_changed", "site_data")
        return parsed
    detail = contract.get("reviewed_profile", {})
    if profile == "quarter_hour":
        return replay_quarter_hour_curve(raw, alias, detail, http_status=http_status)
    if profile == "positional_curves":
        return replay_positional_curves(raw, alias, detail, http_status=http_status)
    if profile == "hourly":
        return replay_hourly_day(raw, alias, detail, selected_date=selected_period, http_status=http_status)
    if profile == "large_tables":
        return replay_large_table(raw, alias, detail, http_status=http_status)
    if profile == "small_tables":
        fields = _table_profile(detail, alias, "bound_small_nonempty_table_source_fields_only")
        return replay_small_table(raw, alias, detail, http_status=http_status,
                                  selected_day=selected_period if fields.get("day_check") else None,
                                  selected_choice=selected_choice if fields.get("choice_field") else None)
    raise Fault("heilongjiang_candidate_profile_unreviewed", "local")
