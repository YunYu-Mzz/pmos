"""Formal first-page evidence for the two reviewed disclosure empty states."""
import json
from pathlib import Path
import re

from . import production_ownership as ownership
from .contracts import ParsedDirectoryEmpty, reject_secrets
from .faults import Fault
from .validate import classify_envelope

CONFIGURED_EMPTY = "directory_configured_empty"
NO_COLUMN = ownership.NO_COLUMN
PROOF = "directory_empty"
PROBE = Path(__file__).with_name("browser").joinpath("directory_evidence.js").read_text(encoding="utf-8")
MOUNT = re.compile(r"[0-9a-f]{32}")
MARKERS = {ownership.sha(text.encode()) for text in ("暂无数据", "无数据", "No data")}


def _nonfinite(_):
    raise ValueError("nonfinite_json")


def envelope(raw):
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=ownership._json_fields, parse_constant=_nonfinite)
        if (type(value) is dict and value.keys() == {"status", "message", "data"}
                and type(value["status"]) is int and value["status"] == 0 and isinstance(value["message"], str)
                and not classify_envelope(value, 200)):
            reject_secrets(value)
            return value
    except (ValueError, RecursionError):
        pass


def shape(raw, mode, size):
    """Return the source's actual pagination facts, without filling missing fields."""
    value = envelope(raw)
    if value is None:
        return None
    data = value["data"]
    if mode == NO_COLUMN and data is None:
        return {"reason": NO_COLUMN, "basis": "ui_total_zero_source_total_absent",
                "source_page": None, "source_size": None, "source_total": None}
    if (mode == ownership.CONFIGURED_ZERO and type(data) is dict and "list" in data
            and data["list"] in (None, []) and all(type(data.get(key)) is int for key in ("pageNum", "pageSize", "total"))
            and (data["pageNum"], data["pageSize"], data["total"]) == (1, size, 0)
            and ("pages" not in data or type(data["pages"]) is int and data["pages"] == 0)):
        return {"reason": CONFIGURED_EMPTY, "basis": "wire_and_ui_total_zero",
                "source_page": 1, "source_size": size, "source_total": 0}


def model(probe, mount, digest, size, *, page=1, member_sha256=None, after=False):
    fields = {"mount": mount, "model_sha256": digest, "member_type_sha256": member_sha256, "page": page, "size": size}
    if (not isinstance(mount, str) or not MOUNT.fullmatch(mount) or not isinstance(probe, dict)
            or probe.keys() != fields.keys() | ({"empty_ui"} if after else set())
            or not ownership._matches_fields(probe, fields)):
        return None
    return probe


def ui_empty(ui):
    return (isinstance(ui, dict) and ui.keys() == {"marker_sha256", "total"} and type(ui["total"]) is int
            and ui["total"] == 0 and isinstance(ui["marker_sha256"], str) and ui["marker_sha256"] in MARKERS)


def receipt(raw, mode, checked, configuration_sha):
    return {**shape(raw, mode, checked["size"]), "page": checked["page"], "size": checked["size"],
            "mount": checked["mount"], "ui": checked["empty_ui"], "target_sha256": ownership.sha(raw),
            "configuration_sha256": configuration_sha}


def parse(ledger, instance, spec, rule, period, page, raw, attempt, proof):
    """Accept a live or spooled empty only with this attempt's two completed routes and proof."""
    try:
        p = spec.request["pagination"]
        size = p["page_size"]
        facts = shape(raw, rule.empty_listing, size)
        if page != 1 or facts is None:
            raise ValueError()
        witness = proof[PROOF]
        run, config, target, config_sha = (proof[key] for key in (
            "request_run", "configuration_sequence", "request_sequence", "configuration_response_sha256"))
        count = 0 if rule.empty_listing == NO_COLUMN else 1
        if (type(config) is not int or type(target) is not int or not 0 < config < target
                or not isinstance(run, str) or not run or not ownership.is_digest(config_sha)
                or not all(ownership.is_digest(proof[field]) for field in ("request_body_sha256", "configuration_body_sha256"))
                or not MOUNT.fullmatch(proof["configuration_navigation"])
                or not MOUNT.fullmatch(proof["mount_generation"]) or not MOUNT.fullmatch(witness["mount"])
                or not ui_empty(witness["ui"])
                or not ownership._matches_fields(proof, {"mode": ownership.RESPONSE_PINNED, "configuration_run": run,
                    "configuration_attempt_id": attempt, "configuration_path": rule.configuration_path, "path": rule.path,
                    "configuration_rows": count, "configuration_match_index": 0 if count else None,
                    "configuration_mount": witness["mount"],
                    "query_pager": {"page": 1, "size": size}, "menu_sha256": spec.source["menu_identity_sha256"],
                    "query_model_sha256": rule.query_model_sha256, "response_column_sha256": rule.response_sha256})
                or not ownership._matches_fields(witness, {**facts, "page": 1, "size": size,
                    "target_sha256": ownership.sha(raw), "configuration_sha256": config_sha})):
            raise ValueError()
        entry = ledger.db.execute("SELECT * FROM attempts WHERE id=?", (attempt,)).fetchone()
        if ((entry["kind"], entry["dataset"], entry["period"], entry["scope"]) != ("collect", spec.id, period, "p0001")
                or entry["outcome"] not in ("pending", "empty")
                or entry["outcome"] == "empty" and (entry["http_status"], entry["business_status"]) != (200, "0")):
            raise ValueError()
        config_ended = None
        for path, number in ((rule.configuration_path, config), (rule.path, target)):
            request, = ledger.db.execute("SELECT * FROM production_requests WHERE attempt_id=? AND path=? "
                "AND (charged!=0 OR outcome!='not_sent' OR http_status IS NOT NULL OR ended_at IS NULL)", (attempt, path))
            if ((request["run"], request["sequence"], request["method"], request["charged"], request["outcome"],
                    request["http_status"], request["reason"]) != (run, number, "POST", 1, "finished", 200, None)
                    or not entry["started_at"] <= request["started_at"] <= request["ended_at"] <= (
                        entry["finished_at"] if entry["finished_at"] is not None else ledger.clock())
                    or config_ended is not None and config_ended > request["started_at"]):
                raise ValueError()
            config_ended = request["ended_at"]
        path = instance / "evidence" / ownership.CONFIGURATION_EVIDENCE / config_sha
        if path.resolve() != path or not path.is_file():
            raise ValueError()
        with path.open("rb") as file:
            config_raw = file.read(ownership.MAX_RESPONSE_BYTES + 1)
        if len(config_raw) > ownership.MAX_RESPONSE_BYTES or ownership.sha(config_raw) != config_sha:
            raise ValueError()
        rows = envelope(config_raw)["data"]
        if (type(rows) is not list or len(rows) != count
                or count and rule.configuration_match({"data": rows}) != 0):
            raise ValueError()
    except (KeyError, OSError, RuntimeError, TypeError, ValueError):
        raise Fault(ownership.PENDING, "site_data", detail={"ownership_reason": "directory_empty_evidence_unverified"}) from None
    return ParsedDirectoryEmpty([], True, pagination={"page": 1, "page_size": size, "reported_total": facts["source_total"],
                                                      "total_basis": facts["basis"]}, semantic_state=facts["reason"])
