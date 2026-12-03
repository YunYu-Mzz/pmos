"""Reviewed directory identity rules and receipts for formal collection."""
from dataclasses import dataclass, replace
import hashlib
import json
from pathlib import Path
import re

from . import paging, platform
from .browser.transport import MAX_RESPONSE_BYTES
from .contracts import canonical, reject_secrets
from .faults import Fault
from .production_accounting import _event_time, _request_events
from .validate import classify_envelope

PENDING = "production_directory_ownership_pending"
REJECTED = "production_directory_ownership_rejected"
REQUEST_KEY = "_production_directory_ownership"
PAGE_KEY = "_production_directory_ownership_page"
PAGER_KEY = "_production_directory_ownership_pager"
RESPONSE_PINNED = "response_pinned"
CONFIGURED_ZERO = "configured_zero"
NO_COLUMN = "no_column_configured"
EMPTY_MODES = frozenset({CONFIGURED_ZERO, NO_COLUMN})
DISCLOSURE_CONFIGURATION = "/px-settlement-infpubquery/ipParameterConfiguration/getByConditionByPublishType"
DISCLOSURE_TARGETS = frozenset({"/px-settlement-infpubquery/ipDisclosureApply/getData",
                               "/px-settlement-infpubquery/ipDisclosureApply/getDataJY"})
MEMBER_TARGET = "/px-settlement-infpubquery/ipMembersDisclosureNew/queryMembersDisApply"
MEMBER_CONFIGURATION = "/px-settlement-infpubquery/ipParameterConfiguration/getByCondition"
MEMBER_SIZES = (20, 50, 100, 200, 500, 1000)
# Reviewed menu and canonical memberType digests from HL-7d/7f. A spec must
# explicitly opt in and agree with both, even when no other table is enabled.
MEMBER_ANCHORS = {
    "HL287": ("d9866fd0e9921b16c42b397195d1d4d18f437f570c8f780e3e185e3563dac6db",
              "536549599ec6c3b859cd3970025779a13d061783c73e663fea7f963e98379aa8"),
    "HL288": ("76a2eafce59d37245d52517e3617260f669809b5ee204ff2dfb3eb8cffde0fd8",
              "f20e4586c63ba3b2c06a97c4e585acea4a2977c3d8d81dc2d1f2275439ad90a7"),
    "HL289": ("ffa51e2469f3dd970d2cd45751b31251dc7442ab46c238e625b134dfde9198a5",
              "046419ca5ecebeb34fdfe9dde8106ccee5ce39f8e4dd115e8ef20b869f8bed82"),
    "HL290": ("03739b39b4adb5ff786ae0c8157196d33f74e5f2df307d11c5f5a5d7162584a8",
              "68fec0473e988a1ef1c13c4f9b9a15cc67de203de8be796ce82ae4fd7b158e64"),
}
CONTRACT_INVALID = "production_directory_ownership_contract_invalid"
EMPTY_CONFIGURATION = "production_directory_configuration_known_empty"
CONFIGURATION_EVIDENCE = "directory_configurations"
LEGACY_FIELDS_CHANGED = "liaoning_record_fields_changed"
FOUR_STEP_UNVERIFIED = "directory_ownership_four_step_receipt_unverified"
REVIEW_EVIDENCE_FIELDS = ("four_step_receipt_sha256", "column_source_sha256", "continuation_snapshot_sha256")
RECEIPTS = """
CREATE TABLE IF NOT EXISTS production_directory_ownership(
    attempt_id INTEGER PRIMARY KEY REFERENCES attempts(id),
    source_sha256 TEXT NOT NULL, proof_json TEXT NOT NULL)
"""
REVIEWS = """
CREATE TABLE IF NOT EXISTS production_directory_ownership_reviews(
    attempt_id INTEGER PRIMARY KEY REFERENCES attempts(id),
    source_sha256 TEXT NOT NULL, spec_sha256 TEXT NOT NULL,
    decision TEXT NOT NULL CHECK(decision IN ('accept','reject')),
    reviewed_at TEXT NOT NULL, approval TEXT NOT NULL, accepted_page INTEGER NOT NULL, receipt_json TEXT NOT NULL)
"""


def is_digest(value):
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) is not None


def sha(data):
    return hashlib.sha256(data).hexdigest()


def wire_body(request):
    try:
        if hasattr(request, "post_data_buffer"):
            return request.post_data_buffer
        value = request.post_data
        return value.encode("utf-8") if isinstance(value, str) else None
    except (ValueError, UnicodeError):
        return None


def _path(value, path):
    for key in path.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


def _column_path(path):
    # These values are shared by several Heilongjiang columns.
    return (isinstance(path, str) and re.fullmatch(r"[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)*", path)
            and not {"publishtype", "informationtypeid"}.intersection(path.lower().split(".")))


def _column_matches(value, path, expected):
    item = _path(value, path)
    return (type(item) in (str, int) and item != "" and sha(canonical(item)) == expected)


def _json_fields(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("duplicate_key")
    return value


@dataclass(frozen=True)
class ColumnSource:
    """Paths in a separately reviewed site configuration, pinned by body SHA."""
    sha256: str
    menu_field: str
    column_field: str


@dataclass(frozen=True)
class ConfigurationColumn:
    array_path: str
    field: str

    def match_index(self, body, expected):
        rows = _path(body, self.array_path)
        if not isinstance(rows, list):
            return None
        match = None
        try:
            for index, row in enumerate(rows):
                if not isinstance(row, dict):
                    return None
                if _column_matches(row, self.field, expected):
                    if match is not None:
                        return None
                    match = index
        except (ValueError, RecursionError):
            return None
        return match


@dataclass(frozen=True)
class Rule:
    path: str
    shared: bool
    query_model_sha256: str | None = None
    configuration_path: str | None = None
    request_field: str | None = None
    request_sha256: str | None = None
    envelope_field: str | None = None
    row_field: str | None = None
    response_sha256: str | None = None
    mode: str | None = None
    rows_path: str | None = None
    column_source: ColumnSource | None = None
    configuration_menu_field: str | None = None
    configuration_column: ConfigurationColumn | None = None
    empty_listing: str | None = None
    member_record_key: str | None = None

    @property
    def response_pinned(self):
        return self.mode == RESPONSE_PINNED

    def configuration_match(self, body):
        if self.member_record_key and (not isinstance(body.get("data"), list) or len(body["data"]) != 1):
            return None
        return self.configuration_column.match_index(body, self.response_sha256)

    def member_wire_matches(self, raw, pager, menu_sha256):
        try:
            body = json.loads(raw, object_pairs_hook=_json_fields)
            menu = _path(body, "data.menuId")
            member = _path(body, "data.memberType")
            return (_matches_value(_path(body, "pageInfo.pageNum"), pager["page"])
                    and _matches_value(_path(body, "pageInfo.pageSize"), pager["size"])
                    and type(member) is str and sha(canonical(member)) == self.response_sha256
                    and (menu is None or type(menu) is str and sha(menu.encode()) == menu_sha256))
        except (TypeError, ValueError, RecursionError):
            return False

    def request_matches(self, request):
        try:
            return _column_matches(json.loads(wire_body(request)), self.request_field, self.request_sha256)
        except (TypeError, ValueError, RecursionError):
            return False

    def check_response(self, raw, parsed, outcome=None):
        if self.response_pinned:
            return self._check_pinned_rows(raw, parsed, outcome)
        if not self.response_sha256 or (not parsed.rows and not self.envelope_field):
            raise Fault(PENDING, "site_data", detail={"ownership_reason": "response_column_unproven"})
        try:
            if self.envelope_field and not _column_matches(json.loads(raw), self.envelope_field, self.response_sha256):
                raise ValueError()
            if self.row_field and not all(_column_matches(row, self.row_field, self.response_sha256) for row in parsed.rows):
                raise ValueError()
        except (TypeError, ValueError, RecursionError):
            raise Fault(PENDING, "site_data", detail={"ownership_reason": "response_column_mismatch"}) from None

    def _check_pinned_rows(self, raw, parsed, outcome):
        # Check the wire rows as well as the decoder result, so a projection
        # or ignored row cannot supply ownership for an unchecked original.
        try:
            value = json.loads(raw, object_pairs_hook=_json_fields)
            rows = paging.get_path(value, self.rows_path)
            if not rows or not parsed.rows or outcome is None or outcome.result != "saved":
                raise Fault(PENDING, "site_data", detail={"ownership_reason": "response_column_unproven"})
            if (not isinstance(rows, list) or len(rows) != len(parsed.rows) or parsed.empty
                    or not all(_column_matches(row, self.row_field, self.response_sha256)
                               for group in (rows, parsed.rows) for row in group)):
                raise ValueError()
        except (TypeError, ValueError, RecursionError):
            raise Fault(PENDING, "site_data", detail={"ownership_reason": "response_column_mismatch"}) from None


def _declaration(spec):
    contract = spec.source.get("decoder_contract")
    return contract.get("directory_ownership") if isinstance(contract, dict) else None


def declared_pin(spec):
    declared = _declaration(spec)
    return isinstance(declared, dict) and declared.get("mode") == RESPONSE_PINNED


def _check_member_declaration(registration, spec, contract, response, binding, column):
    request = spec.request
    p = request.get("pagination", {})
    size = p.get("page_size")
    decoder = spec.source["decoder_contract"]
    fields = decoder.get("field_sets")
    if (not registration.reviewed_disclosure_navigation or not registration.production_directory_evidence
            or request["path"] not in registration.shared_directory_paths or request["method"] != "POST"
            or request.get("capture", "response") != "response" or request.get("action") is not None
            or any(request.get(key) for key in ("set", "preflight", "match_request_body"))
            or spec.scopes or spec.documents is not None or spec.directory_file is not None or spec.directory_scans
            or spec.period.get("daily") or decoder.get("profile") != "directory"
            or contract["configuration_path"] != MEMBER_CONFIGURATION
            or contract.keys() & {"column_source", "configuration_menu_field"}
            or column != ConfigurationColumn("data", "memberType")
            or response.get("row_field") != "memberType" or contract.get("member_record_key") != "guid"
            or not isinstance(fields, list) or not fields
            or any(not isinstance(group, list) or not {"guid", "memberType"}.issubset(group) for group in fields)
            or not is_digest(spec.source.get("menu_identity_sha256"))
            or (spec.source["menu_identity_sha256"], response.get("column_sha256")) != MEMBER_ANCHORS.get(spec.id)
            or contract["query_model_sha256"] != response["column_sha256"]
            or len(request["prepare"]) != 1 or type(size) is not int or size not in MEMBER_SIZES
            or (p.get("first_page", 1), p.get("page"), p.get("records"), p.get("total")) != (1, "args.1", "data.list", "data.total")
            or "last" in p or request.get("args") != [None, 1, size]
            or (binding.get("component"), binding.get("periodKind"), binding.get("wirePageFields")) != (
                "marketShowQueryZHC", "snapshot", ["pageInfo.pageNum", "pageInfo.pageSize"])
            or binding.get("preparePeriod") is not None or binding.get("preparePageSize") != size
            or not isinstance(binding.get("queryText"), str) or not binding["queryText"].strip()
            or "empty_listing" in contract and (spec.id != "HL290" or contract["empty_listing"] != CONFIGURED_ZERO
                                                 or spec.id not in registration.production_directory_configured_zeros)):
        raise ValueError(CONTRACT_INVALID)


def _check_empty_declaration(registration, spec, contract, response, binding, config, column, source, config_menu):
    mode = contract["empty_listing"]
    request = spec.request
    p = request.get("pagination", {})
    size = p.get("page_size")
    if (spec.id in MEMBER_ANCHORS or not registration.reviewed_disclosure_navigation
            or not isinstance(mode, str) or mode not in EMPTY_MODES
            or spec.source["decoder_contract"].get("profile") != "directory" or spec.scopes or spec.documents is not None
            or spec.directory_file is not None or spec.directory_scans or request["path"] not in DISCLOSURE_TARGETS
            or request["method"] != "POST" or request.get("capture", "response") != "response"
            or request.get("action") is not None or request.get("set") or request.get("preflight")
            or config != DISCLOSURE_CONFIGURATION or source is not None or config_menu is not None or len(request["prepare"]) != 1
            or (p.get("first_page", 1), p.get("page"), p.get("records"), p.get("total")) != (1, "args.1", "data.list", "data.total")
            or "last" in p or type(size) is not int or not 0 < size < 2**53 or request.get("args") != [None, 1, size]
            or not is_digest(spec.source.get("menu_identity_sha256"))
            or (binding.get("component"), binding.get("periodKind"), binding.get("wirePageFields")) != (
                "operationOrganizationQuery", "snapshot", None)
            or binding.get("preparePeriod") is not None or binding.get("preparePageSize") != size
            or not isinstance(binding.get("queryText"), str) or not binding["queryText"].strip()):
        raise ValueError(CONTRACT_INVALID)
    if mode == CONFIGURED_ZERO:
        if (spec.id not in registration.production_directory_configured_zeros | registration.production_directory_empty_configurations
                or column != ConfigurationColumn("data", "guid") or response.get("row_field") != "informationId"):
            raise ValueError(CONTRACT_INVALID)
    elif (spec.id not in registration.production_directory_empty_configurations or "response" in contract or column is not None):
        raise ValueError(CONTRACT_INVALID)
    return mode


def rule(registration, specs, spec):
    declared = _declaration(spec)
    has_column = isinstance(declared, dict) and "configuration_column" in declared
    has_empty = isinstance(declared, dict) and "empty_listing" in declared
    has_member = isinstance(declared, dict) and "member_record_key" in declared
    if not registration.production_directory_ownership:
        if has_empty or has_member:
            raise ValueError(CONTRACT_INVALID)
        return None
    if spec.period["kind"] != "snapshot":
        if declared_pin(spec) or has_column or has_empty or has_member:
            raise ValueError(CONTRACT_INVALID)
        return None
    path = spec.request["path"]
    shared = path in registration.shared_directory_paths or any(
        other.id != spec.id and other.request.get("path") == path for other in specs.values())
    if declared is None:
        return Rule(path, shared=True) if shared else None
    if not isinstance(declared, dict):
        raise ValueError(CONTRACT_INVALID)
    pinned = declared.get("mode") == RESPONSE_PINNED
    response = declared.get("response", {})
    if not isinstance(response, dict) or response.keys() - {"row_field", "envelope_field", "column_sha256"}:
        raise ValueError(CONTRACT_INVALID)
    row, envelope, response_sha = (response.get(key) for key in ("row_field", "envelope_field", "column_sha256"))
    if response and (not (row or envelope) or not is_digest(response_sha)
                     or any(not _column_path(response[key]) for key in ("row_field", "envelope_field") if key in response)):
        raise ValueError(CONTRACT_INVALID)
    if shared:
        model, config = declared.get("query_model_sha256"), declared.get("configuration_path")
        keys = {"query_model_sha256", "configuration_path", "response"}
        if pinned:
            keys |= {"mode", "column_source", "configuration_menu_field", "configuration_column", "empty_listing"}
            if path == MEMBER_TARGET:
                keys.add("member_record_key")
        if (declared.keys() - keys or not is_digest(model) or not isinstance(config, str)
                or not re.fullmatch(r"/[A-Za-z0-9_/-]+", config) or config == path):
            raise ValueError(CONTRACT_INVALID)
        if pinned:
            rows_path = spec.request.get("pagination", {}).get("records", spec.response.get("data_field", "data"))
            binders = [step for step in spec.request.get("prepare", ())
                       if step.get("script") == registration.production_query_hook_script]
            if ((not row and declared.get("empty_listing") != NO_COLUMN) or envelope
                    or not _column_path(rows_path) or spec.response.get("kind", "json") != "json"
                    or spec.request.get("transport") != "component" or spec.keepalive
                    or any(other.request.get("path") == config for other in specs.values())
                    or not registration.production_query_hook_script or len(binders) != 1
                    or not isinstance(binders[0].get("args"), dict) or "unless" in binders[0]):
                raise ValueError(CONTRACT_INVALID)
            source = None
            config_menu = declared.get("configuration_menu_field")
            if "configuration_menu_field" in declared and not _column_path(config_menu):
                raise ValueError(CONTRACT_INVALID)
            if "column_source" in declared:
                value = declared["column_source"]
                if (not isinstance(value, dict) or value.keys() != {"sha256", "menu_field", "column_field"}
                        or not is_digest(value["sha256"]) or not all(_column_path(value[k]) for k in ("menu_field", "column_field"))):
                    raise ValueError(CONTRACT_INVALID)
                source = ColumnSource(**value)
            column = None
            if has_column:
                if (spec.id in registration.production_directory_empty_configurations
                        and declared.get("empty_listing") != CONFIGURED_ZERO):
                    raise ValueError(EMPTY_CONFIGURATION + ":" + spec.id)
                value = declared["configuration_column"]
                if (not isinstance(value, dict) or value.keys() != {"array_path", "field"}
                        or not all(_column_path(path) for path in value.values())):
                    raise ValueError(CONTRACT_INVALID)
                column = ConfigurationColumn(**value)
            if path == MEMBER_TARGET:
                _check_member_declaration(registration, spec, declared, response, binders[0]["args"], column)
                empty = declared.get("empty_listing")
            else:
                empty = _check_empty_declaration(registration, spec, declared, response, binders[0]["args"], config,
                                                 column, source, config_menu) if has_empty else None
            return Rule(path, True, model, config, row_field=row, response_sha256=response_sha,
                        mode=RESPONSE_PINNED, rows_path=rows_path, column_source=source,
                        configuration_menu_field=config_menu, configuration_column=column, empty_listing=empty,
                        member_record_key=declared.get("member_record_key"))
        return Rule(path, True, model, config, envelope_field=envelope, row_field=row, response_sha256=response_sha)
    request_field, request_sha = declared.get("request_field"), declared.get("request_sha256")
    if (declared.keys() - {"request_field", "request_sha256", "response"}
            or not _column_path(request_field) or not is_digest(request_sha) or not response):
        raise ValueError(CONTRACT_INVALID)
    return Rule(path, False, request_field=request_field, request_sha256=request_sha,
                envelope_field=envelope, row_field=row, response_sha256=response_sha)


def validate_pins(registration, specs):
    if not registration.production_directory_ownership:
        for spec in specs.values():
            rule(registration, specs, spec)
        return {}
    columns, rules = {}, {}
    for name, spec in specs.items():
        declared = _declaration(spec)
        if (isinstance(declared, dict) and declared.keys() & {"configuration_column", "empty_listing", "member_record_key"}
                and not declared_pin(spec)):
            raise ValueError(CONTRACT_INVALID)
        if declared_pin(spec):
            pin = rule(registration, specs, spec)
            rules[name] = pin
            if pin.response_sha256 is not None:
                columns.setdefault(pin.response_sha256, []).append(name)
            if (pin.empty_listing or pin.member_record_key) and any(other.id != name and (other.source.get("menu_identity_sha256") ==
                    spec.source["menu_identity_sha256"] or other.source.get("menu_path") == spec.source.get("menu_path"))
                    for other in specs.values()):
                raise ValueError(CONTRACT_INVALID)
    conflicts = sorted(",".join(sorted(names)) for names in columns.values() if len(names) > 1)
    if conflicts:
        raise ValueError("production_directory_response_column_duplicate:" + ";".join(conflicts))
    return rules


def navigation_spec(registration, spec, pin):
    if not pin or not pin.response_pinned or pin.empty_listing == NO_COLUMN or pin.member_record_key:
        return spec
    # The existing province navigator keys its mount audit on the presence
    # of directoryOwnership. Supply only its input contract; component_steps
    # removes it before running the province's ordinary native query binder.
    steps = [{**step, "args": {**step["args"], "directoryOwnership": {
        "adapter": "pmosResponsePinnedDirectory", "modelFields": ["menuId"], "targetPath": pin.path,
    }}} if step.get("script") == registration.production_query_hook_script else step
             for step in spec.request.get("prepare", ())]
    return replace(spec, request={**spec.request, "prepare": steps})


def navigation_plan(registration, spec, pin):
    plan = registration.plan(navigation_spec(registration, spec, pin))
    if pin and (pin.empty_listing or pin.member_record_key):
        if (not plan or not plan.get("disclosure") or plan["entry"] != spec.request["frame"]
                or plan.get("menu_sha256") != spec.source["menu_identity_sha256"]):
            raise ValueError(CONTRACT_INVALID)
        if pin.empty_listing == NO_COLUMN or pin.member_record_key:
            # The common native probe verifies the model and acts directly.
            plan = {**plan, "query_hook": True}
    return plan


def _menu_model_sha(menu):
    return sha(canonical({"menuId": menu})) if type(menu) is str and menu else None


def configuration_request_model(raw, rule):
    if rule.configuration_menu_field:
        try:
            return _menu_model_sha(_path(json.loads(raw, object_pairs_hook=_json_fields), rule.configuration_menu_field))
        except (ValueError, RecursionError):
            return None


def configuration_response_matches(body, rule, request_model):
    if rule.configuration_menu_field and request_model != rule.query_model_sha256:
        return False
    # If this endpoint has a reviewed mapping in its response, also check it
    # on the current page rather than comparing live bytes to historical ones.
    if source := rule.column_source:
        try:
            return (_menu_model_sha(_path(body, source.menu_field)) == rule.query_model_sha256
                    and _column_matches(body, source.column_field, rule.response_sha256))
        except (ValueError, RecursionError):
            return False
    return True


def page_binding(rule, identity, *, recollection=None):
    if rule and rule.configuration_column and identity is not None and identity.page is not None:
        # Same dataset, period, account, dimensions, size and operation, or
        # same explicit scan pass. Different reviewed recollections stay apart.
        return (replace(identity, page=None).key, recollection), identity.page


def continuation_pager(rule, pagination, page):
    if rule and rule.response_pinned and pagination:
        if type(page) is not int or not 0 < page < 2**53:
            raise Fault(CONTRACT_INVALID, "local", unsent=True)
        if page > 1:
            return {"page": page, "size": pagination.get("page_size", 20)}


def independent_column_source(instance, rule, original_sha):
    """Recheck an independently reviewed configuration, never a target list."""
    source = rule.column_source
    if source is None:
        raise ValueError("directory_ownership_column_source_required")
    if source.sha256 == original_sha:
        raise ValueError("directory_ownership_column_source_circular")
    config = Path(instance) / "evidence" / "directory_column_sources" / source.sha256
    try:
        if config.resolve() != config or not config.is_file() or not 0 < config.stat().st_size <= 1024 * 1024:
            raise ValueError()
        raw = config.read_bytes()
        if len(raw) > 1024 * 1024 or sha(raw) != source.sha256:
            raise ValueError()
        value = json.loads(raw, object_pairs_hook=_json_fields)
        reject_secrets(value)
        if (not isinstance(value, dict) or classify_envelope(value, 200)
                or isinstance(paging.get_path(value, rule.rows_path), list) or isinstance(value.get("data"), list)
                or not _column_matches(value, source.column_field, rule.response_sha256)):
            raise ValueError()
        if _menu_model_sha(_path(value, source.menu_field)) != rule.query_model_sha256:
            raise ValueError()
    except (OSError, TypeError, ValueError, RecursionError, RuntimeError):
        raise ValueError("directory_ownership_column_source_unverified") from None
    return source.sha256


def _review_configuration(instance, rule, digest, index):
    path = instance / "evidence" / CONFIGURATION_EVIDENCE / digest
    try:
        if path.resolve() != path or not path.is_file():
            raise ValueError()
        with path.open("rb") as stream:
            raw = stream.read(MAX_RESPONSE_BYTES + 1)
        if len(raw) > MAX_RESPONSE_BYTES or sha(raw) != digest:
            raise ValueError()
        body = json.loads(raw, object_pairs_hook=_json_fields)
    except (OSError, ValueError, RecursionError, RuntimeError):
        raise ValueError("directory_ownership_configuration_original_unverified") from None
    if classify_envelope(body, 200) or rule.configuration_match(body) != index:
        raise ValueError("directory_ownership_configuration_column_unverified")
    return platform.business_status(body)


def _matches_fields(record, expected):
    return all(key in record and _matches_value(record[key], value)
               for key, value in expected.items())


def _matches_value(actual, expected):
    return (type(actual) is type(expected) and (actual.keys() == expected.keys() and _matches_fields(actual, expected)
            if isinstance(expected, dict) else actual == expected))


def _review_wire_rows(db, entry, configuration_entry, rule, method, run, configuration, target):
    rows = db.execute("SELECT * FROM production_requests WHERE attempt_id=? AND charged=1 AND path=?",
                      (entry["id"], rule.path)).fetchall()
    config = db.execute("SELECT * FROM production_requests WHERE run=? AND sequence=?",
                        (run, configuration)).fetchone()
    if (len(rows) != 1 or config is None or (config["sequence"], config["path"]) != (configuration, rule.configuration_path)
            or (rows[0]["sequence"], rows[0]["method"]) != (target, method)):
        raise ValueError(FOUR_STEP_UNVERIFIED)
    answer, = rows
    for row, owner in ((config, configuration_entry), (answer, entry)):
        if ((row["attempt_id"], row["run"], row["outcome"], row["charged"], row["http_status"], row["reason"])
                != (owner["id"], run, "finished", 1, 200, None) or not row["method"] or row["ended_at"] is None
                or not owner["started_at"] <= row["started_at"] <= row["ended_at"] <= owner["finished_at"]):
            raise ValueError(FOUR_STEP_UNVERIFIED)
    if config["ended_at"] > answer["started_at"]:
        raise ValueError(FOUR_STEP_UNVERIFIED)
    if configuration_entry["id"] != entry["id"] and (configuration_entry["finished_at"] > entry["started_at"]
            or db.execute("SELECT 1 FROM production_requests WHERE attempt_id=? AND path=? AND charged!=0 LIMIT 1",
                          (entry["id"], rule.configuration_path)).fetchone()):
        raise ValueError(FOUR_STEP_UNVERIFIED)
    return config, answer


def _review_journal(instance, entry, proof, config, target, status, *, pager=None, anchor=None):
    """Pair the durable receipt with the ordered GATE-45 events that produced it."""
    mount = {key: proof[key] for key in ("mount_generation", "menu_sha256")}
    dataset = {"dataset": entry["dataset"], "navigation_stage": "leaf"}
    leaf = {**dataset, "configuration_navigation": proof["configuration_navigation"]}
    observed = {"path": config["path"], "configuration_navigation": proof["configuration_navigation"],
                "response_sha256": proof["configuration_response_sha256"],
                "configuration_match_index": proof["configuration_match_index"]}
    complete = {"http_status": 200, "outcome": "finished", "reason": None,
                "headers_received": True, "finish_confirmed": True, "response_complete": True}
    chosen = {**mount, "path": target["path"]}
    config_owner = config["attempt_id"]
    target_owner = entry["id"]
    # None as a sequence identifies events that precede target selection.
    expected = {
        (config_owner, "production_navigation_intent", None): leaf,
        (config_owner, "business_request", config["sequence"]): {"path": config["path"], "method": config["method"]},
        (config_owner, "business_response", config["sequence"]): {**complete, "business_status": status},
        (config_owner, "production_directory_configuration_observed", config["sequence"]): observed,
    }
    if anchor is not None:
        source, anchor_proof, anchor_wire = anchor
        sequence = anchor_wire["sequence"]
        expected.update({
            (config_owner, "production_directory_target_selected", sequence): {
                key: value for key, value in anchor_proof.items() if key not in ("request_run", "request_sequence")},
            (config_owner, "business_request", sequence): {"path": anchor_wire["path"], "method": anchor_wire["method"]},
            (config_owner, "business_response", sequence): {**complete, "business_status": source["business_status"]},
        })
    expected.update({
        (target_owner, "production_explicit_click", None): chosen,
        (target_owner, "production_target_selected", target["sequence"]): chosen,
        (target_owner, "production_directory_target_selected", target["sequence"]): {
            key: value for key, value in proof.items() if key not in ("request_run", "request_sequence")},
        (target_owner, "business_request", target["sequence"]): {"path": target["path"], "method": target["method"]},
        (target_owner, "business_response", target["sequence"]): {**complete, "business_status": entry["business_status"]},
    })
    found = {}
    for _, event in _request_events(instance):
        owner = event.get("official_attempt_id")
        if type(owner) is not int or owner not in (config_owner, target_owner) or event.get("run") != target["run"]:
            continue
        action = event.get("event")
        if not isinstance(action, str):
            raise ValueError(FOUR_STEP_UNVERIFIED)
        sequence = event.get("sequence")
        if (anchor is not None and owner == target_owner and (action == "production_navigation_intent"
                or action in ("business_request", "production_directory_configuration_observed") and event.get("path") == config["path"])):
            raise ValueError(FOUR_STEP_UNVERIFIED)
        if action == "production_navigation_intent" and event.get("navigation_stage") != "leaf":
            continue
        key = owner, action, sequence if type(sequence) is int else None
        if key not in expected:
            continue
        if (key in found or not _matches_fields(event, expected[key])
                or event.get("failure") is not None
                or event.get("navigation_stage") is not None and not _matches_fields(event, dataset)):
            raise ValueError(FOUR_STEP_UNVERIFIED)
        found[key] = event
    if tuple(found) != tuple(expected):
        raise ValueError(FOUR_STEP_UNVERIFIED)
    click = found[target_owner, "production_explicit_click", None]
    selected = found[target_owner, "production_target_selected", target["sequence"]]
    stage, next_stage = click.get("stage_sequence"), selected.get("stage_sequence")
    if (type(stage) is not int or type(next_stage) is not int or not 0 < stage < next_stage
            or any(event.get("explicit_click_stage_sequence") != stage for event in (click, selected))):
        raise ValueError(FOUR_STEP_UNVERIFIED)
    if pager is not None:
        try:
            # Before the separate action receipt, the click logged the pager
            # at mount readiness (before the flip), or null without a read.
            # Selection still required GATE-63's native page and body trace.
            before = click.get("pager_state")
            if "query_action_pager" in proof:
                action_matches = (_matches_fields(proof, {"query_action_pager": pager})
                                  and _matches_fields(click, {"query_action_pager": pager}))
            else:
                action_matches = ("query_action_pager" not in click and "pager_state" in click and
                                  (before is None or any(_matches_fields(click, {"pager_state": {**pager, "page": number}})
                                   for number in (1, pager["page"] - 1, pager["page"]))))
            # Compare journal times with each other; SQLite separately proves
            # the order and bounds of both wire requests.
            times = [_event_time(event) for event in found.values()]
            if not action_matches or not _matches_fields(selected, {"pager_state": pager}) or times != sorted(times):
                raise ValueError()
        except (TypeError, ValueError, OverflowError):
            raise ValueError(FOUR_STEP_UNVERIFIED) from None


def _configuration_anchor(ledger, instance, spec, rule, entry, scope, page, proof, run, target):
    from .engine import collection_page_scope, task_identity
    from .production_originals import read_attempt_original

    first = paging.first_page(spec.request["pagination"])
    source = ledger.db.execute(
        "SELECT a.*,i.identity_json,i.identity_key FROM attempts a JOIN attempt_identities i ON i.attempt_id=a.id "
        "WHERE a.id=? AND a.id NOT IN (SELECT attempt_id FROM released_attempts)", (proof["configuration_attempt_id"],)).fetchone()
    if (source is None or source["id"] >= entry["id"] or source["finished_at"] is None
            or (source["dataset"], source["period"], source["kind"], source["outcome"], source["http_status"])
            != (entry["dataset"], entry["period"], "collect", "success", 200)
            or source["business_status"] not in platform.SUCCESS_STATUS):
        raise ValueError(FOUR_STEP_UNVERIFIED)
    try:
        source_page = json.loads(source["identity_json"], object_pairs_hook=_json_fields)["page"]
        identity = json.loads(entry["identity_json"], object_pairs_hook=_json_fields)
        wanted = task_identity(identity["province"], identity["account_alias"], spec, entry["period"], scope, page=source_page)
        if (type(source_page) is not int or not first <= source_page < page or
                (source["scope"], source["identity_key"], source["identity_json"])
                != (collection_page_scope(scope, source_page), wanted.key, canonical(wanted.document()).decode())):
            raise ValueError()
        raw, digest = read_attempt_original(instance, identity["province"], dict(source), quarantined=False)
        rows = paging.get_path(json.loads(raw, object_pairs_hook=_json_fields), rule.rows_path)
        if not isinstance(rows, list) or not rows or not all(_column_matches(row, rule.row_field, rule.response_sha256) for row in rows):
            raise ValueError()
        anchor = wire_proof(ledger, source["id"], digest)
        fields = {key: value for key, value in proof.items() if key.startswith("configuration_") or key in (
            "mode", "path", "request_run", "mount_generation", "menu_sha256", "query_model_sha256", "response_column_sha256")}
        if not isinstance(anchor, dict) or not _matches_fields(anchor, fields):
            raise ValueError()
        sequence = anchor.get("request_sequence")
        if type(sequence) is not int or not proof["configuration_sequence"] < sequence < target:
            raise ValueError()
        _, wire = _review_wire_rows(ledger.db, source, source, rule, spec.request["method"], run,
                                    proof["configuration_sequence"], sequence)
    except (KeyError, TypeError, ValueError, OSError, RecursionError):
        raise ValueError(FOUR_STEP_UNVERIFIED) from None
    return source, anchor, wire


def review_evidence(ledger, instance, registration, spec, rule, entry, source_sha, *, scope="", page=None, raw=None,
                    replacement_owner=None):
    """Use the attempt's four-step receipt when present, otherwise the legacy source."""
    from . import production_directory_recollect as recollect
    from . import production_directory_snapshot as snapshot

    replacement = replacement_owner is not None
    reviewed = {}
    recovery = snapshot.continuation_review(ledger, spec, rule, entry, scope, page)
    if recovery is not None:
        reviewed[snapshot.REVIEW_KEY] = recovery
    if replacement:
        reviewed[recollect.REVIEW_KEY] = recollect.replacement_review_evidence(
            ledger, instance, *replacement_owner, spec, rule, entry, scope, page, source_sha)
    proof = {}
    if ledger._table_exists("production_directory_ownership"):
        row = ledger.db.execute("SELECT source_sha256,proof_json FROM production_directory_ownership WHERE attempt_id=?",
                                (entry["id"],)).fetchone()
        if row is not None:
            try:
                proof = json.loads(row["proof_json"], object_pairs_hook=_json_fields)
            except (TypeError, ValueError, RecursionError):
                raise ValueError(FOUR_STEP_UNVERIFIED) from None
            if row["source_sha256"] != source_sha or not isinstance(proof, dict):
                raise ValueError(FOUR_STEP_UNVERIFIED)
    column_fields = {"configuration_attempt_id", "configuration_column", "configuration_match_index",
                     "configuration_navigation", "configuration_path", "configuration_run"}
    if not column_fields.intersection(proof):
        if replacement or recovery is not None or rule.member_record_key:
            raise ValueError(FOUR_STEP_UNVERIFIED)
        return {"column_source_sha256": independent_column_source(instance, rule, source_sha)}
    if rule.configuration_column is None or not column_fields <= proof.keys():
        raise ValueError(FOUR_STEP_UNVERIFIED)
    column = rule.configuration_column
    plan = registration.plan(navigation_spec(registration, spec, rule)) or {}
    run, config, target = (proof.get(key) for key in ("request_run", "configuration_sequence", "request_sequence"))
    index, digest = proof["configuration_match_index"], proof.get("configuration_response_sha256")
    configuration_owner = proof["configuration_attempt_id"]
    expected = {"mode": RESPONSE_PINNED, "path": rule.path, "configuration_path": rule.configuration_path,
                "configuration_column": {"array_path": column.array_path, "field": column.field},
                "configuration_run": run,
                "menu_sha256": plan.get("menu_sha256"), "query_model_sha256": rule.query_model_sha256,
                "response_column_sha256": rule.response_sha256}
    if (not _matches_fields(proof, expected) or not is_digest(expected["menu_sha256"])
            or not all(isinstance(value, str) and value for value in (run, proof["configuration_navigation"],
                                                                    proof.get("mount_generation")))
            or any(not is_digest(value) for value in (digest, proof.get("configuration_body_sha256")))
            or digest == source_sha or type(config) is not int or type(target) is not int or not 0 < config < target < 2**63
            or type(configuration_owner) is not int or not 0 < configuration_owner <= entry["id"]
            or type(index) is not int or index < 0 or entry["finished_at"] is None
            or entry["business_status"] not in platform.SUCCESS_STATUS):
        raise ValueError(FOUR_STEP_UNVERIFIED)
    source, anchor, pager = entry, None, None
    carries_configuration = configuration_owner != entry["id"]
    recovery_continuation = recovery is not None and page > 1
    if carries_configuration or replacement or recovery_continuation:
        pagination = spec.request.get("pagination")
        if (raw is None or sha(raw) != source_sha or page is None or not pagination
                or page <= paging.first_page(pagination)):
            raise ValueError(FOUR_STEP_UNVERIFIED)
        pager = continuation_pager(rule, pagination, page)
        if (pager is None or not _matches_fields(proof, {"query_pager": pager})
                or not is_digest(proof.get("query_page_body_sha256"))):
            raise ValueError(FOUR_STEP_UNVERIFIED)
    if carries_configuration:
        anchor = _configuration_anchor(ledger, instance, spec, rule, entry, scope, page, proof, run, target)
        source, _, _ = anchor
    wire_config, wire_target = _review_wire_rows(ledger.db, entry, source, rule, spec.request["method"], run, config, target)
    status = _review_configuration(instance, rule, digest, index)
    _review_journal(instance, entry, proof, wire_config, wire_target, status, pager=pager, anchor=anchor)
    reviewed["four_step_receipt_sha256"] = sha(canonical(proof))
    if anchor is not None or replacement or recovery_continuation or rule.member_record_key and page > 1:
        reviewed["continuation_snapshot_sha256"] = recollect.review_continuity(
            ledger, instance, spec, rule, entry, scope, page, raw, source["id"], replacement=replacement)
    elif rule.member_record_key:
        rows = _path(json.loads(raw, object_pairs_hook=_json_fields), rule.rows_path)
        if not isinstance(rows, list):
            raise ValueError(FOUR_STEP_UNVERIFIED)
        recollect.SnapshotContinuity(spec.request["pagination"]).add(raw, page, len(rows))
    return reviewed


def retain(ledger, attempt, source_sha, proof):
    ledger.db.execute(RECEIPTS)
    ledger.db.execute("INSERT INTO production_directory_ownership VALUES (?,?,?)",
                      (attempt, source_sha, canonical(proof).decode()))


def witnessed(ledger, attempt, source_sha):
    return wire_proof(ledger, attempt, source_sha) is not None


def wire_proof(ledger, attempt, source_sha):
    if ledger._table_exists("production_directory_ownership"):
        row = ledger.db.execute("SELECT proof_json FROM production_directory_ownership WHERE attempt_id=? AND source_sha256=?",
                                (attempt, source_sha)).fetchone()
        if row is not None:
            return json.loads(row[0])
    return None


def reviewed_page(ledger, identity):
    if not ledger._table_exists("production_directory_ownership_reviews"):
        return None
    return ledger.db.execute(
        "SELECT a.*,i.identity_key,i.identity_json,r.spec_sha256,r.approval AS review_approval,"
        "r.source_sha256 AS decoder_sha256,r.receipt_json "
        "FROM production_directory_ownership_reviews r "
        "JOIN attempts a ON a.id=r.attempt_id JOIN attempt_identities i ON i.attempt_id=a.id "
        "WHERE r.decision='accept' AND r.accepted_page=1 AND i.identity_key=? "
        "AND i.attempt_id=(SELECT MAX(attempt_id) FROM attempt_identities WHERE identity_key=?) "
        "AND i.attempt_id NOT IN (SELECT attempt_id FROM released_attempts)",
        (identity.key, identity.key)).fetchone()
