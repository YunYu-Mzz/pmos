"""Opt-in Heilongjiang evidence for bounded native disclosure page turns."""

from dataclasses import asdict
from hashlib import sha256
import json

from .adapters.heilongjiang import _read_json, decode_disclosure_page, replay_disclosure_first_page
from .adapters.heilongjiang_disclosure_paging import BoundDisclosurePage, reconcile_disclosure_query
from .browser.inspection import QUERY_CONTROLS_JS, QUERY_DATA_JS, SURVEY_JS
from .faults import Fault


NEXT = ".el-pagination:visible button.btn-next:visible"
JUMP = ".el-pagination:visible .el-pagination__jump input[type=number]:visible"
QUERY_FIELDS = {"operateTimeArr", "customInfoName", "sourceName", "marketId", "menuId"}
PAGER_FIELDS = {"pageSizes1", "pageSizes", "pageSize", "pageNum"}


def _digest(value):
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def plain_request_scope(alias, body):
    """Recognize only the reviewed plain request. Never inspect encrypted fields."""
    if alias != "HL236" or not isinstance(body, str) or len(body) > 32768:
        return None
    try:
        value = _read_json(body.encode())
        if type(value) is not dict or set(value) != {"data", "pageInfo"}:
            return None
        data, pager = value["data"], value["pageInfo"]
        if (type(data) is not dict or set(data) != QUERY_FIELDS or type(pager) is not dict or set(pager) != PAGER_FIELDS
                or type(pager["pageNum"]) is not int or type(pager["pageSize"]) is not int):
            return None
        return {"page": pager["pageNum"], "page_size": pager["pageSize"], "scope_sha256": _digest(
            {"data": data, "pageInfo": {k: v for k, v in pager.items() if k != "pageNum"}})}
    except (Fault, ValueError, UnicodeError, RecursionError):
        return None


def _equal(left, right):
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(_equal(left[k], right[k]) for k in left)
    if isinstance(left, list):
        return len(left) == len(right) and all(_equal(a, b) for a, b in zip(left, right))
    return left == right


async def _read_screen(frame, page_number):
    survey = await frame.evaluate(SURVEY_JS)
    data = await frame.evaluate(QUERY_DATA_JS)
    controls = await frame.evaluate(QUERY_CONTROLS_JS)
    try:
        pager, = survey["pagination_details"]
        table, = data["tables"]
        native, visible = table["native_data"], table["rows"]
        if (data["loading"] is not False or controls["dropdowns"] or not survey.get("data_selector")
                or any(type(pager.get(k)) is not int for k in ("currentPage", "pageSize", "total"))
                or pager["currentPage"] != page_number or pager["pageSize"] <= 0 or pager["total"] <= 0
                or not isinstance(native, list) or not native or len(native) != len(visible)):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise ValueError("observation_query_disclosure_page_not_settled") from None
    return survey, data, controls, pager


def _bind_display(data, parsed, *, browser_adds_empty_content=False):
    table, = data["tables"]
    # The reviewed native table expands the attachment string. Row index is
    # presentation metadata, not a source field or a cross-page identifier.
    native = _read_json(json.dumps(table["native_data"], ensure_ascii=False, allow_nan=False).encode())
    if len(native) != len(parsed.rows):
        raise ValueError("observation_query_disclosure_native_rows_changed")
    for actual, source in zip(native, parsed.rows):
        expected = {**source, "attachment": _read_json(source["attachment"].encode()) if source["attachment"] else []}
        if isinstance(actual, dict) and "index" in actual and "index" not in expected and type(actual["index"]) is int:
            actual = {k: v for k, v in actual.items() if k != "index"}
        if (browser_adds_empty_content and isinstance(actual, dict)
                and "content" not in expected and actual.get("content") == ""):
            actual = {k: v for k, v in actual.items() if k != "content"}
        if not _equal(actual, expected):
            raise ValueError("observation_query_disclosure_native_rows_changed")
    rendered_titles = [row.get("title") for row in parsed.rows]
    for title, cells in zip(rendered_titles, table["rows"]):
        if type(title) is not str:
            raise ValueError("observation_query_disclosure_visible_rows_changed")
        text = " ".join(title.split())
        if not any(" ".join(cell.split()) in (text, f"[置顶] {text}") for cell in cells):
            raise ValueError("observation_query_disclosure_visible_rows_changed")


def _observed_page_field_sets(raw, approved_fields):
    """Accept optional field combinations on pages that are also matched to the UI."""
    envelope = _read_json(raw)
    data = envelope.get("data") if isinstance(envelope, dict) else None
    rows = data.get("list") if isinstance(data, dict) else None
    required = {"guid", "title", "attachment"}
    if not isinstance(rows, list) or not rows or any(
        not isinstance(row, dict) or not required <= row.keys() <= approved_fields for row in rows
    ):
        raise ValueError("observation_query_disclosure_record_fields_changed")
    return sorted({tuple(sorted(row)) for row in rows})


async def observe_next_page(frame, menu, plan, contract, gate, run_phase, take_shots):
    """Capture an explicit query and the reviewed next pages, without retries."""

    async def click_next():
        await button.click(timeout=10000)

    query = None
    result = {"status": "unverified", "pages": [], "request_scope_unchanged_verified": False}
    phase = "first_page"
    try:
        first_request_evidence, first, query = await run_phase("query")
        # A protected failure is already handled by the existing gate.
        if gate.blocked:
            return result, query
        first_survey, first_data, controls, pager = await _read_screen(frame, 1)
        request_menu, method, path, code, raw = first[:5]
        if request_menu["menu_id"] != menu["id"]:
            raise ValueError("observation_query_disclosure_request_menu_changed")
        parsed_first = replay_disclosure_first_page(raw, plan["alias"], contract, http_status=code)
        profile = contract["menus"][plan["alias"]]
        browser_adds_empty_content = profile.get("browser_adds_empty_content") is True
        _bind_display(first_data, parsed_first, browser_adds_empty_content=browser_adds_empty_content)
        scope = _digest([menu["id"], plan["attempt_id"], controls, method, path])

        def bind(screen, parsed, response, request):
            _, data, _, pg = screen
            proof = {"page": pg["currentPage"], "page_size": pg["pageSize"], "ui_total": pg["total"],
                     "request": request, "response_sha256": sha256(response[4]).hexdigest(),
                     "ui_scope_sha256": scope, "data": data}
            bound = BoundDisclosurePage(scope, proof["response_sha256"], _digest(proof), request["sequence"],
                                        pg["currentPage"], pg["pageSize"], pg["total"], parsed)
            return proof, bound

        first_proof, bound_first = bind((first_survey, first_data, controls, pager), parsed_first, first,
                                       first_request_evidence)
        coverage = reconcile_disclosure_query((bound_first,))
        first_proof["screenshots"] = await take_shots(first_survey, 1)
        _, current_data, current_controls, current_pager = await _read_screen(frame, 1)
        if (current_data["tables"][0]["native_data"] != first_data["tables"][0]["native_data"]
                or current_data["tables"][0]["rows"] != first_data["tables"][0]["rows"]
                or current_controls != controls or current_pager != pager):
            raise ValueError("observation_query_disclosure_screenshot_state_changed")
        first_proof["table_fully_visible"] = first_data["tables"][0]["viewport"]["all_rendered_rows_and_columns_visible"]
        result["pages"].append(first_proof)
        phase = "next_page"
        tail = plan.get("disclosure_tail") is True
        if tail:
            start_page, last_page = profile["native_paging_tail"]
            if coverage.remaining_pages != last_page - 1:
                raise ValueError("observation_query_disclosure_page_count_changed")
        else:
            start_page, last_page = 2, plan.get("disclosure_last_page", 2)
        bound_pages = [bound_first]
        page_two_fields = profile.get("page_two_placeholder_fields") if plan["alias"] == "HL153" else None
        followup = profile.get("allow_native_two_page_followup") is True
        bounded_paging = "native_paging_limit" in profile
        if bounded_paging:
            if coverage.remaining_pages < last_page - 1:
                raise ValueError("observation_query_disclosure_page_count_changed")
        elif (last_page == 3 or page_two_fields or followup) and coverage.remaining_pages != last_page - 1:
            raise ValueError("observation_query_disclosure_page_count_changed")
        field_sets = [contract["row_field_sets"][key] for key in profile["field_sets"]]
        if page_two_fields:
            field_sets.append(contract["row_field_sets"][page_two_fields])
        if followup or bounded_paging:
            field_sets.extend(contract["row_field_sets"][key] for key in profile.get("later_page_field_sets", ()))
        if bounded_paging:
            approved_fields = set().union(*contract["row_field_sets"].values())
        for number in range(start_page, last_page + 1):
            if gate.closed or not coverage.remaining_pages:
                raise ValueError("observation_query_disclosure_next_control_unavailable")
            if tail and number == start_page:
                phase = "jump_page"
                jump = frame.locator(JUMP)
                if await jump.count() != 1 or not await jump.is_editable() or await jump.input_value() != "1":
                    raise ValueError("observation_query_disclosure_jump_control_unavailable")

                async def jump_to_tail():
                    await jump.fill(str(start_page), timeout=10000)
                    await jump.press("Enter", timeout=10000)

                next_request_evidence, response, _ = await run_phase("jump", jump_to_tail)
            else:
                phase = "next_page"
                button = frame.locator(NEXT)
                if await button.count() != 1 or not await button.is_enabled():
                    raise ValueError("observation_query_disclosure_next_control_unavailable")
                next_request_evidence, response, _ = await run_phase("next", click_next)
            if gate.blocked:
                return result, query
            screen = await _read_screen(frame, number)
            survey, data, current_controls, next_pager = screen
            if (current_controls != controls or response[:3] != first[:3]
                    or any(first_request_evidence[key] != next_request_evidence[key] for key in ("query", "body"))
                    or (next_pager["pageSize"], next_pager["total"]) != (pager["pageSize"], pager["total"])):
                raise ValueError("observation_query_disclosure_ui_scope_changed")
            result["unverified_later_page"] = {"pager": next_pager, "data": data,
                "request": next_request_evidence, "response_sha256": sha256(response[4]).hexdigest()}
            page_field_sets = _observed_page_field_sets(response[4], approved_fields) if bounded_paging else field_sets
            parsed = decode_disclosure_page(response[4], http_status=response[3], page=number,
                                            page_size=pager["pageSize"], field_sets=page_field_sets,
                                            reviewed_page_two_placeholders=bool(page_two_fields or (
                                                followup and parsed_first.pagination["reported_pages_placeholder"])),
                                            reviewed_later_page_placeholders=(bounded_paging
                                                and parsed_first.pagination["reported_pages_placeholder"]))
            _bind_display(data, parsed, browser_adds_empty_content=browser_adds_empty_content)
            if plan["alias"] == "HL236":
                first_request, next_request = first[5], response[5]
                if (first_request_evidence["query"] or not first_request or not next_request
                        or first_request["page"] != 1 or next_request["page"] != number
                        or first_request["page_size"] != next_request["page_size"]
                        or first_request["page_size"] != pager["pageSize"]
                        or first_request["scope_sha256"] != next_request["scope_sha256"]):
                    raise ValueError("observation_query_disclosure_plain_request_scope_changed")
            proof, bound_page = bind(screen, parsed, response, next_request_evidence)
            bound_pages.append(bound_page)
            coverage = reconcile_disclosure_query(tuple(bound_pages))
            proof["screenshots"] = await take_shots(survey, number)
            _, current_data, current_controls, current_pager = await _read_screen(frame, number)
            if (current_data["tables"][0]["native_data"] != data["tables"][0]["native_data"]
                    or current_data["tables"][0]["rows"] != data["tables"][0]["rows"]
                    or current_controls != controls or current_pager != next_pager):
                raise ValueError("observation_query_disclosure_screenshot_state_changed")
            proof["table_fully_visible"] = data["tables"][0]["viewport"]["all_rendered_rows_and_columns_visible"]
            result["pages"].append(proof)
            del result["unverified_later_page"]
        result["request_scope_unchanged_verified"] = plan["alias"] == "HL236"
        summary = asdict(coverage)
        if not result["request_scope_unchanged_verified"]:
            summary["state"] = "request_scope_unverified"
        result.update(status="ui_and_response_matched", conditional_coverage=summary)
        return result, query
    except (Fault, ValueError) as error:
        reason = error.code if isinstance(error, Fault) else str(error)
        if reason == "liaoning_record_fields_changed":
            reason = "observation_query_disclosure_record_fields_changed"
        result.update(reason=reason if reason.startswith(("observation_query_", "heilongjiang_")) else
                      "observation_query_disclosure_evidence_invalid", phase=phase)
        return result, query
