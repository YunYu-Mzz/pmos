"""Bind a single Jilin attachment pilot to a settled listing and its live controls."""

import hashlib
import json
from contextlib import closing

from . import paging, periods
from .adapters.jilin import publication_items
from .browser.jilin_navigation import navigation_plan
from .contracts import TaskIdentity, canonical
from .faults import Fault
from .ledger import Ledger
from .production_handoff import ensure_receipt, validate_scope
from .production_jilin_filter_coverage import APPROVAL, SHA256, archived_responses
from .state import StateStore


DATASET = "JL449"
SOURCE_PERIOD = "2026-11-23"
STATE = "jilin_attachment_preflights"
SCOPE = "jlattachment_preflight"
BINDING_SCOPE = SCOPE + ".binding"
DETAIL_SCOPE = SCOPE + ".detail"
CONTROL_SCOPE = SCOPE + ".control"
HOME_SCOPE = SCOPE + ".home"
HOME_READY_SCOPE = SCOPE + ".home_ready"
HOME_RETRY_SCOPE = SCOPE + ".home_retry"
HOME_CLICK_SCOPE = SCOPE + ".home_click"
HOME_PANEL_SCOPE = SCOPE + ".home_panel"
HOME_BIND_SCOPE = SCOPE + ".home_bind"
HOME_SEARCH_SCOPE = SCOPE + ".home_search"
HOME_SEARCH_VERIFY_SCOPE = SCOPE + ".home_search_verify"
HOME_PREPARE_SCOPES = frozenset({HOME_READY_SCOPE, HOME_RETRY_SCOPE, HOME_CLICK_SCOPE, HOME_PANEL_SCOPE,
                                 HOME_BIND_SCOPE, HOME_SEARCH_SCOPE, HOME_SEARCH_VERIFY_SCOPE})
PREFLIGHT_SCOPES = frozenset({SCOPE, BINDING_SCOPE, DETAIL_SCOPE, CONTROL_SCOPE, HOME_SCOPE, *HOME_PREPARE_SCOPES})
PAGE_SIZE = 20
MARKER = "_jilin_attachment_preflight"
HOME_PREPARE = "_jilin_attachment_home_prepare"
HOME_SEARCH = "_jilin_attachment_home_search"
HOME_INITIALIZE_PATH = "/px-settlement-infpubquery/ipHomeMenu/changeInformationTypeIdNew"
HOME_CLICK_PREDECESSOR = 46603
HOME_PANEL_PREDECESSOR = 47179
HOME_BIND_PREDECESSOR = 48103
HOME_SEARCH_PREDECESSOR = 49063
HOME_SEARCH_VERIFY_PREDECESSOR = 51963
HOME_LATEST_PATH = "/px-settlement-infpubquery/ipDisclosureApply/getLatest"
HOME_ENTRY_PATHS = frozenset("/px-settlement-infpubquery/" + path for path in (
    "ipProvinceUrl/queryProvinceUrlList", "pSysparamConfig/getFootContact", "pSysparamConfig/getFootProg",
    "ipHomeMenu/queryParent", "ipHomeMenu/changeInformationTypeIdNew", "ipNoticeApply/getRollNoticeApplyData",
))


def _digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def _source_rows(ledger, spec, digest):
    task = ledger.task(DATASET, SOURCE_PERIOD, "")
    if not task or (task["status"], task["reason"]) != ("saved", "pages=2,records=34"):
        raise ValueError("jilin_attachment_source_task_changed")
    root = (ledger.path.parent / "original").resolve(strict=True)
    matches = []
    with (root / "manifest.jsonl").open("rb") as manifest:
        for line in manifest:
            if not line.endswith(b"\n"):
                break
            entry = json.loads(line)
            if (entry.get("dataset"), entry.get("period"), entry.get("scope"), entry.get("sha256")) == (
                    DATASET, SOURCE_PERIOD, "p0001", digest):
                matches.append(entry)
    if len(matches) != 1:
        raise ValueError("jilin_attachment_source_page_unverified")
    entry = matches[0]
    path = root / entry["path"]
    if path.resolve(strict=True) != path or not path.is_relative_to(root) or not path.is_file():
        raise ValueError("jilin_attachment_source_path_invalid")
    body = path.read_bytes()
    if hashlib.sha256(body).hexdigest() != digest or len(body) != entry["size"] or entry["page"] != 1:
        raise ValueError("jilin_attachment_source_page_changed")
    payload = json.loads(body)
    pagination = spec.request["pagination"]
    rows = paging.get_path(payload, pagination["records"])
    if (not isinstance(rows, list) or len(rows) != entry["records"] or len(rows) != PAGE_SIZE
            or paging.get_path(payload, pagination["total"]) != 34):
        raise ValueError("jilin_attachment_source_rows_changed")
    return rows


def _reference(archived, current):
    for index, row in enumerate(archived):
        guid = row.get("guid")
        if type(guid) not in (str, int) or not str(guid):
            raise ValueError("jilin_attachment_source_row_invalid")
        if sum(other.get("guid") == guid for other in archived) != 1:
            raise ValueError("jilin_attachment_source_row_ambiguous")
        live = [other for other in current if other.get("guid") == guid]
        if len(live) != 1 or live[0].get("title") != row.get("title"):
            continue
        live_files = [item["attachment"] for item in publication_items(live)]
        source_files = [item["attachment"] for item in publication_items([row])]
        for attachment_index, attachment in enumerate(source_files):
            file_id, name = attachment["id"], attachment["name"]
            if type(file_id) not in (str, int) or not str(file_id) or not name.strip():
                raise ValueError("jilin_attachment_source_file_invalid")
            if sum(item["id"] == file_id for item in source_files) != 1:
                continue
            same_id = [item for item in live_files if item["id"] == file_id]
            if len(same_id) == 1 and same_id[0]["name"] == name:
                return {"row_index": index, "row_sha256": _digest(row), "attachment_index": attachment_index,
                        "record_sha256": _digest(str(guid)), "file_sha256": _digest(str(file_id))}, {
                            "guid": guid, "fileId": file_id, "fileName": name, "title": row["title"]}
    raise ValueError("jilin_attachment_source_row_not_in_live_page")


def _home_retry_followup(ledger, prior, source_sha256, after_attempt):
    controls = prior.get("controls", {})
    prior_scope = scope_for(prior)
    click_retry = prior_scope == HOME_RETRY_SCOPE and after_attempt == HOME_CLICK_PREDECESSOR
    panel_retry = prior_scope == HOME_CLICK_SCOPE and after_attempt == HOME_PANEL_PREDECESSOR
    bind_retry = prior_scope == HOME_PANEL_SCOPE and after_attempt == HOME_BIND_PREDECESSOR
    search_retry = prior_scope == HOME_BIND_SCOPE and after_attempt == HOME_SEARCH_PREDECESSOR
    rendered_retry = panel_retry or bind_retry or search_retry
    reference = prior.get("prior_reference")
    source_attempt = prior.get("source_home_attempt" if click_retry or rendered_retry else "after_attempt")
    listing_sha256 = prior.get("prior_listing_sha256", "")
    expected_controls = {"panel": None, "ready": False, "reason": "attachment_home_controls_unverified"}
    if rendered_retry:
        expected_controls.update(header_count=1, catalogue_home_count=1, home_control_count=1, home_control_ready=True,
                                 home_clicked=True, popup_requested=False, panel={"view_count": 0})
        if bind_retry:
            frame = {"view_count": 0, "latest_label_count": 1, "panel_bound": False, "title_inputs": 0,
                     "search_controls": 1, "visible_rows": 10, "links": {"same_origin": 0, "other_origin": 0, "invalid": 0}}
            expected_controls["panel"] = {**frame, "frame_count": 1, "frames": [frame]}
        if search_retry:
            frame = {"view_count": 0, "latest_label_count": 1, "panel_bound": True, "title_inputs": 1,
                     "search_controls": 1, "visible_rows": 10, "links": {"same_origin": 0, "other_origin": 0, "invalid": 0},
                     "download_controls": 0}
            expected_controls.update(panel={**frame, "frame_count": 1, "frames": [frame]}, ready=True, reason=None)
    elif not click_retry:
        expected_controls["header_count"] = 0
    if (type(after_attempt) is not int or type(source_attempt) is not int or source_attempt >= after_attempt
            or (prior.get("status"), prior.get("attempt"), prior.get("source_sha256"), prior.get("approval")) !=
            ("completed" if search_retry else "review", after_attempt, source_sha256, APPROVAL)
            or (prior.get("max_listing_queries"), prior.get("max_downloads")) != (0, 0)
            or controls != expected_controls
            or not isinstance(reference, dict) or prior.get("reference") != reference
            or not SHA256.fullmatch(listing_sha256)):
        raise ValueError("jilin_attachment_binding_followup_unverified")
    attempts = ledger.db.execute(
        "SELECT id,scope,outcome,reason,http_status FROM attempts WHERE id IN (?,?) AND dataset=? AND period=? "
        "AND kind='collect' AND finished_at IS NOT NULL AND NOT EXISTS "
        "(SELECT 1 FROM released_attempts WHERE attempt_id=attempts.id) ORDER BY id",
        (source_attempt, after_attempt, DATASET, prior["period"]),
    ).fetchall()
    if [tuple(attempt) for attempt in attempts] != [(source_attempt, HOME_SCOPE, "success", None, 200),
           (after_attempt, prior_scope, "not_sent", "jilin_attachment_home_inspected", None)]:
        raise ValueError("jilin_attachment_binding_followup_unverified")
    if click_retry or rendered_retry:
        requests = ledger.db.execute("SELECT method,path,charged,outcome,http_status FROM production_requests "
                                     "WHERE attempt_id=?", (after_attempt,)).fetchall()
        allowed = HOME_ENTRY_PATHS | {HOME_LATEST_PATH} if rendered_retry else HOME_ENTRY_PATHS
        if not requests or any(not (method == "POST" and (
                (charged, outcome, status) == (0, "not_sent", None) or
                ((charged, outcome, status) == (1, "finished", 200) and path in allowed)))
                for method, path, charged, outcome, status in requests):
            raise ValueError("jilin_attachment_binding_followup_unverified")
        if rendered_retry and sum(tuple(row) == ("POST", HOME_LATEST_PATH, 1, "finished", 200) for row in requests) != 1:
            raise ValueError("jilin_attachment_binding_followup_unverified")
    elif ledger.db.execute("SELECT 1 FROM production_requests WHERE attempt_id=? LIMIT 1", (after_attempt,)).fetchone():
        raise ValueError("jilin_attachment_binding_followup_unverified")
    refs = archived_responses(ledger.path.parent)
    if refs.get(source_attempt) != listing_sha256 or after_attempt in refs:
        raise ValueError("jilin_attachment_binding_followup_unverified")
    retry = {HOME_CLICK_SCOPE: "home_panel_retry", HOME_PANEL_SCOPE: "home_bind_retry",
             HOME_BIND_SCOPE: "home_search_retry",
             HOME_RETRY_SCOPE: "home_click_retry"}.get(prior_scope, "home_ready_retry")
    return {"probe_home": True, "home_prepare": True, retry: True, "after_attempt": after_attempt,
            "source_home_attempt": source_attempt, "prior_listing_sha256": listing_sha256,
            "prior_reference": reference}


def _binding_followup(ledger, prior, source_sha256, after_attempt, *, probe_detail=False, probe_home=False):
    controls = (prior or {}).get("controls", {})
    use_control = (probe_detail and prior and scope_for(prior) == DETAIL_SCOPE
                   and controls.get("reason") == "attachment_detail_native_action_unobserved"
                   and controls.get("row_clicked") is True and controls.get("requests_not_sent") == [])
    expected_scope = BINDING_SCOPE if probe_detail else SCOPE
    home_prepare = False
    if probe_home:
        expected_scope = scope_for(prior or {})
        if (expected_scope, after_attempt) == (HOME_SEARCH_SCOPE, HOME_SEARCH_VERIFY_PREDECESSOR):
            return _verify_unissued_home_search(ledger, prior, source_sha256, after_attempt)
        if (expected_scope == HOME_READY_SCOPE or (expected_scope, after_attempt) in {
            (HOME_RETRY_SCOPE, HOME_CLICK_PREDECESSOR), (HOME_CLICK_SCOPE, HOME_PANEL_PREDECESSOR),
            (HOME_PANEL_SCOPE, HOME_BIND_PREDECESSOR), (HOME_BIND_SCOPE, HOME_SEARCH_PREDECESSOR),
        }):
            return _home_retry_followup(ledger, prior, source_sha256, after_attempt)
        if expected_scope == HOME_SCOPE:
            home_prepare = (controls.get("reason") == "attachment_home_controls_unverified"
                            and controls.get("home_clicked") is True and controls.get("popup_requested") is False
                            and controls.get("panel") == {"view_count": 0}
                            and any(request.get("path") == HOME_INITIALIZE_PATH and request.get("method") == "POST"
                                    and request.get("same_origin") is True and request.get("main_frame") is True
                                    and request.get("query") == {} and request.get("outcome") == "not_sent"
                                    for request in controls.get("requests_not_sent", ())))
        initial_home = (expected_scope == CONTROL_SCOPE and controls.get("reason") == "attachment_detail_click_not_bound"
                        and controls.get("detail_control_count") == 0 and controls.get("requests_not_sent") == [])
        if not (home_prepare or initial_home):
            raise ValueError("jilin_attachment_binding_followup_unverified")
    elif use_control:
        expected_scope = DETAIL_SCOPE
    expected_status = "review" if use_control or probe_home else "completed"
    if (type(after_attempt) is not int or not prior or scope_for(prior) != expected_scope
            or (prior.get("status"), prior.get("attempt"), prior.get("source_sha256")) != (
                expected_status, after_attempt, source_sha256)
            or (not use_control and not probe_home and controls.get("title_control_count") != 0)
            or (probe_detail and not use_control and controls.get("row_click_bound") is not True)
            or not isinstance(prior.get("reference"), dict)
            or not SHA256.fullmatch(prior.get("listing_sha256", ""))):
        raise ValueError("jilin_attachment_binding_followup_unverified")
    row = ledger.db.execute(
        "SELECT 1 FROM attempts WHERE (id,dataset,period,scope,kind,outcome,http_status)=(?,?,?,?,?,?,?) "
        "AND finished_at IS NOT NULL AND NOT EXISTS (SELECT 1 FROM released_attempts WHERE attempt_id=attempts.id)",
        (after_attempt, DATASET, prior["period"], expected_scope, "collect", "success", 200),
    ).fetchone()
    if row is None:
        raise ValueError("jilin_attachment_binding_followup_unverified")
    result = {"after_attempt": after_attempt, "prior_listing_sha256": prior["listing_sha256"],
              "prior_reference": prior["reference"]}
    if probe_detail:
        result["probe_detail"] = True
    if use_control:
        result["use_control"] = True
    if probe_home:
        result["probe_home"] = True
    if home_prepare:
        result["home_prepare"] = True
    return result


def _verify_unissued_home_search(ledger, prior, source_sha256, attempt):
    from .production_jilin_review import _jsonl

    reason = "attachment_home_download_action_unbound"
    error = "jilin_attachment_binding_followup_unverified"
    controls = prior.get("controls", {})
    if (prior.get("attempt"), prior.get("approval"), prior.get("source_sha256"), prior.get("status"),
            prior.get("reason"), prior.get("max_listing_queries"), prior.get("max_downloads")) != (
            attempt, APPROVAL, source_sha256, "review", reason, 1, 0) or controls.get("search") != {
            "search_clicked": True, "matching_rows": None, "matching_row_actions": None}:
        raise ValueError(error)
    source = prior.get("source_home_attempt")
    reference, listing = prior.get("prior_reference"), prior.get("prior_listing_sha256")
    if (type(source) is not int or source >= attempt or not isinstance(reference, dict)
            or prior.get("reference") != reference or not isinstance(listing, str) or not SHA256.fullmatch(listing)):
        raise ValueError(error)
    latest = ledger.db.execute("SELECT id,scope,outcome,reason FROM attempts WHERE dataset=? AND kind='collect' "
                               "AND period=? AND scope GLOB ? ORDER BY id DESC LIMIT 1",
                               (DATASET, prior["period"], SCOPE + "*")).fetchone()
    if latest is None or tuple(latest) != (attempt, HOME_SEARCH_SCOPE, "not_sent", "jilin_attachment_home_inspected"):
        raise ValueError(error)
    requests = ledger.db.execute("SELECT run,sequence,path,charged,outcome,http_status FROM production_requests "
                                 "WHERE attempt_id=? ORDER BY sequence", (attempt,)).fetchall()
    charged = [tuple(row) for row in requests if row["charged"] == 1]
    if not charged or any((path, outcome, status) not in {
            (allowed, "finished", 200) for allowed in HOME_ENTRY_PATHS | {HOME_LATEST_PATH}}
            for _, _, path, _, outcome, status in charged):
        raise ValueError(error)
    observed = {(event.get("run"), event.get("sequence")): event for _, event in
                _jsonl(ledger.path.parent / "evidence/production_requests.jsonl")
                if event.get("official_attempt_id") == attempt and event.get("event") == "business_request"}
    if (any(row["charged"] not in (0, 1) or row["charged"] == 0 and row["outcome"] != "not_sent" for row in requests)
            or any(row[:2] not in observed or observed[row[:2]].get("navigation_stage") == "attachment_home_search"
                   for row in charged)
            or sum(row[2] == HOME_LATEST_PATH and observed[row[:2]].get("navigation_stage") == "attachment_home"
                   for row in charged) != 1):
        raise ValueError(error)
    refs = archived_responses(ledger.path.parent)
    if refs.get(source) != listing or attempt in refs:
        raise ValueError(error)
    return {"probe_home": True, "home_prepare": True, "home_search_verify": True, "after_attempt": attempt,
            "source_home_attempt": source, "prior_listing_sha256": listing, "prior_reference": reference}


def scope_for(plan):
    if plan.get("probe_home") is True:
        if plan.get("home_search_verify") is True:
            return HOME_SEARCH_VERIFY_SCOPE
        if plan.get("home_search_retry") is True:
            return HOME_SEARCH_SCOPE
        if plan.get("home_bind_retry") is True:
            return HOME_BIND_SCOPE
        if plan.get("home_panel_retry") is True:
            return HOME_PANEL_SCOPE
        if plan.get("home_click_retry") is True:
            return HOME_CLICK_SCOPE
        if plan.get("home_ready_retry") is True:
            return HOME_RETRY_SCOPE
        return HOME_READY_SCOPE if plan.get("home_prepare") is True else HOME_SCOPE
    if plan.get("probe_detail") is True:
        return CONTROL_SCOPE if plan.get("use_control") is True else DETAIL_SCOPE
    return BINDING_SCOPE if "after_attempt" in plan else SCOPE


def schedule(province, source_sha256, approval, *, record, after_attempt=None, probe_detail=False, probe_home=False):
    if (province.id != "jilin" or approval != APPROVAL or not isinstance(source_sha256, str)
            or not SHA256.fullmatch(source_sha256) or probe_detail and probe_home
            or (probe_detail or probe_home) and after_attempt is None):
        raise ValueError("jilin_attachment_preflight_approval_or_source_invalid")
    spec = validate_scope(province, [DATASET])[DATASET]
    if (spec.period["kind"] != "snapshot" or spec.scopes or spec.documents is not None
            or spec.source.get("download_candidates_only") is not True):
        raise ValueError("jilin_attachment_spec_changed")
    instance = province.instance().resolve()
    state = StateStore(instance / "state")
    with closing(Ledger(instance / "ledger.sqlite3", read_only=True)) as ledger, state._edit_state_map(STATE) as plans:
        if DATASET not in ensure_receipt(ledger, province)["scope"]:
            raise ValueError("jilin_attachment_dataset_outside_handoff")
        if state.read("jilin_filter_admissions", {}).get(DATASET, {}).get("mode") != "no_filters":
            raise ValueError("jilin_attachment_waits_for_filter_proofs")
        _source_rows(ledger, spec, source_sha256)
        if after_attempt is not None:
            followup = _binding_followup(ledger, plans.get(DATASET), source_sha256, after_attempt,
                                         probe_detail=probe_detail, probe_home=probe_home)
        elif DATASET in plans:
            raise ValueError("jilin_attachment_preflight_already_reserved")
        else:
            followup = {}
        if (not any(followup.get(key) for key in ("home_ready_retry", "home_click_retry", "home_panel_retry",
                                                "home_bind_retry", "home_search_retry", "home_search_verify"))
                and any(plan.get("status") == "pending" for plan in state.read("jilin_filter_trials", {}).values())):
            raise ValueError("jilin_attachment_waits_for_filter_proofs")
        record()
        plan = {"status": "pending", "period": periods.today().isoformat(), "source_sha256": source_sha256,
                "approval": approval,
                "max_listing_queries": 0 if followup.get("home_prepare") and not (
                    followup.get("home_search_retry") or followup.get("home_search_verify")) else 1,
                "max_downloads": 0, **followup}
        plans[DATASET] = plan
    return {"dataset": DATASET, "source_period": SOURCE_PERIOD, **plan}


def pending_task(engine, enabled):
    plan = engine.state.read(STATE, {}).get(DATASET)
    if plan and plan["status"] == "pending" and any(spec.id == DATASET for spec in enabled):
        return {"dataset": DATASET, "period": plan["period"], "scope": scope_for(plan)}


def identity_for(account_alias, period, source_sha256, after_attempt=None):
    dimensions = {"_page_size": PAGE_SIZE, MARKER: source_sha256}
    if after_attempt is not None:
        dimensions["_jilin_attachment_after_attempt"] = after_attempt
    return TaskIdentity("jilin", account_alias, DATASET, {"kind": "snapshot", "label": period},
                        dimensions, 1)


async def collect(engine, spec, period, scope=SCOPE):
    plan = engine.state.read(STATE, {}).get(DATASET)
    home_prepare = scope in HOME_PREPARE_SCOPES
    if (spec.id != DATASET or not plan or plan["status"] != "pending" or plan["period"] != period
            or plan["approval"] != APPROVAL
            or plan["max_listing_queries"] != (0 if home_prepare and scope not in (HOME_SEARCH_SCOPE, HOME_SEARCH_VERIFY_SCOPE) else 1)
            or plan["max_downloads"] != 0
            or scope != scope_for(plan)):
        raise Fault("jilin_attachment_preflight_unreserved", "local", unsent=True)
    transport = engine.transport
    settled = {}
    try:
        if period != periods.today().isoformat():
            raise ValueError("jilin_attachment_preflight_period_expired")
        if engine.ledger.db.execute("SELECT 1 FROM attempts WHERE dataset=? AND period=? AND scope=?",
                                    (DATASET, period, scope)).fetchone():
            raise ValueError("jilin_attachment_preflight_attempt_exists")
        archived = _source_rows(engine.ledger, spec, plan["source_sha256"])
        sized = engine._sized(spec, PAGE_SIZE)
        pagination = sized.request["pagination"]
        request = paging.apply(sized.build(period, {}), pagination, 1)
        request.update({MARKER: plan["source_sha256"], "_jilin_cold_menu_retry": True})
        if home_prepare:
            reference, native = _reference(archived, archived)
            if reference != plan.get("prior_reference"):
                raise ValueError("jilin_attachment_binding_followup_reference_changed")
            request[HOME_PREPARE] = True
            if scope in (HOME_SEARCH_SCOPE, HOME_SEARCH_VERIFY_SCOPE):
                request[HOME_SEARCH] = native["title"]
        identity = identity_for(engine.account_alias, period, plan["source_sha256"], plan.get("after_attempt"))
        result = await engine.request("collect", request, spec.response, dataset=DATASET, period=period,
                                      scope=scope, identity=identity, lane=spec.source.get("lane"))
        if home_prepare:
            raise Fault("jilin_attachment_home_listing_unexpected", "unknown")
        payload = json.loads(result.response.body)
        current = paging.get_path(payload, pagination["records"]) or []
        proof = (result.response.operation or {}).get("jilin_snapshot_page") or {}
        if not isinstance(current, list) or not proof.get("attempt_id"):
            raise ValueError("jilin_attachment_preflight_listing_unverified")
        settled.update(attempt=proof["attempt_id"], listing_sha256=hashlib.sha256(result.response.body).hexdigest())
        reference, native = _reference(archived, current)
        if "after_attempt" in plan and reference != plan.get("prior_reference"):
            raise ValueError("jilin_attachment_binding_followup_reference_changed")
        if scope == HOME_SCOPE:
            view = await transport.navigation.probe_attachment_home(navigation_plan(spec), proof["attempt_id"])
        elif scope in (DETAIL_SCOPE, CONTROL_SCOPE):
            view = await transport.navigation.probe_attachment_detail(navigation_plan(spec), native,
                                                                      proof["attempt_id"], use_control=scope == CONTROL_SCOPE)
        else:
            view = await transport.navigation.inspect_attachment_row(navigation_plan(spec), native)
        settled.update(reference=reference, controls=view, status="completed" if view.get("ready") else "review")
    except Fault as fault:
        if fault.code == "spacing_not_elapsed":
            raise
        if home_prepare and fault.code == "jilin_attachment_home_inspected" and fault.unsent:
            row = engine.ledger.db.execute("SELECT id FROM attempts WHERE dataset=? AND period=? AND scope=? "
                                          "AND outcome='not_sent' AND reason=? AND finished_at IS NOT NULL",
                                          (DATASET, period, scope, fault.code)).fetchone()
            view = fault.detail.get("controls")
            if row is None or not isinstance(view, dict):
                settled.update(status="review", reason="jilin_attachment_preflight_evidence_invalid")
            else:
                settled.update(attempt=row["id"], reference=plan["prior_reference"], controls=view,
                               status="completed" if view.get("ready") else "review", reason=view.get("reason"))
        else:
            settled.update(status="review", reason=fault.code)
        if not (fault.unsent and fault.category == "local" or fault.category == "site_data" and fault.http_status == 200):
            raise
    except (ValueError, KeyError, TypeError, OSError) as error:
        reason = str(error) if type(error) is ValueError and str(error).startswith("jilin_attachment_") else None
        settled.update(status="review", reason=reason or "jilin_attachment_preflight_evidence_invalid")
    finally:
        transport.forget_page()
        if settled:
            with engine.state._edit_state_map(STATE) as plans:
                if plans.get(DATASET) != plan:
                    raise ValueError("jilin_attachment_preflight_plan_changed")
                plans[DATASET] = {**plan, **settled}
            engine.state.event("jilin_attachment_preflight_settled", dataset=DATASET, period=period, **settled)
