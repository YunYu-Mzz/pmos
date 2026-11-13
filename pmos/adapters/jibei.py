"""Jibei retained work: exact native scope, page replies and listed attachments."""
from __future__ import annotations

from hashlib import sha256
import json
from pathlib import PurePath

from ..contracts import ParsedArtifact, canonical, reject_secrets
from ..validate import classify_envelope
from ..excel import check_document

BASE = "/px-settlement-infpubquery/ipDisclosureApply/"
PUBLICATION = {BASE + p for p in ("getData", "getDataJY", "getDataJykstzgk")}
MEMBERS = "/px-settlement-infpubquery/ipMembersDisclosureNew/queryMembersDisApply"
SERVICE = "/px-settlement-contract-service-ww/gkInformationOuter/gkInformationOuterDataGrid"
FILE = "/px-settlement-infpubmeex/fileService/download"
ACTIONS = {"publication": "listing", "members": "member_listing", "public_member_service": "service_listing"}


def strict_json(raw):
    def pairs(items):
        out = dict(items)
        if len(out) != len(items):
            raise ValueError("duplicate_json_key")
        return out

    def invalid(_):
        raise ValueError("nonfinite_json_number")

    return json.loads(raw, object_pairs_hook=pairs, parse_constant=invalid)


def old_key(kind, source, scope):
    return sha256(canonical({"kind": kind, "sourceId": source, "scope": scope})).hexdigest()


def work_scope(work, source):
    scope = strict_json(work["scope_json"])
    reject_secrets(scope)
    if (not isinstance(scope, dict) or work["source_id"] != source["id"]
            or work["identity"] != old_key(work["kind"], source["id"], scope)):
        raise ValueError("old_work_identity_changed")
    return scope


def page_scope(work, source):
    s = work_scope(work, source)
    family = source["family"]
    if not source["path"] or work["kind"] != ACTIONS.get(family):
        raise ValueError("retained_page_route_required")
    if family == "publication":
        if (set(s) != {"method", "path", "data", "pageNum", "pageSize"}
                or s["method"] != "POST" or s["path"] != source["path"] or s["path"] not in PUBLICATION
                or s["data"].get("marketId") != "PHBJB" or s["data"].get("menuId") != source["menu"]):
            raise ValueError("publication_scope_changed")
        page = s
        sizes = {10, 20, 50, 100, 200, 500, 1000}
    elif family == "members":
        if (s.get("method") != "POST" or s.get("path") != MEMBERS or source["path"] != MEMBERS
                or s.get("menuGuid") != source["menu"] or s.get("nativeView") != "marketShowQueryZHC"
                or not source["info_code"] or s.get("infoCode") != source["info_code"]):
            raise ValueError("member_scope_changed")
        data = s["params"]["data"]
        if data.get("marketId") != "PHBJB" or not isinstance(data.get("memberType"), str) or not data["memberType"]:
            raise ValueError("member_type_missing")
        page = s["params"]["pageInfo"]
        sizes = {10, 20, 50, 100}
    elif family == "public_member_service":
        if (source["id"] != "JB159" or source["path"] != SERVICE or s.get("menuGuid") != source["menu"]
                or s.get("marketId") != "PHBJB" or s.get("nativeAction") != "resolved_configured_service_read"
                or s.get("nativeView") != "http://pmos.jibei.sgcc.com.cn/psso?service=/pxf-trade-jibei/general-open-message-outer&openType=true"
                or s.get("membersType") not in {"10","20","30","50","60","80"}):
            raise ValueError("service_scope_changed")
        page = s
        sizes = {20}
    else:
        raise ValueError("unsupported_page_family")
    n, size = page["pageNum"], page["pageSize"]
    if type(n) != int or not 1 <= n <= 100000 or type(size) != int or size not in sizes:
        raise ValueError("page_bounds_changed")
    return s, n, size


def _original(work, raw):
    receipt = strict_json(work["receipt_json"])
    for record in (work, receipt):
        if (record.get("sha256") != sha256(raw).hexdigest() or type(record.get("bytes")) != int
                or record["bytes"] != len(raw)):
            raise ValueError("original_receipt_changed")
    if receipt["response"].get("status") != 200:
        raise ValueError("http_200_receipt_required")
    return receipt


def replay_page(work, source, raw, *, binding=None):
    scope, page, size = page_scope(work, source)
    receipt = _original(work, raw)
    family = source["family"]
    if work.get("error"):
        raise ValueError("work_error_preserved")
    if family == "public_member_service":
        if receipt.get("path") != SERVICE or canonical(receipt.get("serviceNativeScope")) != canonical(scope):
            raise ValueError("service_receipt_scope_changed")
    else:
        native_id = receipt.get("identity")
        if isinstance(native_id, dict) and family == "publication":
            params = (binding or {}).get("params", {})
            bound = (binding is not None and binding.get("viewId") == source["menu"] and binding.get("marketId") == "PHBJB"
                     and canonical(params.get("data")) == canonical(scope["data"])
                     and canonical(params.get("pageInfo", {}).get("pageNum")) == canonical(page)
                     and canonical(params.get("pageInfo", {}).get("pageSize")) == canonical(size)
                     and native_id.get("sourceId") == source["id"] and native_id.get("menuGuid") == source["menu"]
                     and native_id.get("marketId") == "PHBJB" and native_id.get("expectedPath") == source["path"]
                     and type(native_id.get("pageNum")) == int and native_id["pageNum"] == page)
        else:
            bound = native_id == work["identity"]
        if (not bound or receipt.get("path", source["path"]) != source["path"]
                or receipt.get("method", "POST") != "POST" or receipt.get("bound", True) is not True
                or receipt.get("requestBound", True) is not True):
            raise ValueError("page_receipt_scope_changed")
    parsed = decode_page(raw, family, page, size, members_type=scope.get("membersType"))
    rows, total = parsed.rows, parsed.pagination["reported_total"]
    for k, v in (("pageNum", page), ("pageSize", size)):
        if k in receipt and (type(receipt[k]) != int or receipt[k] != v):
            raise ValueError("receipt_page_changed")
    if "businessStatus" in receipt:
        actual = strict_json(raw)["status"]
        if type(receipt["businessStatus"]) != int or receipt["businessStatus"] != actual:
            raise ValueError("receipt_business_status_changed")
    for k, v in (("rows",len(rows)), ("total",total)):
        if type(work.get(k)) != int or work[k] != v or (k in receipt and (type(receipt[k]) != int or receipt[k] != v)):
            raise ValueError("saved_page_counts_changed")
    if work["status"] != ("saved" if rows else "empty"):
        raise ValueError("saved_page_state_changed")
    return parsed


def decode_page(raw, family, page, size, *, members_type=None, http_status=200):
    if family not in ACTIONS or http_status != 200 or type(page) != int or page < 1 or type(size) != int or size < 1:
        raise ValueError("exact_jibei_page_required")
    body = strict_json(raw)
    if not isinstance(body, dict):
        raise ValueError("native_business_envelope_required")
    fault = classify_envelope(body, http_status)
    if fault:
        raise fault
    codes = {0, 200} if family == "public_member_service" else {0}
    if type(body.get("status")) != int or body["status"] not in codes:
        raise ValueError("native_business_status_changed")
    data = body.get("data")
    if not isinstance(data, dict) or "total" not in data:
        raise ValueError("jibei_page_data_missing")
    rows, total = data.get("list"), data["total"]
    if (type(total) != int or total < 0 or type(data.get("pageNum")) != int or data["pageNum"] != page
            or type(data.get("pageSize")) != int or data["pageSize"] != size
            or page > max(1, (total + size - 1) // size)):
        raise ValueError("page_receipt_bounds_changed")
    if rows is None and "list" in data and total == 0:
        rows = []
    if not isinstance(rows, list) or len(rows) != min(size, max(0, total - (page-1)*size)):
        raise ValueError("page_row_count_changed")
    ids = set()
    for r in rows:
        k = "id" if family == "public_member_service" else "guid"
        if (not isinstance(r, dict) or not isinstance(r.get(k), str) or not r[k] or r[k] in ids
                or r.get("marketId", "PHBJB") != "PHBJB"
                or (family == "public_member_service" and r.get("membersType") not in (None, members_type))):
            raise ValueError("row_binding_changed")
        ids.add(r[k])
    return ParsedArtifact(rows, not rows, pagination={"page":page, "page_size":size,
                          "reported_total":total, "last":page*size >= total, "selected_page_complete":True})


def listed_files(work, source, parsed):
    """Old attachment keys bind the exact parent bytes, menu and publication."""
    files = {}
    if source["family"] != "publication":
        return files
    for row in parsed.rows:
        attached = strict_json(row.get("attachment") or "[]")
        if not isinstance(attached, list):
            raise ValueError("invalid_listed_files")
        for f in attached:
            if not isinstance(f, dict) or not all(isinstance(f.get(k), str) and f[k] for k in ("id", "name")):
                raise ValueError("missing_listed_file_identity")
            scope = {"method":"GET","path":FILE,"menuGuid":source["menu"],"publicationGuid":row["guid"],
                     "sourceListSha256":work["sha256"],"fileId":f["id"],"filename":f["name"]}
            key = old_key("attachment", source["id"], scope)
            if key in files:
                raise ValueError("ambiguous_listed_file")
            files[key] = scope
    return files


def replay_attachment(work, source, raw, parent, listed):
    scope = work_scope(work, source)
    if (work["kind"] != "attachment" or work["status"] != "saved" or work["parent_identity"] != parent["identity"]
            or scope != listed.get(work["identity"]) or scope["sourceListSha256"] != parent["sha256"]):
        raise ValueError("own_verified_parent_listing_required")
    receipt = _original(work, raw)
    if (receipt.get("identity") != work["identity"] or receipt.get("fileId") != scope["fileId"]
            or receipt.get("filename") != scope["filename"] or receipt.get("bound") is not True
            or receipt.get("method") != "GET" or receipt.get("path") != FILE):
        raise ValueError("file_receipt_binding_changed")
    info = check_document(raw)
    ext = PurePath(scope["filename"]).suffix.lower()
    if info["format"] != (".jpg" if ext == ".jpeg" else ext):
        raise ValueError("file_type_changed")
    return info


def next_publication_request(work, source, parent, parent_raw, binding):
    """Build one PMOS component call for a retained pending successor. No dispatch."""
    scope, n, size = page_scope(work, source)
    prior, previous, _ = page_scope(parent, source)
    parsed = replay_page(parent, source, parent_raw, binding=binding)
    if (source["family"] != "publication" or work["status"] != "pending" or work.get("error")
            or work["parent_identity"] != parent["identity"] or n != previous+1
            or canonical(scope) != canonical({**prior, "pageNum": n}) or parsed.pagination["last"]):
        raise ValueError("pending_contiguous_own_page_required")
    params = binding["params"]
    code = binding.get("infoCode")
    if (not code or code != source["info_code"] or binding.get("viewId") != source["menu"]
            or binding.get("marketId") != "PHBJB" or binding.get("nativeView") != source["component"]
            or canonical(params["data"]) != canonical(prior["data"])
            or canonical(params["pageInfo"].get("pageNum")) != canonical(previous)
            or canonical(params["pageInfo"].get("pageSize")) != canonical(size)):
        raise ValueError("own_native_component_required")
    reject_secrets(params)
    tab = bool({"jyjgJbxx","dwqyjbxx_flb"}.intersection(code.split(",")))
    path = BASE + ("getDataJY" if tab else "getDataJykstzgk" if code == "jyjg_jykstzgk" else "getData")
    if scope["path"] != path:
        raise ValueError("native_route_conflict")
    return {"transport":"component", "method":"POST", "frame":"/pxf-settlement-outnetpub/columnHomeLeftMenuNew",
            "component":source["component"], "match":{"viewId":source["menu"], "infoCode":code,
            "marketInfoTwo":"PHBJB", "queryParam":params, "total":parent["total"], "tabFlag":tab},
            "call":"handleCurrent", "args":[n], "path":path, "existing_frame_only":True,
            "required_native_body":{"data":scope["data"], "pageInfo.pageNum":n, "pageInfo.pageSize":size}}


def attachment_request(work, source, parent, verified_files, consumed_files):
    """Plan the listed native control; reuse is reviewed by fileId across menus."""
    scope = work_scope(work, source)
    if (work["kind"] != "attachment" or work["status"] != "pending" or work.get("error")
            or work.get("parent_identity") != parent["identity"] or parent["source_id"] != source["id"]
            or scope != verified_files.get(work["identity"]) or scope["sourceListSha256"] != parent["sha256"]
            or scope["fileId"] in consumed_files):
        raise ValueError("listed_attachment_already_consumed_or_unbound")
    args = {k:scope[k] for k in ("menuGuid","publicationGuid","fileId","filename")}
    return {"transport":"component", "method":"GET", "path":FILE, "existing_frame_only":True,
            "frame":"/pxf-settlement-outnetpub/columnHomeLeftMenuNew",
            "prepare":[{"script":"bind_jibei_file","args":{**args, "key":work["identity"]}}],
            "component":"unstructedMessage","match":{"__pmosJibeiFile":work["identity"]},
            "call":"__pmosJibeiDownload","args":[work["identity"]],
            "required_native_query":{"fileId":scope["fileId"]}}
