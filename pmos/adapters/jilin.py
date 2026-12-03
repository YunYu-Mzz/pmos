"""Pure decoders for the Jilin responses actually retained by reconnaissance.

No browser, login, HTTP client or production dispatcher is imported here.
PageHelper decoding and file validation reuse the reviewed Shanxi adapter.
MyBatis pages keep their original fields, ordering, duplicates, zero and null.
Decoding a stored page does not satisfy the official sampling lifecycle.
"""
from __future__ import annotations

from collections import Counter
from copy import deepcopy
from datetime import datetime
from decimal import Decimal, InvalidOperation
import hashlib
import io
import json
import re

from ..contracts import ParsedArtifact, canonical, reject_secrets, unit_from_response
from ..documents import extract as extract_documents
from ..faults import Fault
from ..periods import CHINA, PeriodError, parse
from ..validate import Response, evaluate
from . import shanxi

MAX_BYTES = 64 * 1024 * 1024
NUMBER = re.compile(r"-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?\Z")


def _fail(code):
    raise Fault("jilin_" + code, "site_data")


def _original(raw, contract):
    if not isinstance(raw, bytes) or not raw or len(raw) > MAX_BYTES:
        _fail("bounded_original_required")
    if contract.get("source_sha256") not in (None, hashlib.sha256(raw).hexdigest()):
        _fail("source_sha256_mismatch")


def _json(raw, contract, http_status):
    evaluate({"kind": "json"}, Response(http_status, "application/json", raw))
    try:
        payload = json.loads(raw, parse_float=Decimal,
                             parse_constant=lambda _: _fail("nonfinite_json"))
    except (ValueError, UnicodeError):
        _fail("json_expected")
    reject_secrets(payload)
    if not isinstance(payload, dict):
        _fail("envelope_object_required")
    key = contract.get("status_field", "status")
    value = payload.get(key)
    allowed = contract.get("success_statuses", [0, "0", 200, "200"])
    if type(value) not in (str, int) or value not in allowed or payload.get("success") is False:
        _fail("success_envelope_changed")
    if "data" not in payload:
        _fail("data_field_missing")
    return payload


def _bounds(data, rows, contract, *, mybatis):
    page_field, size_field = ("current", "size") if mybatis else ("pageNum", "pageSize")
    page, size, total = data.get(page_field), data.get(size_field), data.get("total")
    if (any(type(v) is not int for v in (page, size, total))
            or page < 1 or size < 1 or total < 0):
        _fail("pagination_metadata_invalid")
    pages = max(1, (total + size - 1) // size)
    expected = min(size, max(0, total - (page - 1) * size))
    if page > pages or len(rows) != expected:
        _fail("page_row_count_mismatch")
    reported = data.get("pages")
    # Jilin publications consistently report pages=0 with a valid nonempty
    # pageNum/pageSize/total. This is explicit source behaviour, not capacity.
    permitted_pages = {0 if total == 0 else pages}
    if not mybatis and contract.get("allow_zero_reported_pages") is True:
        permitted_pages.add(0)
    if not mybatis and contract.get("reported_pages_equals_total") is True:
        # All four retained member endpoints put the row total in `pages`.
        # Keep that original value and calculate pages from total/pageSize.
        permitted_pages.add(total)
    diagnostic_only = not mybatis and contract.get("shape") == "member_page" and contract.get("pages_diagnostic_only") is True
    if not diagnostic_only and reported is not None and (type(reported) is not int or reported not in permitted_pages):
        _fail("reported_page_count_mismatch")
    if diagnostic_only and type(reported) is not int:
        reported = None
    for name, actual in (("request_page", page), ("request_page_size", size)):
        if contract.get(name) not in (None, actual):
            _fail("request_response_pagination_mismatch")
    return {"page": page, "page_size": size, "reported_total": total,
            "reported_pages": reported, "expected_pages": pages, "last": page == pages,
            "selected_page_complete": True, "all_pages_verified": pages == 1,
            "zero_reported_pages": reported == 0 and total > 0}


def _period_echo(rows, contract):
    """Return an exact response value for the explicitly reviewed calendar column."""
    if "response_period_fields" not in contract:
        return (), None
    fields = contract["response_period_fields"]
    fmt = contract.get("response_period_format")
    if (not isinstance(fields, list) or not fields or
            any(not isinstance(field, str) or not field for field in fields) or
            len(set(fields)) != len(fields) or fmt not in ("iso_day", "compact_month")):
        _fail("period_echo_contract_invalid")
    if not rows:
        return (), None  # An empty response cannot attest to the submitted period.
    try:
        day = parse("day" if fmt == "iso_day" else "month", contract.get("expected_period"))
    except PeriodError:
        _fail("period_echo_expected_period_invalid")
    return fields, day.isoformat() if fmt == "iso_day" else day.isoformat()[:7].replace("-", "")


def _check_rows(rows, contract):
    if not isinstance(rows, list) or any(not isinstance(r, dict) for r in rows):
        _fail("object_rows_required")
    if rows and contract.get("nonempty_schema_observed") is False:
        _fail("nonempty_schema_not_yet_observed")
    period_fields, expected_period = _period_echo(rows, contract)
    for row in rows:
        for field in period_fields:
            if type(row.get(field)) is not str or row[field] != expected_period:
                _fail("period_echo_mismatch")
        if any(k not in row for k in contract.get("required_row_fields", [])):
            _fail("required_row_field_missing")
        for field, expected in contract.get("expected_fields", {}).items():
            if field not in row or row[field] != expected:
                _fail("scope_echo_mismatch")
        for field in contract.get("numeric_fields", []):
            if field in row and row[field] not in (None, ""):
                if _number(row[field]) is None:
                    _fail("numeric_field_changed")


def decode(raw: bytes, contract: dict, *, http_status: int = 200) -> ParsedArtifact:
    """Decode one explicitly selected original; never guess a business table."""
    _original(raw, contract)
    kind = contract.get("kind", "json")
    if kind == "pdf_tables":
        return decode_pdf_tables(raw, contract, http_status=http_status)
    if kind in ("attachment", "workbook"):
        return shanxi.decode(raw, {**contract, "kind": kind}, http_status=http_status)
    if kind != "json":
        _fail("contract_kind_unreviewed")
    value = _json(raw, contract, http_status)
    shape = contract.get("shape")
    data = value["data"]
    if shape == "licence_list":
        _check_rows(data, contract)
        return ParsedArtifact(deepcopy(data), not data, unit=unit_from_response(raw, contract))
    if shape not in {"mybatis_page", "pagehelper_page", "publication_page", "member_page"}:
        _fail("response_shape_unreviewed")
    if not isinstance(data, dict):
        _fail("page_object_missing")
    mybatis = shape == "mybatis_page"
    key = "records" if mybatis else "list"
    if key not in data:
        _fail("records_field_missing")
    rows = data[key]
    # Only a literal null list with total=0 is the observed empty PageHelper
    # publication shape; a missing field or nonempty null page is corruption.
    if rows is None and not mybatis and data.get("total") == 0 and contract.get("allow_null_empty_list") is True:
        rows = []
    _check_rows(rows, contract)
    pagination = _bounds(data, rows, contract, mybatis=mybatis)
    semantic = "source_fields_only"
    if not mybatis:
        # The transaction service uses code/success with the same PageHelper
        # data. Reuse only the already classified container; keep the original
        # code envelope and raw hash as the provenance of the returned rows.
        container = raw
        if contract.get("status_field") == "code":
            container = json.dumps({"status": value["code"], "data": json.loads(raw)["data"]},
                                   ensure_ascii=False).encode()
        reused = shanxi.decode(container, {
            "kind": "json", "shape": "publication_list" if shape == "publication_page" else "paged_records",
            "success_statuses": contract.get("success_statuses", [0, "0", 200, "200"]),
            "required_row_fields": contract.get("required_row_fields", []),
            **({"request_page": contract["request_page"]} if "request_page" in contract else {}),
            **({"request_page_size": contract["request_page_size"]} if "request_page_size" in contract else {})
        }, http_status=http_status)
        if canonical(reused.rows) != canonical(rows):
            _fail("reused_decoder_row_mismatch")
    if shape == "publication_page":
        semantic = "publication_metadata_only_content_not_decrypted"
    if shape == "member_page":
        semantic = "current_member_source_fields_only"
    pagination["duplicate_rows_preserved"] = duplicate_count(rows)
    return ParsedArtifact(deepcopy(rows), not rows, pagination=pagination,
                          unit=unit_from_response(raw, contract), semantic_state=semantic)


def duplicate_count(rows: list[dict]) -> int:
    return sum(n - 1 for n in Counter(canonical(r) for r in rows).values())


def _number(value):
    if type(value) is bool or value is None:
        return None
    text = str(value)
    if type(value) not in (int, float, Decimal, str) or not NUMBER.fullmatch(text):
        return None
    try:
        number = Decimal(text)
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def audit_rows(rows: list[dict], fields: list[str] | None = None) -> dict:
    """Counts and per-field arithmetic only, with no inferred units or dedupe."""
    fields = fields if fields is not None else sorted({k for row in rows for k in row})
    out = {}
    for key in fields:
        counts = Counter()
        numbers = []
        for row in rows:
            if key not in row:
                counts["missing"] += 1
            elif row[key] is None:
                counts["null"] += 1
            elif row[key] == "":
                counts["empty_string"] += 1
            else:
                number = _number(row[key])
                if number is not None:
                    numbers.append(number)
                    counts["zero"] += number == 0
                    counts["negative"] += number < 0
                else:
                    counts["non_numeric"] += 1
        out[key] = {**{k: counts[k] for k in ("missing", "null", "empty_string", "zero", "negative", "non_numeric")},
                    "numeric_count": len(numbers), "numeric_sum": str(sum(numbers, Decimal(0))) if numbers else None}
    return {"rows": len(rows), "duplicate_rows_preserved": duplicate_count(rows), "fields": out,
            "first_row_sha256": hashlib.sha256(canonical(rows[0])).hexdigest() if rows else None,
            "last_row_sha256": hashlib.sha256(canonical(rows[-1])).hexdigest() if rows else None,
            "source_rows_sha256": hashlib.sha256(canonical(rows)).hexdigest(),
            "numeric_sums_are_business_totals": False, "unit_inferred": False}


def decode_pages(pages: list[dict], contract: dict) -> ParsedArtifact:
    """Join contiguous individually hashed pages, preserving duplicate rows."""
    if not isinstance(pages, list) or not pages:
        _fail("page_receipts_required")
    rows, receipts = [], []
    expected = total = size = None
    for number, item in enumerate(pages, 1):
        raw = item.get("raw")
        if not isinstance(raw, bytes) or item.get("sha256") != hashlib.sha256(raw).hexdigest():
            _fail("page_sha256_mismatch")
        per_page = {k: v for k, v in contract.items() if k != "source_sha256"}
        result = decode(raw, {**per_page, "request_page": number}, http_status=item.get("http_status", 200))
        p = result.pagination
        if expected is None:
            expected, total, size = p["expected_pages"], p["reported_total"], p["page_size"]
        if (p["expected_pages"], p["reported_total"], p["page_size"]) != (expected, total, size):
            _fail("pagination_changed_between_pages")
        rows.extend(result.rows)
        receipts.append({"page": number, "sha256": item["sha256"], "rows": len(result.rows)})
    complete = len(pages) == expected and len(rows) == total
    return ParsedArtifact(rows, not rows, pagination={"received_pages": len(pages), "expected_pages": expected,
        "reported_total": total, "all_pages_verified": complete, "page_receipts": receipts,
        "duplicate_rows_preserved": duplicate_count(rows), "atomic_single_response_snapshot": False},
        semantic_state=result.semantic_state)


def publication_items(rows: list[dict], block: dict | None = None) -> list[dict]:
    """Reuse document period rules; keep raw rows and explicit ms timestamps.

    Returned attachment metadata is not an attempted or authorized download.
    The original encrypted content field is never fed to an HTML parser.
    """
    checked = []
    for source in rows:
        row = deepcopy(source)
        if not isinstance(row, dict):
            _fail("publication_object_required")
        raw = row.get("attachment")
        if isinstance(raw, str):
            try:
                files = json.loads(raw) if raw.strip() else []
            except ValueError:
                _fail("attachment_json_invalid")
        else:
            files = raw if raw is not None else []
        if not isinstance(files, list) or any(not isinstance(f, dict) or f.get("id") in (None, "")
                                             or not isinstance(f.get("name"), str) for f in files):
            _fail("attachment_fields_missing")
        stamp = row.get("operateDate")
        if stamp is not None and (type(stamp) not in (int, float) or not 10**12 <= stamp < 10**13):
            _fail("publication_epoch_ms_required")
        row["attachment"] = files
        checked.append(row)
    config = {"fields": {"id": "guid", "title": "title", "published": "operateDate"},
              "published_format": "epoch_ms", "attachments": {"path": "attachment", "id": "id", "name": "name"},
              "period": [{"title_regex": r"(20\d{2})年\s*(1[0-2]|0?[1-9])月", "kind": "month"}]}
    config.update(block or {})
    # Forbid an implicit conversion of seconds into milliseconds or a guessed
    # publication date. Stored originals remain untouched.
    return extract_documents(checked, config)


def format_publication_date(value) -> str | None:
    if value is None:
        return None
    if type(value) not in (int, float) or not 10**12 <= value < 10**13:
        _fail("publication_epoch_ms_required")
    return datetime.fromtimestamp(value / 1000, CHINA).date().isoformat()


def display_equal(value, text: str) -> bool:
    """Comparison only: no mutation of source null, zero or numeric strings."""
    text = " ".join(str(text).split())
    if value is None:
        return text in ("", "--", "-")
    if isinstance(value, (dict, list)):
        return False
    if " ".join(str(value).split()) == text:
        return True
    a, b = _number(value), _number(text.replace(",", ""))
    return a is not None and b is not None and a == b


def compare_table(rows: list[dict], table: dict, columns: list[dict]) -> dict:
    """Compare ordered source fields with a saved table and explicit mapping."""
    visible = table.get("rows")
    headers = table.get("headers")
    if not isinstance(visible, list) or not isinstance(headers, list):
        _fail("saved_table_required")
    # Repeated report headings are removed only when they exactly equal the
    # complete saved heading, never by assuming the first/last row is a header.
    visible = [r for r in visible if r != headers]
    mapping = []
    for binding in columns:
        field, column = binding["field"], binding["column"]
        if type(column) is not int or column < 0 or column >= len(headers):
            _fail("table_column_binding_invalid")
        mapping.append((field, column, binding.get("format")))
    counts_match = len(visible) == len(rows)
    checks = []
    for number, (row, shown) in enumerate(zip(rows, visible), 1):
        same = True
        for field, column, fmt in mapping:
            if field not in row or not isinstance(shown, list) or column >= len(shown):
                same = False
                break
            value = format_publication_date(row[field]) if fmt == "epoch_ms_date" else row[field]
            if fmt == "iso_datetime_date":
                if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}", value):
                    _fail("member_datetime_format_changed")
                value = value[:10]
            same = same and display_equal(value, shown[column])
        checks.append(same)
    return {"source_rows": len(rows), "visible_data_rows": len(visible), "row_count_match": counts_match,
            "mapped_columns": len(mapping), "matching_rows": sum(checks),
            "first_row_match": checks[0] if checks else counts_match,
            "last_row_match": checks[-1] if checks else counts_match,
            "all_mapped_values_match": bool(mapping) and counts_match and all(checks),
            "unmapped_columns": len(headers) - len(mapping), "semantic_acceptance_complete": False}


def decode_pdf_tables(raw: bytes, contract: dict, *, http_status: int = 200) -> ParsedArtifact:
    """Retain PDF grids with exact cell strings and page/table provenance.

    The two-rules reports change column count across months and revisions.
    Consequently no field is assigned by an assumed global column number.
    Empty cells and merged-cell nulls remain distinct. Source headings and
    explicit units accompany each grid; numeric acceptance is a later step.
    """
    _original(raw, contract)
    evaluate({"kind": "pdf"}, Response(http_status, "application/pdf", raw))
    try:
        import pdfplumber
    except ImportError:
        raise Fault("jilin_pdf_parser_unavailable", "local") from None
    rows = []
    page_count = table_count = 0
    non_table_pages = []
    with pdfplumber.open(io.BytesIO(raw)) as pdf:
        page_count = len(pdf.pages)
        if not 1 <= page_count <= contract.get("max_pages", 100):
            _fail("pdf_page_count_out_of_bounds")
        for page_number, page in enumerate(pdf.pages, 1):
            text = page.extract_text() or ""
            if any(phrase not in text for phrase in contract.get("required_first_page_text", []) if page_number == 1):
                _fail("pdf_title_binding_changed")
            unit_lines = [line.strip() for line in text.splitlines() if re.search(r"单位\s*[:：]", line)]
            tables = page.find_tables()
            if not tables and contract.get("require_table_on_every_page", True):
                _fail("pdf_table_missing")
            if not tables:
                non_table_pages.append({"page": page_number, "text": text,
                    "source_sha256": hashlib.sha256(raw).hexdigest()})
            for table_number, table in enumerate(tables, 1):
                cells = table.extract()
                if not isinstance(cells, list) or not cells or any(not isinstance(r, list) for r in cells):
                    _fail("pdf_grid_invalid")
                width = max(map(len, cells))
                if width < 2 or any(len(r) != width for r in cells):
                    _fail("pdf_grid_width_inconsistent")
                if any(c is not None and not isinstance(c, str) for r in cells for c in r):
                    _fail("pdf_cell_type_changed")
                allowed = contract.get("allowed_column_counts")
                if allowed is not None and width not in allowed:
                    _fail("pdf_column_layout_unreviewed")
                rows.append({"page": page_number, "table": table_number,
                    "bbox": list(table.bbox), "column_count": width,
                    "cells": cells, "unit_text": unit_lines,
                    "extraction": "pdfplumber_native_lines_no_ocr",
                    "source_sha256": hashlib.sha256(raw).hexdigest()})
                table_count += 1
    if not table_count:
        _fail("pdf_tables_missing")
    return ParsedArtifact(rows, False, pagination={"pdf_pages": page_count, "tables": table_count,
        "all_pdf_pages_examined": True, "non_table_pages": non_table_pages,
        "business_rows_and_totals_verified": False},
        semantic_state="pdf_source_grids_only_column_mapping_not_assumed")


def classify_two_rules_grids(grids: list[dict]) -> dict:
    """Separate observed numbered body rows from headers/summary cells.

    Retains the complete grids, so summary labels in merged cells are not
    discarded. This supports exact row/column review, not an inferred ledger.
    """
    body, remaining, headers = [], [], []
    for grid in grids:
        cells = grid["cells"]
        for index, record in enumerate(cells, 1):
            item = {"page": grid["page"], "table": grid["table"], "row": index, "cells": record}
            first = record[0]
            # Some originals place the first character of a long plant name
            # across the first grid boundary ("211 中"). Preserve the cell
            # exactly and accept only the explicit leading row number.
            sequence = re.match(r"^([1-9]\d*)(?:\s*[\u3400-\u9fffA-Za-z].*)?$", first.strip()) if isinstance(first, str) else None
            if sequence:
                body.append({**item, "sequence": int(sequence[1])})
            elif any(isinstance(cell, str) and "序号" in cell for cell in record):
                headers.append(item)
            else:
                remaining.append(item)
    sequences = [row["sequence"] for row in body]
    return {"body_rows": body, "header_rows": headers, "other_rows": remaining,
        "numbered_sequence_contiguous": bool(sequences) and sequences == list(range(1, len(sequences) + 1)),
        "first_sequence": sequences[0] if sequences else None, "last_sequence": sequences[-1] if sequences else None,
        "source_column_counts": sorted({g["column_count"] for g in grids}),
        "summary_rows_dropped": False, "numeric_columns_assigned": False,
        "zero_null_missing_distinction": "source_cell_strings_none_and_empty_preserved"}
