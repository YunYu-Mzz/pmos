"""Bind one representative Heilongjiang PNG to a native table query."""

from decimal import Decimal
from hashlib import sha256
import json
import re

from .adapters.heilongjiang import _read_json
from .faults import Fault
from .platform import SUCCESS_STATUS, business_status


_EMPTY = re.compile(r"\s*(?:暂无数据|暂无记录|无数据|无记录|No data|No records)\s*", re.I)


def _same_json(left, right):
    if type(left) in (int, Decimal) and type(right) in (int, Decimal):
        return left == right
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(_same_json(left[k], right[k]) for k in left)
    if isinstance(left, list):
        return len(left) == len(right) and all(_same_json(a, b) for a, b in zip(left, right))
    return left == right


def _directory_row_matches(native, source, position):
    # The disclosure table expands `attachment` and displays null or absent values as an empty list.
    if type(native) is not dict or type(source) is not dict:
        return False
    raw_attachments = source.get("attachment", "")
    if raw_attachments is not None and not isinstance(raw_attachments, str):
        return False
    attachments = _read_json(raw_attachments.encode()) if raw_attachments else []
    if not isinstance(attachments, list):
        return False
    if "index" in native and "index" not in source and type(native["index"]) is int and native["index"] == position:
        native = {k: value for k, value in native.items() if k != "index"}
    return _same_json(native, {**source, "attachment": attachments})


def _visible_title(value):
    return " ".join(value.split())


def _directory_title_matches(source, cells):
    if not isinstance(source.get("title"), str):
        return False
    title = _visible_title(source["title"])
    if not title:
        return False
    visible = {_visible_title(cell) for cell in cells}
    if title in visible:
        return True
    # The disclosure table can decorate a pinned title without changing the
    # underlying row. Require both the observed badge and source pin metadata.
    top_date = source.get("topDate")
    return type(top_date) is int and top_date > 0 and f"[置顶] {title}" in visible


def _directory_display_matches(source, cells, headers):
    if headers == ["主体名称", "更新时间", ""]:
        name, updated = source.get("sourceName"), source.get("operateDate")
        return (len(cells) == 2 and isinstance(name, str) and bool(name.strip())
                and isinstance(updated, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", updated)
                and _visible_title(cells[0]) == _visible_title(name) and cells[1].strip() == updated[:10])
    return _directory_title_matches(source, cells)


def _only_hidden_directory_authors_changed(before, after, headers):
    if headers != ["标题", "更新时间", ""] or type(before) is not list or len(before) != len(after):
        return False
    hidden = {"author", "authorChineseName"}
    return all(type(old) is dict and type(new) is dict
               and _same_json({k: v for k, v in old.items() if k not in hidden},
                              {k: v for k, v in new.items() if k not in hidden})
               for old, new in zip(before, after))


def _query_responses(menu, plan, events, sources, controls_after):
    intents = [i for i, event in enumerate(events) if event["event"] == "menu_query_intent"]
    sends = [i for i, event in enumerate(events) if event["event"] == "business_request"]
    ends = [i for i, event in enumerate(events) if event["event"] == "business_response"]
    if len(intents) != 1 or not sends or len(sends) != len(ends) or len(sends) != len(sources):
        return None
    intent = events[intents[0]]
    if (intent.get("attempt_id") != plan["attempt_id"] or intent.get("alias") != plan["alias"]
            or intent.get("menu_id") != menu["id"] or intent.get("controls") != controls_after.get("controls")
            or controls_after.get("dropdowns")):
        return None
    responses = []
    previous_end = intents[0]
    for send_index, end_index, source in zip(sends, ends, sources):
        if source is None or not previous_end < send_index < end_index:
            return None
        sent, end = events[send_index], events[end_index]
        request_menu, method, path, http_status, raw, _ = source
        sequence = sent.get("sequence")
        if (any(event.get("menu_id") != menu["id"] for event in (sent, end, request_menu))
                or type(sequence) is not int or sequence != end.get("sequence")
                or responses and sequence != responses[-1]["sequence"] + 1
                or (method, path) != (sent.get("method"), sent.get("path"))
                or end.get("outcome") != "finished" or http_status != 200 or end.get("http_status") != http_status):
            return None
        try:
            envelope = _read_json(raw)
            code = business_status(envelope)
            if code not in SUCCESS_STATUS or code != end.get("business_status") or "data" not in envelope:
                return None
        except (Fault, ValueError, TypeError, UnicodeError, RecursionError):
            return None
        responses.append({"sequence": sequence, "route": (method, path), "raw": raw, "data": envelope["data"]})
        previous_end = end_index
    return responses


def _table_match(menu, status, data, survey, result, before_data):
    tables = data.get("tables", [])
    if data.get("loading") is not False or data.get("charts") or len(tables) != 1:
        return None
    table = tables[0]
    try:
        directory = menu.get("source") == "loaded_disclosure_component"
        wrapped = isinstance(result, dict) and "list" in result
        source_rows = result["list"] if wrapped else result
        total = result.get("total") if wrapped else None
        if not (source_rows is None or type(source_rows) is list) or total is not None and (type(total) is not int or total < 0):
            return None
        native = table["native_data"]
        rendered = table["rows"]
        if wrapped and type(result.get("pageNum")) is int:
            pagers = survey.get("pagination_details", [])
            if (len(pagers) != 1 or pagers[0].get("currentPage") != result["pageNum"]
                    or type(result.get("pageSize")) is int and pagers[0].get("pageSize") != result["pageSize"]
                    or total is not None and pagers[0].get("total") != total):
                return None
        if status == "queried_empty":
            if (source_rows not in (None, []) or total not in (None, 0) or rendered or native not in (None, [])
                    or not any(_EMPTY.fullmatch(text) for text in table.get("empty_text", []))):
                return None
            if directory and total is None and [pager.get("total") for pager in survey.get("pagination_details", [])] != [0]:
                return None
        else:
            if (not source_rows or type(native) is not list or len(source_rows) != len(native)
                    or len(rendered) != len(native) or table.get("viewport_rows", 0) < 1):
                return None
            previous = (before_data or {}).get("tables", [])
            if len(previous) == 1 and previous[0]["rows"] == rendered and previous[0]["native_data"] != native:
                if not (wrapped and directory and _only_hidden_directory_authors_changed(
                        previous[0]["native_data"], native, table.get("headers"))):
                    return None  # A visible result may still show its pre-click rows.
            checked_native = _read_json(json.dumps(native, ensure_ascii=False, allow_nan=False).encode())
            if not _same_json(checked_native, source_rows):
                if not (wrapped and directory
                        and all(_directory_row_matches(actual, source, index)
                                for index, (actual, source) in enumerate(zip(checked_native, source_rows)))):
                    return None
            if wrapped and directory and any(not _directory_display_matches(source, cells, table.get("headers"))
                                             for source, cells in zip(source_rows, rendered)):
                return None
    except (Fault, AttributeError, KeyError, ValueError, TypeError, UnicodeError, RecursionError):
        return None
    return {"source_rows": len(source_rows or []), "source_total": total}


def bind_query_image(menu, plan, assessment, data, survey, events, sources, controls_after, *, before_data=None):
    """Bind a settled native table to one response in the completed click window.

    A window with several responses needs a unique nonempty match, with no
    later response from the matched route that could supersede it.
    """
    status = assessment["status"]
    if status not in ("queried_nonempty", "queried_empty") or not survey.get("data_selector"):
        return None
    responses = _query_responses(menu, plan, events, sources, controls_after)
    if not responses or status == "queried_empty" and len(responses) != 1:
        return None
    matches = []
    for response in responses:
        table = _table_match(menu, status, data, survey, response["data"], before_data)
        if table is not None:
            matches.append((response, table))
    if len(matches) != 1:
        return None
    response, table = matches[0]
    if any(other["route"] == response["route"] and other["sequence"] > response["sequence"] for other in responses):
        return None
    return {"request_sequence": response["sequence"], "response_sha256": sha256(response["raw"]).hexdigest(),
            "business_requests_in_click_window": len(responses), **table, "representative_page_only": True}
