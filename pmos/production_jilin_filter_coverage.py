"""Scope proof and admission for Jilin. Raw rows and option values stay in the data directory."""
from collections import Counter
from contextlib import closing
import hashlib
import json
import re
import sqlite3

from . import paging, periods
from .adapters.jilin import decode
from .contracts import canonical
from .faults import Fault
from .engine import collection_page_scope
from .spec import scope_key


LEGACY_RECEIPT_SCHEMA = "jilin-filter-coverage/1"
RECEIPT_SCHEMA = "jilin-filter-coverage/2"
PAGED_OPTION_SCHEMA = "jilin-filter-coverage/3"
PAGED_OPTION_DATASETS = frozenset({"JL253", "JL254", "JL255", "JL262", "JL287", "JL291",
                                  "JL292", "JL293", "JL294", "JL296", "JL297"})
CROSS_PAGE_DUPLICATE = "jilin_filter_coverage_cross_page_duplicate"
RESUME_REFUNDED_PROOF = "resume-refunded-filter-proof"
RESUME_ZERO_TOTAL_PROOF = "resume-zero-total-filter-proof"
EMPTY_WITNESS_MODE = "default_and_options_empty"
VERIFIED_MODES = ("no_filters", "default_union", "default_covers_options", "option_scopes", EMPTY_WITNESS_MODE)
EMPTY_SLOT_WITNESS_OPTIONS = {"JL271": 96, "JL272": 96, "JL276": 24, "JL277": 24,
                              "JL278": 96, "JL279": 96, "JL283": 96, "JL286": 96}
EMPTY_SLOT_WITNESS_DAYS = frozenset({"2026-03-16", "2026-07-15", "2026-11-25"})
EMPTY_SCENARIO_WITNESS_MONTHS = frozenset({"2026-07", "2026-10"})
APPROVAL = "你直接监督codex一直到吉林稳定运行起来"
SHA256 = re.compile(r"[a-f0-9]{64}\Z")
SELECTOR = re.compile(r"filter_[1-9][0-9]*\Z")
OPTION = re.compile(r"option_[a-f0-9]{64}\Z")
REQUEST_FIELD = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*\Z")
FILTER_FIELD_KEYS = ("position", "kind", "label", "placeholder")
PUBLISHED_DAY = "2026-11-26"
PUBLISHED_DAY_COHORT = frozenset({"JL291", "JL292", "JL293", "JL294", "JL296", "JL297"})


def _digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def _failure(reason):
    raise ValueError("jilin_filter_coverage_" + reason)


def _scope_paths(tree, path=None):
    path = {} if path is None else path
    if tree is None:
        return [path]
    if not isinstance(tree, dict):
        _failure("invalid_native_tree")
    selector, options = tree.get("selector"), tree.get("options")
    if (not isinstance(selector, str) or not SELECTOR.fullmatch(selector) or selector in path
            or not isinstance(options, list) or not options):
        _failure("invalid_native_tree")
    branches, seen = [], set()
    for option in options:
        if not isinstance(option, dict):
            _failure("invalid_native_option")
        identity = option.get("id")
        if not isinstance(identity, str) or not OPTION.fullmatch(identity) or identity in seen or "child" not in option:
            _failure("invalid_native_option")
        seen.add(identity)
        branches.extend(_scope_paths(option["child"], {**path, selector: identity}))
    return branches


def _complete_rows(query, *, deduplicate_option=False, require_unique=False):
    if not isinstance(query, dict):
        _failure("query_missing")
    total, size, pages = query.get("total"), query.get("page_size"), query.get("pages")
    if type(total) is not int or total < 0 or type(size) is not int or size < 1 or not isinstance(pages, list):
        _failure("pagination_invalid")
    if len(pages) != max(1, (total + size - 1) // size):
        _failure("pages_incomplete")
    rows, page_fingerprints, duplicates = Counter(), [], 0
    for number, page in enumerate(pages, 1):
        expected = min(size, max(0, total - (number - 1) * size))
        if (not isinstance(page, dict) or type(page.get("number")) is not int or page["number"] != number
                or type(page.get("reported_total")) is not int or page["reported_total"] != total
                or not isinstance(page.get("rows"), list) or len(page["rows"]) != expected
                or any(not isinstance(row, dict) for row in page["rows"])):
            _failure("page_incomplete")
        members = Counter(_digest(row) for row in page["rows"])
        if deduplicate_option:
            duplicates += (rows & members).total()
            rows |= members
        else:
            if rows.keys() & members.keys():
                _failure("cross_page_duplicate")
            rows.update(members)
        page_fingerprints.append(_digest(page))
    if require_unique and len(rows) != total:
        _failure("default_distinct_total_mismatch")
    fingerprints = {"period": query.get("period"), "scope": query.get("scope"), "total": total,
                    "page_size": size, "pages": page_fingerprints}
    return rows, fingerprints, duplicates


def _matched_option_totals(default, by_scope, point_values):
    rows = [row for page in default["pages"] for row in page["rows"]]
    if not any("point" in row for row in rows):
        return 0
    if (set(point_values) != set(by_scope) or len(set(point_values.values())) != len(by_scope)
            or any(type(row.get("point")) not in (int, str) for row in rows)):
        _failure("option_total_binding_unverified")
    groups = Counter(str(row["point"]) for row in rows)
    for scope, query in by_scope.items():
        point = point_values[scope]
        if any(type(row.get("point")) not in (int, str) or str(row["point"]) != point
               for page in query["pages"] for row in page["rows"]):
            _failure("option_total_binding_unverified")
        if query["total"] != groups[point]:
            _failure("option_total_mismatch")
    return len(by_scope)


def _binding(spec):
    request = dict(spec.request)
    if "prepare" in request:
        request["prepare"] = [
            {**step, "args": {name: value for name, value in step["args"].items() if name != "filterScope"}}
            if step.get("script") == "jilin_bind_query" and step.get("args", {}).get("filterScope") == "{scope}"
            else step for step in request["prepare"]
        ]
    return _digest({"dataset": spec.id, "menu": spec.source.get("menu_path"),
                    "menu_identity": spec.source.get("menu_identity_sha256"),
                    "native_filter_request_binding": spec.source.get("native_filter_request_binding"),
                    "native_filter_default_absent": spec.source.get("native_filter_default_absent"),
                    **({"native_filter_default_blank": True} if spec.source.get("native_filter_default_blank") is True else {}),
                    **({"native_filter_member_page_size": member_filter_page_size(spec)} if member_filter_page_size(spec) else {}),
                    "period_kind": spec.period["kind"], "request": request, "response": getattr(spec, "response", None),
                    "decoder_contract": spec.source.get("decoder_contract")})


def _scopes_bind(spec, scopes):
    if set(scopes) != {scope_key(view) for view in spec.scopes}:
        return False
    request = spec.request
    prepare = [step.get("args", {}) for step in request.get("prepare", [])
               if step.get("script") == "jilin_bind_query"]
    mapping = spec.source.get("native_filter_request_binding")
    return (request.get("transport") == "component" and len(prepare) == 1
            and request.get("call") == "__pmosJilinQuery"
            and prepare[0].get("filterScope") == "{scope}"
            and isinstance(mapping, dict) and set(mapping) == {selector for view in spec.scopes for selector in view}
            and all(isinstance(path, str) and re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", path)
                    for path in mapping.values())
            and len(set(mapping.values())) == len(mapping)
            and all(SELECTOR.fullmatch(label) and OPTION.fullmatch(value)
                    for view in spec.scopes for label, value in view.items()))


def coverage_receipt(spec, native_tree, native_snapshot_sha256, period, default, by_scope, *,
                     schema=RECEIPT_SCHEMA, empty_views=None, verify_empty_round=False, point_values=None):
    views = _scope_paths(native_tree)
    paged_options = schema == PAGED_OPTION_SCHEMA
    if paged_options and (spec.id not in PAGED_OPTION_DATASETS or verify_empty_round or native_tree is None):
        _failure("paged_option_policy_unverified")
    if not isinstance(native_snapshot_sha256, str) or not SHA256.fullmatch(native_snapshot_sha256):
        _failure("native_evidence_missing")
    receipt = {"schema": schema, "dataset": spec.id, "binding": _binding(spec),
               "native_snapshot_sha256": native_snapshot_sha256, "native_tree_sha256": _digest(native_tree)}
    if native_tree is None:
        if verify_empty_round or default is not None or by_scope != {}:
            _failure("unexpected_scope_queries")
        return {**receipt, "mode": "no_filters", "scopes": []}
    try:
        periods.validate(spec.period["kind"], period)
    except (TypeError, ValueError):
        _failure("invalid_witness_period")
    scopes = sorted(scope_key(view) for view in views)
    if len(set(scopes)) != len(scopes) or not isinstance(by_scope, dict) or set(by_scope) != set(scopes):
        _failure("scope_queries_incomplete")
    if not isinstance(default, dict) or default.get("period") != period or default.get("scope") != "":
        _failure("query_period_mismatch")
    default_rows, default_pages, _ = _complete_rows(default, require_unique=paged_options)
    combined = Counter()
    scoped_pages = {}
    option_duplicates = {}
    for key in scopes:
        query = by_scope[key]
        if not isinstance(query, dict) or query.get("period") != period or query.get("scope") != key:
            _failure("query_scope_mismatch")
        rows, scoped_pages[key], duplicates = _complete_rows(query, deduplicate_option=paged_options)
        if duplicates:
            option_duplicates[key] = duplicates
        combined |= rows
    queries_sha256 = _digest({"default": default_pages, "scopes": scoped_pages})
    if verify_empty_round:
        if default_rows or combined:
            _failure("empty_witness_nonempty")
        return {**receipt, "period": period, "scopes": scopes, "queries_sha256": queries_sha256}
    if not default_rows and not combined:
        _failure("nonempty_witness_required")
    if schema == LEGACY_RECEIPT_SCHEMA:
        default_unique, option_unique = set(default_rows), set(combined)
        return {**receipt, "mode": "default_union" if default_unique == option_unique else "option_scopes",
                "period": period, "scopes": scopes, "default_rows": len(default_unique),
                "option_union_rows": len(option_unique), "missing_from_default": len(option_unique - default_unique),
                "only_in_default": len(default_unique - option_unique), "queries_sha256": queries_sha256}
    if default_rows and not combined:
        if not isinstance(empty_views, dict) or set(empty_views) != set(scopes):
            _failure("empty_option_views_required")
        receipt["empty_views_sha256"] = _digest(empty_views)
    missing = (combined - default_rows).total()
    only_default = (default_rows - combined).total()
    mode = "option_scopes" if missing else "default_covers_options" if only_default else "default_union"
    if paged_options:
        receipt["option_cross_page_duplicates"] = option_duplicates
        if not missing:
            receipt["option_totals_matched"] = _matched_option_totals(default, by_scope, point_values or {})
    return {**receipt, "mode": mode, "period": period, "scopes": scopes, "default_rows": default_rows.total(),
            "option_union_rows": combined.total(), "missing_from_default": missing, "only_in_default": only_default,
            "queries_sha256": queries_sha256}


def _artifact(evidence_dir, digest):
    if not isinstance(digest, str) or not SHA256.fullmatch(digest):
        _failure("invalid_original_reference")
    path = evidence_dir / "originals" / digest
    if path.resolve() != path or not path.is_file():
        _failure("original_missing")
    payload = path.read_bytes()
    if hashlib.sha256(payload).hexdigest() != digest:
        _failure("original_sha_mismatch")
    return payload


def option_id(dataset, position, option):
    return "option_" + _digest([dataset, position, option["label"], option["value"]])


def resolve_option(dataset, selection, source):
    if not isinstance(selection, dict) or not selection or any(
            not isinstance(selector, str) or not SELECTOR.fullmatch(selector) for selector in selection):
        _failure("invalid_native_option")
    survey = json.loads(source)
    if survey.get("dataset") != dataset or survey.get("complete") is not True:
        _failure("native_evidence_context_mismatch")
    tree = tree_from_survey(survey)
    if survey.get("branches") is not None:
        if selection not in _scope_paths(tree):
            _failure("unknown_native_option")
        current, resolved = survey["branches"], []
        while current is not None:
            field, choices = current["field"], current["options"]
            position = field["position"]
            identity = selection[f"filter_{position}"]
            option, = [item for item in choices if not item["disabled"] and option_id(dataset, position, item) == identity]
            resolved.append({"field": field, "option": option, "options": choices})
            current = current["children"].get(identity)
        return resolved
    selector, identity = next(iter(selection.items()))
    position = int(selector.removeprefix("filter_"))
    if len(selection) != 1 or tree is None or tree["selector"] != selector or identity not in {row["id"] for row in tree["options"]}:
        _failure("unknown_native_option")
    field, = [entry for entry in survey["controls"] if entry["position"] == position and not entry["pagination"]]
    choices, = [entry["options"] for entry in survey["opened"] if entry["position"] == position]
    option, = [entry for entry in choices if not entry["disabled"] and option_id(dataset, position, entry) == identity]
    return {"field": field, "option": option, "options": choices}


def bind_native_option(spec, selection, request, survey):
    native = resolve_option(spec.id, selection, survey)
    mapping = spec.source.get("native_filter_request_binding")
    match = snapshot_filter_match(spec, request)
    member_size = member_filter_page_size(spec)
    if (not isinstance(mapping, dict) or set(mapping) != set(selection) or not isinstance(match, dict)
            or not (match or member_size)):
        _failure("scope_request_match_unreviewed")
    fields = dict(match)
    for item in [native] if isinstance(native, dict) else native:
        path = mapping[f"filter_{item['field']['position']}"]
        if not isinstance(path, str) or not REQUEST_FIELD.fullmatch(path) or path in fields:
            _failure("scope_request_match_unreviewed")
        if member_size:
            if not item["field"].get("multiple") or path != "data.generatorType":
                _failure("scope_request_match_unreviewed")
            fields[path] = [item["option"]["value"]]
        else:
            if item["field"].get("multiple"):
                _failure("scope_request_match_unreviewed")
            fields[path] = item["option"]["value"]
    return {**request, "_jilin_filter_selection": native,
            "match_request_body": fields}


def member_filter_page_size(spec):
    if (spec.id == "JL594" and spec.period["kind"] == "snapshot"
            and spec.source.get("native_filter_member_page_size") == 500
            and spec.source.get("native_filter_request_binding") == {"filter_1": "data.generatorType"}):
        return 500
    return None


def status_snapshot_filter(spec):
    return (spec.id == "JL225" and spec.period["kind"] == "snapshot"
            and spec.request.get("path") == "/px-settlement-infpubmeex/ipApplyDisclosureInfo/queryPage"
            and spec.request.get("pagination", {}).get("page") == "args.1"
            and spec.source.get("native_filter_request_binding") == {"filter_1": "data.state"}
            and spec.source.get("native_filter_default_blank") is True)


def snapshot_filter_match(spec, request):
    match = request.get("match_request_body", {})
    if not status_snapshot_filter(spec):
        return match
    args = request.get("args", [])
    if (not isinstance(match, dict) or len(args) != 3 or type(args[1]) is not int or args[1] < 1
            or type(args[2]) is not int or args[2] != spec.request["pagination"]["page_size"]
            or {"pageInfo.pageNum", "pageInfo.pageSize"} & match.keys()):
        _failure("scope_request_match_unreviewed")
    return {**match, "pageInfo.pageNum": args[1], "pageInfo.pageSize": args[2]}


def default_filter_wire_mode(spec):
    absent = spec.source.get("native_filter_default_absent") is True
    blank = spec.source.get("native_filter_default_blank") is True
    if member_filter_page_size(spec):
        return None if absent or blank else "empty_array"
    if absent != blank:
        return "absent" if absent else "blank"
    return None


def empty_witness_rule(spec):
    mode = default_filter_wire_mode(spec)
    fields = list(spec.source.get("native_filter_request_binding", {}).values())
    if spec.id in EMPTY_SLOT_WITNESS_OPTIONS and spec.period["kind"] == "day" and (mode, fields) == ("absent", ["point"]):
        days = EMPTY_SLOT_WITNESS_DAYS
        if spec.id == "JL272":
            days = (days - {"2026-11-25"}) | {"2026-11-23"}
        return days, EMPTY_SLOT_WITNESS_OPTIONS[spec.id]
    if spec.id == "JL304" and spec.period["kind"] == "month" and (mode, fields) == ("blank", ["data.marketId"]):
        return EMPTY_SCENARIO_WITNESS_MONTHS, 27
    if mode == "blank" and status_snapshot_filter(spec):
        return frozenset({"2026-11-25"}), 10
    return None


def default_filter_request(spec, request):
    paths = tuple(spec.source["native_filter_request_binding"].values())
    mode = default_filter_wire_mode(spec)
    if mode == "absent":
        return {**request, "_jilin_filter_default_absent": paths}
    fields = snapshot_filter_match(spec, request)
    if (mode not in ("blank", "empty_array") or not isinstance(fields, dict) or mode == "blank" and not fields
            or set(paths) & fields.keys()):
        _failure("scope_default_request_unreviewed")
    value = [] if mode == "empty_array" else ""
    return {**request, "match_request_body": {**fields, **dict.fromkeys(paths, value)}}


def scope_request(spec, instance, selection, request, *, admitted=None):
    directory = evidence_directory(instance)
    if (admitted if admitted is not None else coverage_status(
            None, {spec.id: spec}, instance=instance)[spec.id]) != "option_scopes":
        _failure("scope_admission_required")
    raw = (directory / (spec.id + ".json")).read_bytes()
    if hashlib.sha256(raw).hexdigest() != spec.source["filter_coverage_sha256"]:
        _failure("scope_admission_changed")
    receipt = json.loads(raw)
    bindings = [step.get("args", {}).get("filterScope") for step in request.get("prepare", [])
                if step.get("script") == "jilin_bind_query"]
    if bindings != [selection]:
        _failure("scope_request_match_unreviewed")
    scoped = bind_native_option(spec, selection, request, _artifact(directory, receipt["witness"]["native"]))
    if member_filter_page_size(spec) and scoped["args"][1] == 1:
        scoped["_jilin_cold_menu_retry"] = True
    return scoped


def _native_options(dataset, position, choices):
    if type(position) is not int or position < 1 or not isinstance(choices, list):
        _failure("native_options_missing")
    options = []
    values_seen = set()
    for option in choices:
        if not isinstance(option, dict) or type(option.get("disabled")) is not bool:
            _failure("invalid_native_option")
        if option["disabled"]:
            continue
        if (not isinstance(option.get("label"), str) or not option["label"].strip()
                or type(option.get("value")) not in (str, int, float)):
            _failure("invalid_native_option")
        value = canonical(option["value"])
        if value in values_seen:
            _failure("ambiguous_native_option")
        values_seen.add(value)
        options.append(option_id(dataset, position, option))
    if not options:
        _failure("native_options_missing")
    return options


def _branch_tree(dataset, branch, selectors):
    if not isinstance(branch, dict) or not isinstance(branch.get("field"), dict) or not isinstance(branch.get("children"), dict):
        _failure("native_cascade_not_verified")
    field, children = branch["field"], branch["children"]
    expected, *remaining = selectors
    if (field.get("pagination") is not False or field.get("disabled") is not False or field.get("multiple") is not False
            or field.get("modelBound") is not True or field.get("kind") not in ("select", "element")
            or any(key not in field or key not in expected or field[key] != expected[key] for key in FILTER_FIELD_KEYS)):
        _failure("native_cascade_not_verified")
    position = field["position"]
    options = _native_options(dataset, position, branch.get("options"))
    if set(children) != (set(options) if remaining else set()):
        _failure("native_cascade_not_verified")
    return {"selector": f"filter_{position}", "options": [
        {"id": identity, "child": _branch_tree(dataset, children[identity], remaining) if remaining else None}
        for identity in options]}


def fixed_member_filter(dataset, selectors, member_type):
    if dataset not in {"JL595", "JL596", "JL597"} or len(selectors) != 1 or not isinstance(member_type, str) or not member_type:
        return None
    field, = selectors
    value = field.get("nativeValue")
    if (field.get("label") == "主体类型" and field.get("kind") == "element" and field.get("modelBound") is True
            and field.get("disabled") is True and field.get("multiple") is False
            and type(value) in (str, int) and str(value) == member_type):
        return field
    return None


def tree_from_survey(survey):
    fields = survey.get("controls")
    if not isinstance(fields, list) or any(not isinstance(field, dict) for field in fields):
        _failure("native_controls_missing")
    selectors = [field for field in fields if field.get("pagination") is False]
    if "fixed_member_type" in survey:
        if (fixed_member_filter(survey.get("dataset"), selectors, survey["fixed_member_type"]) is None
                or survey.get("opened") != [] or survey.get("branches") is not None):
            _failure("fixed_member_type_unverified")
        selectors = []
    if (type(survey.get("control_count")) is not int or len(selectors) != survey["control_count"]
            or any(type(field.get("pagination")) is not bool for field in fields)):
        _failure("native_control_count_mismatch")
    if survey.get("branches") is not None:
        if not 2 <= len(selectors) <= 3:
            _failure("native_cascade_not_verified")
        tree = _branch_tree(survey["dataset"], survey["branches"], selectors)
    elif not selectors:
        return None
    else:
        if len(selectors) != 1 or selectors[0].get("kind") not in ("select", "element"):
            _failure("native_cascade_not_verified")
        field = selectors[0]
        if field.get("multiple") and not (survey.get("dataset"), field.get("label"), field.get("position"),
                                           field.get("kind"), field.get("nativeValue")) == (
                "JL594", "电源类型", 1, "element", []):
            _failure("native_cascade_not_verified")
        if selectors[0].get("modelBound") is not True:
            _failure("native_filter_model_not_bound")
        if survey["dataset"] == "JL225" and (field.get("label") != "状态" or field.get("nativeValue") != ""):
            _failure("native_filter_model_not_bound")
        opened = survey.get("opened")
        position = selectors[0].get("position")
        if (not isinstance(opened, list) or len(opened) != 1 or not isinstance(opened[0], dict)
                or opened[0].get("position") != position):
            _failure("native_options_missing")
        options = _native_options(survey["dataset"], position, opened[0].get("options"))
        tree = {"selector": f"filter_{position}", "options": [{"id": identity, "child": None} for identity in options]}
    _scope_paths(tree)
    return tree


def proof_retry_attempts(ledger, dataset, period, scope, proof_id):
    if not ledger._table_exists("jilin_attempt_reviews"):
        return ()
    rows = ledger.db.execute(
        "SELECT r.attempt_id,r.entry_json,r.approval FROM jilin_attempt_reviews r JOIN attempts a ON a.id=r.attempt_id "
        "WHERE (a.dataset,a.period,a.scope)=(?,?,?) ORDER BY r.attempt_id", (dataset, period, scope),
    ).fetchall()
    retries = []
    for row in rows:
        entry = json.loads(row["entry_json"])
        if not (entry.get("decision") in (RESUME_REFUNDED_PROOF, RESUME_ZERO_TOTAL_PROOF)
                or entry.get("automatic_timeout") is True and entry.get("resume_page") is True):
            continue
        if (entry.get("no_original") is not (entry.get("decision") != RESUME_ZERO_TOTAL_PROOF)
                or (proof_id, dataset, period, scope, row["attempt_id"], APPROVAL) != (
                entry.get("proof_id"), entry.get("dataset"), entry.get("period"), entry.get("scope"),
                entry.get("attempt"), row["approval"])):
            _failure("query_retry_receipt_mismatch")
        retries.append(row["attempt_id"])
    return tuple(retries)


def ledger_query(ledger, spec, period, selection, page, attempt, proof_id=None):
    from .contracts import TaskIdentity

    row = ledger.db.execute(
        "SELECT a.*,i.identity_key,i.identity_json FROM attempts a JOIN attempt_identities i ON i.attempt_id=a.id "
        "WHERE a.id=? AND a.id NOT IN (SELECT attempt_id FROM released_attempts)", (attempt,)
    ).fetchone()
    scope = proof_scope(proof_id, selection) if proof_id is not None else scope_key(selection)
    if (row is None or (row["kind"], row["dataset"], row["period"], row["scope"], row["http_status"]) !=
            ("collect", spec.id, period, collection_page_scope(scope, page), 200)
            or row["outcome"] not in ("success", "empty") or row["finished_at"] is None):
        _failure("query_attempt_not_verified")
    raw = json.loads(row["identity_json"])
    identity = TaskIdentity(**{key: value for key, value in raw.items() if key != "version"})
    dimensions = dict(identity.dimensions)
    size = dimensions.pop("_page_size", None)
    if proof_id is not None:
        if dimensions.pop("_jilin_filter_proof", None) != proof_id:
            _failure("query_attempt_identity_mismatch")
        retries = proof_retry_attempts(ledger, spec.id, period, row["scope"], proof_id)
        if (dimensions.pop("_jilin_filter_retry_after", None) != (retries[-1] if retries else None)
                or retries and attempt <= retries[-1]):
            _failure("query_retry_receipt_mismatch")
    kind = spec.period["kind"]
    period_field = "anchor" if kind == "snapshot" else "label"
    if (identity.key != row["identity_key"] or row["identity_json"] != canonical(identity.document()).decode()
            or identity.province != "jilin" or identity.dataset != spec.id or identity.page != page
            or identity.operation != "query" or identity.period != {"kind": kind, period_field: period}
            or dimensions != selection or type(size) is not int or size < 1):
        _failure("query_attempt_identity_mismatch")
    wire = ledger.db.execute(
        "SELECT * FROM production_requests WHERE attempt_id=? AND charged=1 AND path=?",
        (attempt, spec.request["path"]),
    ).fetchall()
    if (len(wire) != 1 or (wire[0]["outcome"], wire[0]["http_status"], wire[0]["method"], wire[0]["reason"]) !=
            ("finished", 200, spec.request.get("method", "POST"), None) or wire[0]["ended_at"] is None
            or not row["started_at"] <= wire[0]["started_at"] <= wire[0]["ended_at"] <= row["finished_at"]):
        _failure("query_wire_not_verified")
    return size


def proof_scope(proof_id, selection):
    if not isinstance(proof_id, str) or not SHA256.fullmatch(proof_id):
        _failure("invalid_proof_identity")
    return "jlproof_" + _digest([proof_id, selection])[:32]


def inventory_attempt(ledger, spec, period, proof_id, attempt):
    from .contracts import TaskIdentity

    scope = proof_scope(proof_id, {}) + ".inventory"
    row = ledger.db.execute(
        "SELECT a.*,i.identity_key,i.identity_json FROM attempts a JOIN attempt_identities i ON i.attempt_id=a.id "
        "WHERE a.id=? AND a.id NOT IN (SELECT attempt_id FROM released_attempts)", (attempt,)
    ).fetchone()
    if (row is None or (row["kind"], row["dataset"], row["period"], row["scope"], row["outcome"], row["reason"]) !=
            ("collect", spec.id, period, scope, "not_sent", "jilin_filter_inventory_finished")
            or row["finished_at"] is None or ledger.db.execute(
                "SELECT 1 FROM production_requests WHERE attempt_id=? AND "
                "(outcome NOT IN ('not_sent','finished') OR (charged=1 AND path=?))",
                (attempt, spec.request["path"]),
            ).fetchone()):
        _failure("inventory_attempt_unverified")
    identity = json.loads(row["identity_json"])
    expected = TaskIdentity("jilin", identity["account_alias"], spec.id, {"kind": spec.period["kind"], "label": period},
                            {"_page_size": spec.request["pagination"]["page_size"], "_jilin_filter_inventory": proof_id}, 1)
    if row["identity_key"] != expected.key or row["identity_json"] != canonical(expected.document()).decode():
        _failure("inventory_attempt_identity_mismatch")


def check_inventory_refresh(spec, period, previous, updated):
    for capture in (previous, updated):
        if (capture.get("dataset") != spec.id or capture.get("menu_path") != spec.source.get("menu_path")
                or capture.get("period") != period or capture.get("complete") is not True
                or capture.get("control_count") != 1 or len(capture["opened"]) != 1):
            _failure("inventory_context_mismatch")
    fields = ("position", "kind", "label", "pagination", "disabled", "multiple", "placeholder")
    for old_field, new_field in zip(previous["controls"], updated["controls"], strict=True):
        if any(old_field[field] != new_field[field] for field in fields):
            _failure("inventory_control_changed")
    old_options = previous["opened"][0]
    new_options = updated["opened"][0]
    if old_options["position"] != new_options["position"] or any(
            (old_option["label"], old_option["disabled"]) != (new_option["label"], new_option["disabled"])
            for old_option, new_option in zip(old_options["options"], new_options["options"], strict=True)):
        _failure("inventory_options_changed")
    if tree_from_survey(updated) is None:
        _failure("inventory_options_missing")


def _replay_query(spec, evidence_dir, period, scope, references, *, selection=None, proof_id=None, ledger=None,
                  response_refs=None):
    if not isinstance(references, list) or not references:
        _failure("pages_incomplete")
    contract = {**spec.source["decoder_contract"], "expected_period": period}
    contract.pop("source_sha256", None)
    pages = []
    total = size = None
    attempts = set()
    for number, ref in enumerate(references, 1):
        if (not isinstance(ref, dict) or ref.get("dataset") != spec.id or ref.get("period") != period
                or ref.get("scope") != scope or ref.get("page") != number or ref.get("http_status") != 200
                or type(ref.get("attempt")) is not int or ref["attempt"] < 1 or ref["attempt"] in attempts):
            _failure("query_original_context_mismatch")
        attempts.add(ref["attempt"])
        wire_size = size
        if ledger is not None:
            wire_size = ledger_query(ledger, spec, period, selection, number, ref["attempt"], proof_id)
            if (size is not None and wire_size != size
                    or response_refs.get(ref["attempt"]) != ref["sha256"]):
                _failure("query_original_attempt_mismatch")
        original = _artifact(evidence_dir, ref["sha256"])
        parsed = decode(original, {**contract, "request_page": number, "request_page_size": wire_size})
        page = parsed.pagination
        if page.get("page") != number:
            _failure("page_incomplete")
        if total is None:
            total, size = page["reported_total"], page["page_size"]
        pages.append({"number": number, "reported_total": page["reported_total"], "rows": parsed.rows})
    return {"period": period, "scope": scope, "total": total, "page_size": size, "pages": pages}


def empty_view_context(spec, reference, selection, survey):
    request = paging.apply(spec.build(reference["period"], {}), spec.request["pagination"], reference["page"])
    bound = bind_native_option(spec, selection, request, survey)
    return {**{key: reference[key] for key in ("dataset", "period", "scope", "attempt", "sha256")},
            "binding_sha256": _digest(bound["match_request_body"])}


def replay_witness(spec, evidence_dir, witness, *, ledger=None, response_refs=None, schema=RECEIPT_SCHEMA,
                   verify_empty_round=False):
    """Recompute the signed conclusion from the retained native capture and the exact response bytes."""
    native, period, page_refs = witness["native"], witness["period"], witness["queries"]
    native_raw = _artifact(evidence_dir, native)
    survey = json.loads(native_raw)
    if (survey.get("dataset") != spec.id or survey.get("menu_path") != spec.source.get("menu_path")
            or survey.get("period") != period or survey.get("complete") is not True
            or ("fixed_member_type" in survey and witness.get("inventory_only") is not True)):
        _failure("native_evidence_context_mismatch")
    tree = tree_from_survey(survey)
    if witness.get("inventory_only") is True:
        if verify_empty_round or tree is not None or page_refs != {} or "previous_native" in witness:
            _failure("unexpected_scope_queries")
        if ledger is not None:
            inventory_attempt(ledger, spec, period, witness.get("proof_id"), survey.get("attempt"))
        return coverage_receipt(spec, None, native, period, None, {}, schema=schema)
    default_survey = survey
    branch_inventory = survey.get("branches") is not None
    if witness.get("previous_native") is not None:
        if branch_inventory:
            _failure("native_survey_attempt_mismatch")
        default_survey = json.loads(_artifact(evidence_dir, witness["previous_native"]))
        check_inventory_refresh(spec, period, default_survey, survey)
        if ledger is not None:
            inventory_attempt(ledger, spec, period, witness.get("proof_id"), survey.get("attempt"))
    if tree is None:
        if verify_empty_round or page_refs != {} or survey.get("control_count") != 0:
            _failure("unexpected_scope_queries")
        if ledger is not None:
            ledger_query(ledger, spec, period, {}, 1, survey.get("attempt"), witness.get("proof_id"))
        return coverage_receipt(spec, None, native, period, None, {}, schema=schema)
    if type(survey.get("control_count")) is not int or survey["control_count"] < 1:
        _failure("native_evidence_context_mismatch")
    if not isinstance(page_refs, dict) or "" not in page_refs:
        _failure("query_missing")
    expected = {scope_key(view): view for view in _scope_paths(tree)} | {"": {}}
    if set(page_refs) != set(expected):
        _failure("scope_queries_incomplete")
    attempts = [ref["attempt"] for refs in page_refs.values() for ref in refs]
    if len(attempts) != len(set(attempts)):
        _failure("query_attempt_reused_across_scopes")
    if branch_inventory:
        attempt = survey.get("attempt")
        if type(attempt) is not int or attempt < 1 or not attempts or any(attempt >= query for query in attempts):
            _failure("native_survey_attempt_mismatch")
        if ledger is not None:
            inventory_attempt(ledger, spec, period, witness.get("proof_id"), attempt)
    elif ledger is not None and (not page_refs[""] or default_survey.get("attempt") != page_refs[""][0]["attempt"]):
        _failure("native_survey_attempt_mismatch")
    queries = {scope: _replay_query(spec, evidence_dir, period, scope, refs, selection=expected[scope],
                                   proof_id=witness.get("proof_id"), ledger=ledger, response_refs=response_refs)
               for scope, refs in page_refs.items()}
    default = queries.pop("")
    empty_views = {}
    if schema != LEGACY_RECEIPT_SCHEMA and default["total"] > 0 and all(query["total"] == 0 for query in queries.values()):
        for scope in queries:
            reference, = page_refs[scope]
            digest = reference.get("empty_view")
            if digest is None:
                _failure("empty_option_views_required")
            view = json.loads(_artifact(evidence_dir, digest))
            context = empty_view_context(spec, reference, expected[scope], native_raw)
            if (not isinstance(view, dict) or set(view) != {*context, "table"}
                    or any(view[key] != value for key, value in context.items())
                    or view["table"] not in ("empty_placeholder", "empty_description")):
                _failure("empty_option_view_mismatch")
            empty_views[scope] = digest
    point_values = {}
    if schema == PAGED_OPTION_SCHEMA and spec.source.get("native_filter_request_binding") == {"filter_1": "point"}:
        for scope in queries:
            option = resolve_option(spec.id, expected[scope], native_raw)["option"]
            if type(option["value"]) in (str, int):
                point_values[scope] = str(option["value"])
    return coverage_receipt(spec, tree, native, period, default, queries, schema=schema, empty_views=empty_views,
                            verify_empty_round=verify_empty_round, point_values=point_values)


def replay_empty_witnesses(spec, evidence_dir, rounds, *, ledger=None, response_refs=None):
    rule = empty_witness_rule(spec)
    if rule is None or not isinstance(rounds, dict) or set(rounds) != rule[0]:
        _failure("empty_witness_periods_incomplete")
    verified = {}
    attempts = set()
    for period, witness in sorted(rounds.items()):
        if (not isinstance(witness, dict) or witness.get("period") != period or witness.get("inventory_only")
                or not witness.get("native") or not isinstance(witness.get("queries"), dict)
                or len(witness.get("queries", {})) != rule[1] + 1):
            _failure("empty_witness_scope_mismatch")
        verified[period] = replay_witness(spec, evidence_dir, witness, ledger=ledger, response_refs=response_refs,
                                          verify_empty_round=True)
        round_attempts = {ref["attempt"] for pages in witness["queries"].values() for ref in pages}
        if attempts & round_attempts:
            _failure("empty_witness_attempt_reused")
        attempts.update(round_attempts)
    receipts = tuple(verified.values())
    first = receipts[0]
    if any(receipt["scopes"] != first["scopes"] or receipt["native_tree_sha256"] != first["native_tree_sha256"]
           for receipt in receipts[1:]):
        _failure("empty_witness_options_changed")
    return {"schema": RECEIPT_SCHEMA, "dataset": spec.id, "binding": _binding(spec), "mode": EMPTY_WITNESS_MODE,
            "native_snapshot_sha256": first["native_snapshot_sha256"], "native_tree_sha256": first["native_tree_sha256"],
            "scopes": first["scopes"], "periods": sorted(verified), "rounds_sha256": _digest(verified)}


def check_coverage(spec, evidence_dir, *, ledger=None, response_refs=None, candidate=False):
    proof = spec.source.get("filter_coverage_sha256")
    if not isinstance(proof, str) or not SHA256.fullmatch(proof):
        return "pending"
    file = evidence_dir / (spec.id + (".candidate.json" if candidate else ".json"))
    try:
        if file.resolve() != file or not file.is_file():
            return "pending"
        raw = file.read_bytes()
        receipt = json.loads(raw)
    except (OSError, ValueError):
        return "invalid"
    if (hashlib.sha256(raw).hexdigest() != proof or not isinstance(receipt, dict)
            or receipt.get("schema") not in (LEGACY_RECEIPT_SCHEMA, RECEIPT_SCHEMA, PAGED_OPTION_SCHEMA)
            or receipt.get("dataset") != spec.id
            or receipt.get("binding") != _binding(spec)
            or any(not isinstance(receipt.get(key), str) or not SHA256.fullmatch(receipt[key])
                   for key in ("native_snapshot_sha256", "native_tree_sha256"))):
        return "invalid"
    try:
        witness = receipt["witness"]
        if receipt.get("mode") == EMPTY_WITNESS_MODE and receipt["schema"] == RECEIPT_SCHEMA:
            verified = replay_empty_witnesses(spec, evidence_dir, witness, ledger=ledger, response_refs=response_refs)
        else:
            verified = replay_witness(spec, evidence_dir, witness, ledger=ledger, response_refs=response_refs,
                                      schema=receipt["schema"])
        if canonical(verified) != canonical({key: value for key, value in receipt.items() if key != "witness"}):
            return "invalid"
    except (OSError, ValueError, TypeError, KeyError, AttributeError, sqlite3.Error, Fault):
        return "invalid"
    mode = verified["mode"]
    keep_default = spec.source.get("native_filter_keep_default") is True
    if (mode in ("no_filters", "default_union", "default_covers_options", EMPTY_WITNESS_MODE)
            and not spec.scopes and not keep_default
            or mode == "option_scopes" and _scopes_bind(spec, verified["scopes"])
            and keep_default == bool(verified["only_in_default"])
            and (not keep_default or default_filter_wire_mode(spec) is not None)):
        return mode
    return "invalid"


def evidence_directory(instance):
    return instance.resolve() / "state" / "jilin_filter_coverage"


def archived_responses(instance):
    manifest = instance / "responses" / "manifest.jsonl"
    if not manifest.is_file():
        return {}
    references = {}
    with manifest.open("rb") as stream:
        for raw in stream:
            if not raw.endswith(b"\n"):
                break
            row = json.loads(raw)
            scope = row.get("scope", "")
            if not re.fullmatch(r"attempt_[1-9][0-9]*", scope):
                continue
            attempt = int(scope.removeprefix("attempt_"))
            references[attempt] = row["sha256"] if attempt not in references else None
    return references


def schedule_survey(province, dataset, period, approval, *, record, replace_period=None):
    from .browser.jilin_navigation import navigation_plan
    from .ledger import Ledger
    from .production import _has_snapshot_leaf, annual_periods
    from .production_handoff import ensure_receipt, validate_scope
    from .state import StateStore

    if province.id != "jilin" or approval != APPROVAL:
        _failure("survey_approval_required")
    spec = validate_scope(province, [dataset])[dataset]
    if (spec.scopes or not spec.request.get("pagination") or navigation_plan(spec) is None
            or _has_snapshot_leaf(spec) or period not in annual_periods(spec)):
        _failure("survey_task_unsupported")
    prefer_published = dataset in PUBLISHED_DAY_COHORT and (period, replace_period) == (PUBLISHED_DAY, "2026-11-25")
    if replace_period is not None and (spec.period["kind"] != "day" or period == replace_period
                                       or (period >= periods.today().isoformat() and not prefer_published)):
        _failure("survey_replacement_requires_closed_day")
    instance = province.instance().resolve()
    ledger_path = instance / "ledger.sqlite3"
    if not ledger_path.is_file() or ledger_path.resolve() != ledger_path:
        _failure("survey_ledger_missing")
    with closing(Ledger(ledger_path, read_only=True)) as ledger:
        if dataset not in ensure_receipt(ledger, province)["scope"]:
            _failure("survey_dataset_outside_handoff")
        task = ledger.task(dataset, period, "")
        existing = prefer_published and dataset == "JL291" and task and (
            task["status"], task["reason"]) == ("saved", "pages=282,records=56256")
        if prefer_published:
            previous = ledger.task(dataset, replace_period, "")
            if (not previous or (previous["status"], previous["reason"]) != ("pending", None)
                    or ledger.db.execute("SELECT 1 FROM attempts WHERE dataset=? AND period=? LIMIT 1",
                                         (dataset, replace_period)).fetchone()):
                _failure("survey_replacement_already_started")
        if not existing and (not task or task["status"] != "pending" or task["reason"] is not None or ledger.db.execute(
                "SELECT 1 FROM attempts WHERE dataset=? AND period=? LIMIT 1", (dataset, period)).fetchone()):
            _failure("survey_fresh_pending_task_required")
    state = StateStore(instance / "state")
    with state._edit_state_map("jilin_filter_survey_plan") as plan:
        tracked = plan.get("periods", {})
        if replace_period is not None and (tracked.get(dataset) != replace_period or plan.get("approval") != approval):
            _failure("survey_replacement_period_mismatch")
        if replace_period is None and dataset in tracked:
            _failure("survey_task_already_scheduled")
        record()
        plan["periods"] = {**tracked, dataset: period}
        plan["approval"] = approval
    result = {"dataset": dataset, "period": period,
              "status": "retained_published_default" if existing else "scheduled_with_default_query"}
    if replace_period is not None:
        result["replaced_period"] = replace_period
    return result


def pending_survey_task(engine, enabled):
    plan = engine.state.read("jilin_filter_survey_plan", {})
    if not isinstance(plan, dict) or plan.get("approval") != APPROVAL:
        return None
    scheduled = plan.get("periods")
    if not isinstance(scheduled, dict):
        return None
    for spec in enabled:
        period = scheduled.get(spec.id)
        if not isinstance(period, str) or spec.scopes or spec.request.get("transport") != "component":
            continue
        newest = spec.newest_due()
        if newest and period > newest:
            continue
        task = engine.ledger.task(spec.id, period, "")
        if task is None or task["status"] != "pending" or task["reason"] is not None:
            continue
        if engine.ledger.db.execute("SELECT 1 FROM attempts WHERE dataset=? AND period=? LIMIT 1",
                                    (spec.id, period)).fetchone() is None:
            return task
    return None


def admit_filter_proofs(province, names, approval, *, record):
    from .browser.observation import save_bytes
    from .ledger import Ledger
    from .production_handoff import ensure_receipt, validate_scope
    from .state import StateStore

    if province.id != "jilin" or approval != APPROVAL:
        _failure("admission_approval_required")
    if not names or len(set(names)) != len(names):
        _failure("admission_datasets_invalid")
    specs = validate_scope(province, names)
    instance = province.instance().resolve()
    directory = evidence_directory(instance)
    ledger_path = instance / "ledger.sqlite3"
    if not ledger_path.is_file() or ledger_path.resolve() != ledger_path or directory.resolve() != directory:
        _failure("admission_evidence_missing")
    state = StateStore(instance / "state")
    results = {}
    staged = {}
    with state._edit_state_map("jilin_filter_admissions") as admissions:
        trials = state.read("jilin_filter_trials", {})
        with closing(Ledger(ledger_path, read_only=True)) as ledger:
            if not set(names) <= set(ensure_receipt(ledger, province)["scope"]):
                _failure("admission_dataset_outside_handoff")
            response_refs = archived_responses(instance)
            for name in names:
                spec = specs[name]
                trial = trials.get(name, {})
                digest = spec.source.get("filter_coverage_sha256")
                if trial.get("status") != "completed" or trial.get("receipt_sha256") != digest:
                    _failure("admission_trial_unverified")
                result = check_coverage(spec, directory, ledger=ledger, response_refs=response_refs, candidate=True)
                if result not in VERIFIED_MODES or result != trial.get("result"):
                    _failure("admission_receipt_unverified")
                candidate = directory / (name + ".candidate.json")
                payload = candidate.read_bytes()
                if candidate.resolve() != candidate or hashlib.sha256(payload).hexdigest() != digest:
                    _failure("admission_receipt_changed")
                official = directory / (name + ".json")
                if official.resolve() != official:
                    _failure("admission_existing_receipt_conflict")
                superseded = None
                if official.exists() and (prior := official.read_bytes()) != payload:
                    previous = hashlib.sha256(prior).hexdigest()
                    if (trial.get("empty_recheck", {}).get("sha256") != previous
                            or admissions.get(name) != {"mode": EMPTY_WITNESS_MODE, "sha256": previous}
                            or json.loads(prior).get("mode") != EMPTY_WITNESS_MODE or result == EMPTY_WITNESS_MODE):
                        _failure("admission_existing_receipt_conflict")
                    superseded = directory / "superseded" / previous
                    if superseded.resolve() != superseded or superseded.exists() and superseded.read_bytes() != prior:
                        _failure("admission_existing_receipt_conflict")
                    superseded = (superseded, prior)
                staged[name] = (official, payload, superseded)
                results[name] = {"mode": result, "sha256": digest}
        record()
        for name, (official, payload, superseded) in staged.items():
            if superseded is not None:
                save_bytes(*superseded)
            if superseded is not None or not official.exists():
                save_bytes(official, payload)
            admissions[name] = results[name]
    return {"datasets": results}


def queue_scope_backfill(province, names, approval, *, record):
    from .ledger import Ledger
    from .production import annual_periods
    from .production_handoff import ensure_receipt
    from .state import StateStore

    if province.id != "jilin" or approval != APPROVAL:
        _failure("scope_backfill_approval_required")
    instance = province.instance().resolve()
    specs = province.datasets()
    if not names or len(set(names)) != len(names) or any(name not in specs for name in names):
        _failure("scope_backfill_requires_verified_options")
    if any(status != "option_scopes" for status in coverage_status(province, {name: specs[name] for name in names},
                                                                    instance=instance).values()):
        _failure("scope_backfill_requires_verified_options")
    queued = {}
    ledger_path = instance / "ledger.sqlite3"
    if not ledger_path.is_file() or ledger_path.resolve() != ledger_path:
        _failure("scope_backfill_ledger_missing")
    with closing(Ledger(ledger_path)) as ledger:
        handoff = ensure_receipt(ledger, province)
        if any(name not in handoff["scope"] for name in names):
            _failure("scope_backfill_outside_handoff")
        if ledger.request_budget() is not None:
            _failure("scope_backfill_requires_annual_phase")
        if (StateStore(instance / "state").read("page_cursor") or ledger.unsettled()
                or ledger.db.execute("SELECT 1 FROM production_requests WHERE outcome='pending'").fetchone()):
            _failure("scope_backfill_requires_drained_worker")
        record()
        for name in names:
            spec = specs[name]
            if spec.period["kind"] == "snapshot" and not spec.period.get("daily"):
                due = [row[0] for row in ledger.db.execute(
                    "SELECT period FROM tasks WHERE dataset=? AND scope='' AND status IN ('saved','empty') ORDER BY period DESC LIMIT 1",
                    (name,),
                )]
                if not due:
                    due = annual_periods(spec)
            else:
                due = annual_periods(spec)
            added = sum(ledger.seed(name, due, key) for key, _ in spec.scope_items())
            queued[name] = {"scopes": len(spec.scopes), "periods": len(due), "tasks": added}
    return queued


def stage_coverage(source, target, names):
    from .browser.observation import save_bytes

    for name in names:
        file = name + ".json"
        payload = (source / file).read_bytes()
        receipt = json.loads(payload)
        witness = receipt["witness"]
        rounds = witness.values() if receipt.get("mode") == EMPTY_WITNESS_MODE else [witness]
        references = set()
        for entry in rounds:
            references.add(entry["native"])
            for pages in entry["queries"].values():
                for ref in pages:
                    references.add(ref["sha256"])
                    if "empty_view" in ref:
                        references.add(ref["empty_view"])
            if entry.get("previous_native") is not None:
                references.add(entry["previous_native"])
        for digest in references:
            save_bytes(target / "originals" / digest, _artifact(source, digest))
        save_bytes(target / file, payload)


def coverage_status(province, specs, *, instance=None):
    from .ledger import Ledger

    instance = (province.instance() if instance is None else instance).resolve()
    directory = evidence_directory(instance)
    if not any(spec.source.get("filter_coverage_sha256") for spec in specs.values()):
        return dict.fromkeys(specs, "pending")
    ledger_path = instance / "ledger.sqlite3"
    if ledger_path.resolve() != ledger_path or not ledger_path.is_file():
        return {name: "invalid" if spec.source.get("filter_coverage_sha256") else "pending" for name, spec in specs.items()}
    try:
        with closing(Ledger(ledger_path, read_only=True)) as ledger:
            references = archived_responses(instance)
            return {name: check_coverage(spec, directory, ledger=ledger, response_refs=references)
                    for name, spec in specs.items()}
    except (OSError, ValueError, sqlite3.Error):
        return {name: "invalid" if spec.source.get("filter_coverage_sha256") else "pending" for name, spec in specs.items()}


def require_coverage(province, specs, *, instance=None, transferred=False):
    if province.id == "jilin":
        if transferred:
            directory = evidence_directory(instance)
            statuses = {name: check_coverage(spec, directory) for name, spec in specs.items()}
        else:
            statuses = coverage_status(province, specs, instance=instance)
        unverified = [name for name, status in statuses.items() if status in ("pending", "invalid")]
        if unverified:
            raise ValueError("jilin_filter_coverage_required:" + ",".join(unverified))
