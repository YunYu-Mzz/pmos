"""Shared gate interface for the province's read-only candidate decoder."""
from datetime import datetime
import hashlib
import json
import re

from ..contracts import ParsedArtifact, VerifiedEmptyPlaceholder
from ..faults import Fault
from ..production_recheck import MATCHER_REQUIRED
from ..validate import classify_envelope
from .liaoning import LIMIT


PLAN_FIELDS = {"SBMC": "text", "JHKGSJ": "local_minute", "JHWGSJ": "local_minute"}
PLACEHOLDER_FIELDS = {"NAME", "dataTime", "khyy"}
LOCAL_MINUTE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}_[0-9]{2}:[0-9]{2}")
PLAN_LOCAL_TIME = re.compile(LOCAL_MINUTE.pattern + r"(?::[0-9]{2})?")


def _fields(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("duplicate_key")
    return value


def _not_json(_):
    raise ValueError("nonfinite_number")


def _reviewed_reply(raw):
    if type(raw) is not bytes or not 0 < len(raw) <= LIMIT:
        raise Fault("heilongjiang_response_size_invalid", "site_data")
    try:
        reply = json.loads(raw.decode("utf-8"), object_pairs_hook=_fields, parse_constant=_not_json)
    except (ValueError, RecursionError):
        raise Fault("heilongjiang_disclosure_invalid_json", "site_data") from None
    if fault := classify_envelope(reply, 200):
        raise fault
    if type(reply) is not dict or set(reply) != {"status", "message", "data"} or type(reply["message"]) is not str:
        raise Fault("heilongjiang_envelope_changed", "site_data")
    if type(reply["status"]) is not int or reply["status"] != 0:
        raise Fault("heilongjiang_success_code_changed", "site_data")
    return reply


def _marker(value):
    if type(value) is not str or len(value) != 1 or "\ud800" <= value <= "\udfff":
        raise Fault("heilongjiang_reviewed_marker_required", "local")
    return value


def _plan_end_marker(contract):
    try:
        detail = contract["reviewed_profile"]
        plan = detail["profiles"][detail["menus"]["HL033"]]
        if (type(detail["schema_version"]) is not int or detail["schema_version"] != 1
                or detail["scope"] != "bound_small_nonempty_table_source_fields_only"
                or plan["source_fields"] != PLAN_FIELDS or plan["row_shape"] != "nonempty"
                or plan["day_check"] != "selected_start_day" or plan.get("choice_field") is not None):
            raise ValueError()
    except (KeyError, TypeError, ValueError):
        raise Fault("heilongjiang_small_table_reviewed_profile_and_bindings_required", "local") from None
    return _marker(contract["planned_interval_end_marker"])


def _planned_interval(rows, period, marker):
    if type(rows) is not list:
        raise Fault("heilongjiang_candidate_flat_list_required", "site_data")
    if not rows:
        return ParsedArtifact([], True, semantic_state="candidate_bound_empty_source_list")
    for row in rows:
        if type(row) is not dict or row.keys() != PLAN_FIELDS.keys():
            raise Fault("heilongjiang_small_table_fields_changed", "site_data")
        if any(type(value) is not str for value in row.values()) or not row["SBMC"].strip():
            raise Fault("heilongjiang_small_table_string_required", "site_data")
        start, end = row["JHKGSJ"], row["JHWGSJ"]
        try:
            if not PLAN_LOCAL_TIME.fullmatch(start) or (end != marker and not PLAN_LOCAL_TIME.fullmatch(end)):
                raise ValueError()
            started = datetime.fromisoformat(start)
            finished = None if end == marker else datetime.fromisoformat(end)
        except ValueError:
            raise Fault("heilongjiang_small_table_calendar_changed", "site_data") from None
        if started.date().isoformat() != period or (finished is not None and finished < started):
            raise Fault("heilongjiang_small_table_plan_interval_changed", "site_data")
    return ParsedArtifact(rows, False, semantic_state="small_table_source_fields_only")


def _is_placeholder(row, marker):
    return (type(row) is dict and row.keys() == PLACEHOLDER_FIELDS
            and all(type(value) is str and value == marker for value in row.values()))


def _plan_placeholder(rows, config):
    if type(config) is not dict or set(config) != {"fields", "marker"} or config["fields"] != ["SBMC"]:
        raise Fault("heilongjiang_plan_placeholder_contract_invalid", "local")
    marker = config["marker"]
    if type(marker) is not str or not marker.strip() or re.search(r"[\ud800-\udfff]", marker):
        raise Fault("heilongjiang_plan_placeholder_contract_invalid", "local")
    if type(rows) is list:
        for row in rows:
            if type(row) is dict and row.get("SBMC") == marker:
                if len(rows) == 1 and row.keys() == {"SBMC"}:
                    return VerifiedEmptyPlaceholder([], True)
                raise Fault("heilongjiang_small_table_fields_changed", "site_data")
    return None


def _month_binding(contract):
    field, period = contract["month_field"], contract.get("expected_period")
    if (contract.get("profile") != "flat" or contract.get("month_echo")
            or not isinstance(field, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", field)
            or not isinstance(period, str) or not re.fullmatch(r"(?!0000)[0-9]{4}-(?:0[1-9]|1[0-2])", period)):
        raise Fault("heilongjiang_flat_month_binding_required", "local")
    return field, (int(period[:4]), int(period[5:]))


def _check_month_field(rows, field, month):
    if type(rows) is not list:
        return  # The existing decoder owns the empty/null proof and shape checks.
    for row in rows:
        value = row.get(field) if type(row) is dict else None
        try:
            if type(value) is not str or not LOCAL_MINUTE.fullmatch(value):
                raise ValueError()
            moment = datetime.fromisoformat(value)
        except ValueError:
            raise Fault("heilongjiang_flat_month_calendar_changed", "site_data") from None
        if (moment.year, moment.month) != month:
            raise Fault("heilongjiang_flat_month_changed", "site_data")


def _decode_reviewed(raw, contract):
    alias, profile = contract.get("_pmos_dataset"), contract.get("profile")
    hl033 = alias == "HL033" and profile == "small_tables"
    plan = hl033 and "planned_interval_end_marker" in contract
    plan_placeholder = hl033 and "placeholder_empty" in contract
    placeholder = alias == "HL015" and profile == "flat" and "placeholder_empty" in contract
    monthly = _month_binding(contract) if "month_field" in contract else None
    if not (plan or plan_placeholder or placeholder or monthly):
        return None
    if contract.get("request_page") is not None or contract.get("_pmos_scope"):
        raise Fault("heilongjiang_reviewed_unpaged_contract_required", "local")
    rows = _reviewed_reply(raw)["data"]
    if plan_placeholder and (empty := _plan_placeholder(rows, contract["placeholder_empty"])) is not None:
        return empty
    if plan:
        marker = _plan_end_marker(contract)
        return None if rows is None else _planned_interval(rows, contract["expected_period"], marker)
    if placeholder:
        config = contract["placeholder_empty"]
        if type(config) is not dict or set(config) != {"marker"}:
            raise Fault("heilongjiang_reviewed_marker_required", "local")
        marker = _marker(config["marker"])
        if type(rows) is list and any(_is_placeholder(row, marker) for row in rows):
            if len(rows) != 1:
                raise Fault("heilongjiang_flat_placeholder_mixed", "site_data")
            return VerifiedEmptyPlaceholder([], True)
    if monthly:
        _check_month_field(rows, *monthly)


class CandidateDecoder:
    def __init__(self, module):
        self.module = module

    def decode(self, raw, contract):
        if (reviewed := _decode_reviewed(raw, contract)) is not None:
            return reviewed
        page = contract.get("request_page")
        size = contract.get("request_page_size")
        value = json.loads(raw, object_pairs_hook=_fields)
        if (contract.get("profile") != "whole_day_candidate" and isinstance(value, dict)
                and "data" in value and value["data"] is None):
            if (set(value) != {"status", "message", "data"} or type(value["status"]) is not int
                    or value["status"] != 0 or not isinstance(value["message"], str)):
                raise Fault("heilongjiang_envelope_changed", "site_data")
            if not contract.get("_pmos_period_bound"):
                raise Fault(MATCHER_REQUIRED, "site_data")
            if page not in (None, 1):
                raise Fault("production_pagination_total_inconsistent", "site_data")
            pagination = None if page is None else {"page": page, "page_size": size, "reported_total": None,
                                                    "total_basis": "period_bound_null", "all_pages_verified": True}
            return ParsedArtifact([], True, pagination=pagination)
        del value
        choices = list(contract.get("_pmos_scope", {}).values())
        return self.module.decode_candidate(raw, contract["_pmos_dataset"], contract, http_status=200,
                                            selected_period=contract["expected_period"],
                                            selected_choice=choices[0] if len(choices) == 1 else None,
                                            page=page, page_size=size)

    def decode_pages(self, pages, contract):
        rows = []
        size = contract["request_page_size"]
        total = None
        expected = None
        for page, receipt in enumerate(pages, 1):
            raw = receipt["raw"]
            if hashlib.sha256(raw).hexdigest() != receipt["sha256"]:
                raise Fault("heilongjiang_page_digest_mismatch", "site_data")
            parsed = self.decode(raw, {**contract, "request_page": page,
                                       "_pmos_period_bound": receipt.get("period_bound", False)})
            page_info = parsed.pagination or {}
            if page_info.get("total_basis") == "period_bound_null" and len(pages) == 1:
                return parsed
            reported = page_info.get("reported_total")
            if type(reported) is not int or reported < 0 or (total is not None and total != reported):
                raise Fault("production_pagination_total_inconsistent", "site_data")
            total = reported
            expected = max(1, (total + size - 1) // size)
            if page > expected or len(parsed.rows) != min(size, max(0, total - (page - 1) * size)):
                raise Fault("production_pagination_total_inconsistent", "site_data")
            rows.extend(parsed.rows)
        return ParsedArtifact(rows, not rows, pagination={"reported_total": total, "expected_pages": expected,
            "received_pages": len(pages), "all_pages_verified": len(pages) == expected})
