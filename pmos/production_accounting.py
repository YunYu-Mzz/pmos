"""Durable business-request facts and retry state for the new-province owner."""
from datetime import datetime
import hashlib
from itertools import chain
import json
import re
import sqlite3
from urllib.parse import urlsplit

from . import platform
from .browser.entry_remount import CANCELLATION_SIGNALS, CANCELLED_BY_NAVIGATION, ENTRY_DRAIN_ABORT
from .browser.observation import EvidenceLog
from .contracts import canonical
from .ledger import OPTION_LIST_EMPTY, OPTION_NOT_LISTED
from .pacing import DAY, wait_seconds
from .province_registry import OPTION_LIST_EMPTY_FAULT

RETRY_MIN_SECONDS = 300
RETRY_MAX_SECONDS = 1800
RETRY_MAX_ATTEMPTS = 24
RETRY_MAX_AGE = 12 * 3600
AUTH_RECOLLECT_CATEGORIES = {
    "observation_business_unauthenticated": "auth",
    "observation_http_401": "auth",
    "observation_http_403": "permission",
    "observation_login_route": "auth",
    "observation_login_form": "auth",
    "production_auth_html": "auth",  # ProductionGate's response contains a login form.
}
NAVIGATION_AUTH_RECOLLECT_REASON = "observation_business_denied"
AUTH_NAVIGATION_STAGES = frozenset(("entry", "open", "prepare", "query", "leaf"))
REQUEST_EVIDENCE_MISMATCH = "review_request_evidence_mismatch"
REQUEST_AFTER_ATTEMPT = "production_request_after_attempt"
UNKNOWN_REQUEST = "observation_unknown_request"
EMPTY_RESPONSE_SHA256 = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
_EMPTY_RESPONSE_DEFAULT_ABORT_REASONS = frozenset({
    "production_initial_default_not_sent", "production_navigation_default_not_sent",
})
_PROTECTION_HTTP = (401, 403, 412, 429)
_PROTECTION_BUSINESS = (*platform.AUTH_STATUS, *platform.PERMISSION_STATUS, *platform.RATE_LIMIT_STATUS, "412")
_PROTECTION_REASONS = (
    *AUTH_RECOLLECT_CATEGORIES, "observation_http_412", "observation_http_429", "observation_rate_limited",
    "observation_business_denied", "observation_captcha", "observation_logout", "production_business_html",
    "observation_left_origin", "observation_new_page_attempted", "observation_route_unknown",
    "sampling_redirect_refused", "sampling_active_service_worker",
)
SCHEMA = """
CREATE TABLE IF NOT EXISTS production_budget(
  singleton INTEGER PRIMARY KEY CHECK(singleton=1), used INTEGER NOT NULL CHECK(used>=0));
INSERT OR IGNORE INTO production_budget VALUES(1,0);
CREATE TABLE IF NOT EXISTS production_requests(
  run TEXT NOT NULL, sequence INTEGER NOT NULL, attempt_id INTEGER,
  started_at REAL NOT NULL, ended_at REAL, charged INTEGER NOT NULL,
  outcome TEXT NOT NULL, method TEXT, path TEXT, http_status INTEGER, reason TEXT,
  PRIMARY KEY(run,sequence));
CREATE INDEX IF NOT EXISTS production_requests_charge ON production_requests(started_at) WHERE charged=1;
CREATE INDEX IF NOT EXISTS production_requests_pending ON production_requests(attempt_id) WHERE outcome='pending';
CREATE INDEX IF NOT EXISTS production_requests_end ON production_requests(ended_at) WHERE charged=1;
CREATE TABLE IF NOT EXISTS production_retry(
  singleton INTEGER PRIMARY KEY CHECK(singleton=1), started_at REAL NOT NULL,
  failures INTEGER NOT NULL, retry_at REAL, reason TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS production_sample_pages(
  identity_key TEXT PRIMARY KEY, path TEXT NOT NULL, sha256 TEXT NOT NULL, state TEXT NOT NULL);
"""
OPTION_LIST_DEFERRALS = """
CREATE TABLE IF NOT EXISTS production_option_list_deferrals(
    attempt_id INTEGER PRIMARY KEY REFERENCES attempts(id), scope TEXT NOT NULL,
    request_run TEXT NOT NULL, request_sequence INTEGER NOT NULL,
    target_path TEXT NOT NULL, response_sha256 TEXT NOT NULL, in_streak INTEGER NOT NULL DEFAULT 1)
"""
OPTION_SCOPE_HOLDS = """
CREATE TABLE IF NOT EXISTS production_option_scope_holds(
    dataset TEXT NOT NULL, scope TEXT NOT NULL, attempt_id INTEGER NOT NULL REFERENCES attempts(id),
    PRIMARY KEY(dataset,scope))
"""


def initialize_accounting(ledger):
    ledger.db.executescript(SCHEMA)


def unsent_target_evidence(db, attempt, target_path, *, window=None, required_target_aborts=(),
                           allowed_protected=()):
    """Return (finished navigation, aborted target), or None if absence cannot be proved."""
    navigation = target_aborted = 0
    missing = list(required_target_aborts)
    protected = {(run, sequence, http_status, reason) for run, sequence, http_status, reason in allowed_protected}
    run = None
    for row in db.execute("SELECT * FROM production_requests WHERE attempt_id=?", (attempt,)):
        run = row["run"] if run is None else run
        if (not run or row["run"] != run or not row["method"] or not (row["path"] or "").startswith("/")
                or row["ended_at"] is None or row["ended_at"] < row["started_at"]):
            return None
        if window and not window[0] <= row["started_at"] <= row["ended_at"] <= window[1]:
            return None
        if (row["outcome"], row["charged"], row["http_status"]) == ("not_sent", 0, None):
            if row["path"] == target_path:
                target_aborted += 1
                missing = [abort for abort in missing if not all(row[key] == value for key, value in abort.items())]
            continue
        if ((row["run"], row["sequence"], row["http_status"], row["reason"]) in protected
                and row["outcome"] == "stopped" and row["charged"] == 1):
            navigation += 1
            continue
        # The leaf can issue a default query before the explicit query is
        # bound. Any sent request on the target path still counts as a send.
        if (row["outcome"] != "finished" or row["charged"] != 1 or row["path"] == target_path
                or row["reason"] is not None or row["http_status"] is None or not 100 <= row["http_status"] < 400):
            return None
        navigation += 1
    return (navigation, target_aborted) if not missing else None


def completed_option_list(db, attempt, path, run, sequence):
    return db.execute(
        "SELECT * FROM production_requests WHERE run=? AND sequence=? AND attempt_id=? AND path=? "
        "AND method='POST' AND charged=1 AND outcome='finished' AND http_status=200 AND reason IS NULL AND ended_at>=started_at",
        (run, sequence, attempt, path)).fetchone()


def settled_empty_option_list(db, wire, dataset, period, target_path, digest):
    """An empty source must be the attempt that received the dated list itself."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='production_option_list_deferrals'").fetchone():
        return False
    return db.execute(
        "SELECT 1 FROM production_option_list_deferrals d JOIN attempts a ON a.id=d.attempt_id "
        "WHERE a.id=? AND a.dataset=? AND a.period=? AND a.kind='collect' AND a.outcome='not_sent' AND a.reason=? "
        "AND a.started_at<=? AND a.finished_at>=? "
        "AND d.request_run=? AND d.request_sequence=? AND d.target_path=? AND d.response_sha256=?",
        (wire["attempt_id"], dataset, period, OPTION_LIST_EMPTY_FAULT, wire["started_at"], wire["ended_at"],
         wire["run"], wire["sequence"], target_path, digest)).fetchone() is not None


def _unique_json_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("option_list_duplicate_json_key")
    return fields


def _option_list_rows(payload, *, strict=False):
    try:
        body = json.loads(payload, object_pairs_hook=_unique_json_fields if strict else None)
    except (ValueError, RecursionError):
        return None
    if (not isinstance(body, dict) or type(body.get("status")) not in (int, float)
            or (strict and type(body["status"]) is not int) or body["status"] != 0 or not isinstance(body.get("data"), list)):
        return None
    return body["data"]


def _option_values(rows, field):
    values = [row.get(field) if isinstance(row, dict) else None for row in rows]
    if all(isinstance(value, str) and value for value in values) and len(values) == len(set(values)):
        return values
    return None


def option_list_values(payload, field, *, allow_empty=False, strict=False):
    rows = _option_list_rows(payload, strict=strict)
    return _option_values(rows, field) if rows or (allow_empty and rows == []) else None


def option_list_reason(payload, config):
    rows = _option_list_rows(payload)
    if rows == []:
        return OPTION_LIST_EMPTY
    if rows and "value" in config:
        values = _option_values(rows, config["field"])
        if values is not None and config["value"] not in values:
            return OPTION_NOT_LISTED
    return None


def scoped_option_binding(request, period, scope, *, multi=False, template=None):
    """Check that preparation and the actual target matcher bind the same choice."""
    matcher = request.get("match_request_body")
    if (not scope or not isinstance(matcher, dict)
            or any(not isinstance(value, str) or not value.strip() or matcher.get(key) != value
                   for key, value in scope.items())):
        return None
    if len(scope) == 1:
        choice = {"prepareOptionValue": next(iter(scope.values()))}
    elif multi:
        template_matcher = (template or {}).get("match_request_body", {})
        if (not isinstance(template_matcher, dict)
                or any(not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]*", key)
                       or template_matcher.get(key) != "{scope[" + key + "]}" for key in scope)):
            return None
        choice = {"prepareChannelScope": scope}
    else:
        return None
    bindings = [step["args"] for step in request.get("prepare", []) if isinstance(step.get("args"), dict)
                and all(step["args"].get(key) == value for key, value in choice.items())
                and (len(scope) == 1 or (step.get("script") and "unless" not in step
                                         and "wait" not in step and "sleep" not in step))]
    return bindings[0] if len(bindings) == 1 and bindings[0].get("preparePeriod") == period else None


def dated_option_list(binding, target_path, period):
    path, field = binding.get("dateOptionListPath"), binding.get("dateOptionValueField")
    if (isinstance(path, str) and path.startswith("/") and urlsplit(path).path == path
            and path != target_path and isinstance(field, str) and re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]*", field)):
        return {"path": path, "period": period, "field": field,
                **({"value": binding["prepareOptionValue"]} if "prepareOptionValue" in binding else {})}
    return None


def _request_events(instance, *, start=0):
    path = instance / "evidence/production_requests.jsonl"
    if path.resolve() != path or not path.is_file():
        raise ValueError(REQUEST_EVIDENCE_MISMATCH)
    try:
        with path.open(encoding="utf-8") as stream:
            stream.seek(start)
            for number, line in enumerate(stream, 1):
                event = json.loads(line)
                if not isinstance(event, dict):
                    raise ValueError(REQUEST_EVIDENCE_MISMATCH)
                yield number, event
    except (UnicodeError, json.JSONDecodeError):
        raise ValueError(REQUEST_EVIDENCE_MISMATCH) from None


def _option_request_pair(config):
    return [
        {"event": "business_request", "method": "POST", "path": config["path"]},
        {"event": "business_response", "http_status": 200, "outcome": "finished", "headers_received": True,
         "finish_confirmed": True, "response_complete": True, "reason": None, "failure": None},
    ]


def option_list_source_fields(config, digest, *, empty=False):
    return {"path": config["path"], "request_period": config["period"], "option_value_field": config["field"],
            "response_sha256": digest, **({"option_list_empty": True} if empty else {}),
            **({"option_list_binding_sha256": config["binding_sha256"]} if "binding_sha256" in config else {})}


def option_list_source_reference(wire):
    return {"source_attempt_id": wire["attempt_id"], "source_run": wire["run"], "source_sequence": wire["sequence"]}


def witnessed_option_list_source(instance, wire, config, digest, *, start=0, reused_by=None, empty=False,
                                 target_path=None, expected_mount=None, stage=None):
    """Prove the source and, for a deferral, its reuse in the same mounted report."""
    multi = "bindings" in config or "binding_sha256" in config
    reading = _request_events(instance, start=start)
    if multi and "binding_sha256" not in config:
        # Review reads the actual variant from the admitted wire entry and
        # runs the same proof check as collection on the rest of the stream.
        for number, entry in reading:
            if entry.get("run") == wire["run"] and entry.get("sequence") == wire["sequence"]:
                if entry.get("event") not in ("business_request", "business_response", "business_aborted", "production_option_list_source"):
                    continue
                if entry.get("event") != "business_request":
                    return False
                break
        else:
            return False
        binding, stage = entry.get("option_list_binding_sha256"), entry.get("navigation_stage")
        if (not isinstance(binding, str) or binding not in config["bindings"]
                or (stage is not None and not (stage == "leaf" and config["accept_leaf"]))):
            return False
        config = {**config, "binding_sha256": binding}
        reading = chain(((number, entry),), reading)
    pair = _option_request_pair(config)
    pair[0]["option_list_period"] = config["period"]
    if multi:
        pair[0]["option_list_binding_sha256"] = config["binding_sha256"]
    leaf = multi and stage == "leaf"
    if multi:
        pair[1]["business_status"] = "0"
    proof = option_list_source_fields(config, digest, empty=empty)
    pair.append({"event": "production_option_list_source", **proof,
                 **({"option_list_source_stage": stage} if multi else {})})
    expected = {"business_request", "business_response", "business_aborted", "production_option_list_source"}
    mount = None
    reused = False
    for _, entry in reading:
        owner, event = entry.get("official_attempt_id"), entry.get("event")
        seq = entry.get("sequence")
        if multi and entry.get("run") == wire["run"]:
            before_promotion = leaf and 0 < len(pair) < 3
            before_reuse = reused_by is not None and not reused
            if event == "production_navigation_intent" and (
                    (before_promotion and owner == wire["attempt_id"])
                    or (not pair and before_reuse and type(owner) is int and wire["attempt_id"] <= owner <= reused_by)):
                return False
            if (event in ("business_request", "business_aborted") and entry.get("path") == config["path"]
                    and type(seq) is int and seq > wire["sequence"] and (before_promotion or before_reuse)):
                return False
        if type(owner) is int and owner == reused_by:
            if ((empty or multi) and (event == "production_navigation_intent"
                    or event == "business_request" and entry.get("path") in (config["path"], target_path))):
                return False
            if event == "production_option_list_reused" and (not multi or entry.get("path") == config["path"]):
                fields = {**proof, **option_list_source_reference(wire), "run": wire["run"]}
                if (pair or reused or entry.get("navigation_stage") is not None
                        or (entry.get("mount_generation"), entry.get("menu_sha256")) != mount
                        or any(entry.get(key) != value for key, value in fields.items())):
                    return False
                reused = True
        if (event not in expected or entry.get("run") != wire["run"] or type(seq) is not int or seq != wire["sequence"]):
            continue
        wanted_stage = "leaf" if leaf and event in ("business_request", "business_response") else None
        if (not pair or type(owner) is not int or owner != wire["attempt_id"] or entry.get("navigation_stage") != wanted_stage
                or any(entry.get(key) != value for key, value in pair.pop(0).items())):
            return False
        if leaf and event == "business_request":
            if entry.get("mount_generation") is not None or entry.get("menu_sha256") is not None:
                return False
            continue  # A leaf request has no mount until the later source event.
        if event in ("business_request", "production_option_list_source"):
            identity = entry.get("mount_generation"), entry.get("menu_sha256")
            if mount is None:
                if not all(isinstance(value, str) and re.fullmatch(r"[a-f0-9]{%d}" % length, value)
                           for value, length in zip(identity, (32, 64))):
                    return False
                mount = identity
            elif mount != identity:
                return False
    return not pair and (reused_by is None or reused) and (expected_mount is None or mount == expected_mount)


def witnessed_option_list(instance, wire, config, target_path, digest, *, earlier=(), start=None, legacy_empty=False):
    """Match the journal to the charged preparation requests and the chosen body."""
    sequence = wire["sequence"]
    pair = _option_request_pair(config)
    proof = {"event": "production_option_list_evidence", "path": config["path"], "request_period": config["period"],
             "response_sha256": digest}
    if "field" in config:
        proof["option_value_field"] = config["field"]
    waiting = {seq: pair.copy() for seq in (*earlier, sequence)}
    waiting[sequence].append(proof)
    chosen_is_dated = False
    for _, record in _request_events(instance, start=start or 0):
        owner, action, seq = record.get("official_attempt_id"), record.get("event"), record.get("sequence")
        if owner == wire["attempt_id"] and action == "business_request" and record.get("path") == target_path:
            return False
        if record.get("run") != wire["run"] or type(seq) is not int or seq not in waiting:
            continue
        if action not in ("business_request", "business_response", "business_aborted", proof["event"]):
            continue
        if action == proof["event"] and seq != sequence:
            continue
        expected = waiting[seq]
        if (not expected or type(owner) is not int or owner != wire["attempt_id"] or record.get("navigation_stage") is not None
                or any(record.get(field) != value for field, value in expected.pop(0).items())):
            return False
        if action == "business_request":
            if "option_list_period" in record:
                if record["option_list_period"] != config["period"]:
                    return False
                if seq == sequence:
                    chosen_is_dated = True
            elif start is not None:
                return False
    if legacy_empty and not chosen_is_dated and waiting[sequence] == [proof]:
        waiting[sequence].clear()  # GATE-20 stored the SHA only in the receipt.
    return not any(waiting.values())


def review_unsent_evidence(db, instance, attempt, target_path):
    """Cross-check all wire facts with the journal before releasing a failed identity."""
    def protection(record, *, business=True):
        return (record.get("http_status") in _PROTECTION_HTTP or record.get("reason") in _PROTECTION_REASONS
                or business and record.get("business_status") in _PROTECTION_BUSINESS)

    attempt_id = attempt["id"]
    counts = unsent_target_evidence(db, attempt_id, target_path,
                                    window=(attempt["started_at"], attempt["finished_at"]))
    if counts is None or protection(dict(attempt)):
        raise ValueError(REQUEST_EVIDENCE_MISMATCH)
    rows, expected = {}, {}
    for row in db.execute("SELECT * FROM production_requests WHERE attempt_id=?", (attempt_id,)):
        key = row["run"], row["sequence"]
        if row["charged"] and row["http_status"] != 200:
            raise ValueError(REQUEST_EVIDENCE_MISMATCH)
        rows[key] = row
        expected[key] = ["business_request", "business_response"] if row["charged"] else ["business_aborted"]

    run = next(iter(rows))[0] if rows else None
    witnessed = False
    for _, event in _request_events(instance):
        owner, action = event.get("official_attempt_id"), event.get("event")
        belongs = type(owner) is int and owner == attempt_id
        event_run, sequence = event.get("run"), event.get("sequence")
        if belongs:
            if (not isinstance(event_run, str) or not event_run or (run is not None and event_run != run)
                    or (action == "observation_stopped" and event.get("needs_review") is not False)
                    or action == "untracked_business_response"
                    or protection(event, business=event.get("category") != "background")):
                raise ValueError(REQUEST_EVIDENCE_MISMATCH)
            run, witnessed = event_run, True
        if action not in ("business_request", "business_response", "business_aborted"):
            continue
        key = (event_run, sequence) if isinstance(event_run, str) and type(sequence) is int else None
        row = rows.get(key)
        if row is None and not belongs:
            continue
        if row is None or not belongs or not expected[key] or expected[key].pop(0) != action:
            raise ValueError(REQUEST_EVIDENCE_MISMATCH)
        if action == "business_response":
            if ((event.get("outcome"), event.get("http_status"), event.get("reason")) != ("finished", 200, None)
                    or event.get("failure") is not None
                    or any(event.get(flag) is not True for flag in ("headers_received", "finish_confirmed", "response_complete"))):
                raise ValueError(REQUEST_EVIDENCE_MISMATCH)
        elif (event.get("path"), event.get("method")) != (row["path"], row["method"]):
            raise ValueError(REQUEST_EVIDENCE_MISMATCH)
        elif action == "business_aborted" and (event.get("outcome"), event.get("http_status"), event.get("reason")) != (
                "not_sent", None, row["reason"]):
            raise ValueError(REQUEST_EVIDENCE_MISMATCH)
    if not witnessed or any(expected.values()):
        raise ValueError(REQUEST_EVIDENCE_MISMATCH)
    return counts


def review_empty_response_evidence(db, instance, attempt, target_path):
    """Prove one registered target answered HTTP 200 with a complete empty body."""
    target_path = urlsplit(target_path).path
    attempt_id, reason = attempt["id"], attempt["reason"]
    rows = db.execute("SELECT * FROM production_requests WHERE attempt_id=? ORDER BY sequence", (attempt_id,)).fetchall()
    targets = [row for row in rows if row["path"] == target_path and row["charged"] == 1]
    if len(targets) != 1:
        raise ValueError(REQUEST_EVIDENCE_MISMATCH)
    target = targets[0]
    if ((target["outcome"], target["charged"], target["http_status"], target["reason"])
            != ("stopped", 1, 200, reason)):
        raise ValueError(REQUEST_EVIDENCE_MISMATCH)
    run = target["run"]
    if not isinstance(run, str) or not run:
        raise ValueError(REQUEST_EVIDENCE_MISMATCH)

    expected = {}
    rows_by_key = {}
    target_key = (run, target["sequence"])
    for row in rows:
        started, ended = row["started_at"], row["ended_at"]
        if (row["run"] != run or not row["method"] or not isinstance(row["path"], str)
                or not row["path"].startswith("/")
                or type(started) not in (int, float) or isinstance(started, bool)
                or type(ended) not in (int, float) or isinstance(ended, bool)
                or not attempt["started_at"] <= started <= ended <= attempt["finished_at"]):
            raise ValueError(REQUEST_EVIDENCE_MISMATCH)
        key = (row["run"], row["sequence"])
        if key in rows_by_key:
            raise ValueError(REQUEST_EVIDENCE_MISMATCH)
        rows_by_key[key] = row
        if row is target:
            expected[key] = ["business_request", "business_response"]
        elif row["path"] == target_path:
            if ((row["outcome"], row["charged"], row["http_status"]) != ("not_sent", 0, None)
                    or row["reason"] not in _EMPTY_RESPONSE_DEFAULT_ABORT_REASONS
                    or row["sequence"] >= target["sequence"]):
                raise ValueError(REQUEST_EVIDENCE_MISMATCH)
            expected[key] = ["business_aborted"]
        elif (row["outcome"], row["charged"], row["http_status"], row["reason"]) == ("finished", 1, 200, None):
            expected[key] = ["business_request", "business_response"]
        elif (row["outcome"], row["charged"], row["http_status"]) == ("not_sent", 0, None):
            expected[key] = ["business_aborted"]
        else:
            raise ValueError(REQUEST_EVIDENCE_MISMATCH)

    def protected(record):
        return (record.get("http_status") in _PROTECTION_HTTP
                or str(record.get("business_status")) in _PROTECTION_BUSINESS
                or any(record.get(field) in _PROTECTION_REASONS for field in ("reason", "stop_reason")))

    target_request = target_response = period_match = None
    target_request_line = target_response_line = period_match_line = None
    owned = False
    for line, event in _request_events(instance):
        owner, action = event.get("official_attempt_id"), event.get("event")
        belongs = type(owner) is int and owner == attempt_id
        event_run, sequence = event.get("run"), event.get("sequence")
        key = (event_run, sequence) if isinstance(event_run, str) and type(sequence) is int else None
        if belongs:
            owned = True
            if (event.get("run") != run or protected(event)
                    or event.get("dataset", attempt["dataset"]) != attempt["dataset"]
                    or event.get("needs_review") is True or action == "untracked_business_response"):
                raise ValueError(REQUEST_EVIDENCE_MISMATCH)
            if action in ("business_request", "business_response", "business_aborted"):
                row = rows_by_key.get(key)
                if row is None or not expected.get(key) or expected[key].pop(0) != action:
                    raise ValueError(REQUEST_EVIDENCE_MISMATCH)
                if action != "business_response" and (event.get("method"), event.get("path")) != (row["method"], row["path"]):
                    raise ValueError(REQUEST_EVIDENCE_MISMATCH)
                if action == "business_aborted":
                    if ((event.get("outcome"), event.get("http_status"), event.get("reason")) != ("not_sent", None, row["reason"])
                            or row["path"] == target_path and target_request is not None):
                        raise ValueError(REQUEST_EVIDENCE_MISMATCH)
                elif action == "business_response":
                    if (event.get("outcome"), event.get("http_status"), event.get("reason")) != (
                            row["outcome"], row["http_status"], row["reason"]):
                        raise ValueError(REQUEST_EVIDENCE_MISMATCH)
                    if (event.get("failure") is not None
                            or any(event.get(flag) is not True for flag in
                                   ("headers_received", "finish_confirmed", "response_complete"))):
                        raise ValueError(REQUEST_EVIDENCE_MISMATCH)
                    if key == target_key:
                        shape = event.get("data_shape")
                        if (type(shape) is not dict or set(shape) != {"type", "bytes"}
                                or shape.get("type") != "binary" or type(shape.get("bytes")) is not int
                                or shape["bytes"] != 0 or event.get("business_status") is not None):
                            raise ValueError(REQUEST_EVIDENCE_MISMATCH)
                        if target_response is not None:
                            raise ValueError(REQUEST_EVIDENCE_MISMATCH)
                        target_response, target_response_line = event, line
                    elif event.get("outcome") != "finished" or event.get("reason") is not None:
                        raise ValueError(REQUEST_EVIDENCE_MISMATCH)
                elif key == target_key:
                    if target_request is not None:
                        raise ValueError(REQUEST_EVIDENCE_MISMATCH)
                    target_request, target_request_line = event, line
            elif action == "component_period_matched":
                if (period_match is not None or key != target_key
                        or event.get("source_sha256") != EMPTY_RESPONSE_SHA256):
                    raise ValueError(REQUEST_EVIDENCE_MISMATCH)
                period_match, period_match_line = event, line
        elif action in ("business_request", "business_response", "business_aborted") and key in expected:
            raise ValueError(REQUEST_EVIDENCE_MISMATCH)
    if (not owned or any(expected.values()) or target_request is None or target_response is None
            or period_match is None or not target_request_line < target_response_line < period_match_line):
        raise ValueError(REQUEST_EVIDENCE_MISMATCH)
    return {"path": target_path, "bytes": 0, "source_sha256": EMPTY_RESPONSE_SHA256,
            "run": run, "sequence": target["sequence"], "request_line": target_request_line,
            "response_line": target_response_line, "period_match_line": period_match_line}


def review_entry_guard_evidence(db, instance, attempt, target_path):
    """Verify the old hard stop for an entry guard failure with zero business activity."""
    attempt_id, reason = attempt["id"], attempt["reason"]
    target_path = urlsplit(target_path).path
    count, = db.execute("SELECT COUNT(*) FROM production_requests WHERE attempt_id=?", (attempt_id,)).fetchone()
    if count != 0:
        raise ValueError("review_entry_guard_requests_present")
    if attempt["http_status"] is not None or attempt["business_status"] is not None:
        raise ValueError("review_entry_guard_attempt_has_status")

    stop = failure = run = None
    events = 0
    digest = hashlib.sha256()
    for line, record in _request_events(instance):
        owner = record.get("official_attempt_id")
        if owner not in (attempt_id, str(attempt_id)):
            continue
        action, event_run = record.get("event"), record.get("run")
        if (type(owner) is not int or not isinstance(action, str) or not isinstance(event_run, str) or not event_run
                or (run is not None and event_run != run)
                or record.get("dataset", attempt["dataset"]) != attempt["dataset"]):
            raise ValueError(REQUEST_EVIDENCE_MISMATCH)
        run = event_run
        if (record.get("http_status") in _PROTECTION_HTTP
                or str(record.get("business_status")) in _PROTECTION_BUSINESS
                or any(record.get(field) in _PROTECTION_REASONS for field in ("reason", "stop_reason"))):
            raise ValueError("review_entry_guard_site_protection")
        if (record.get("path") == target_path or action in ("production_target_selected", "production_directory_target_selected",
                "production_directory_request_bound", "production_explicit_click", "component_period_matched")):
            raise ValueError("review_entry_guard_target_request")
        if (record.get("category") == "business" or action in ("business_request", "business_response", "business_aborted",
                "untracked_business_response", "production_navigation_response")):
            raise ValueError("review_entry_guard_business_request")
        if action in ("request", "response") and record.get("category") not in ("static", "auth", "background", "telemetry"):
            raise ValueError("review_entry_guard_route_unknown")
        if action == "observation_stopped":
            if (stop is not None or record.get("reason") != reason or record.get("source") != "browser_guard"
                    or record.get("needs_review") is not True):
                raise ValueError("review_entry_guard_stop_mismatch")
            stop = line, record
        elif action == reason:
            if (failure is not None or record.get("stop_reason") is not None or record.get("stop_sequence") is not None
                    or not isinstance(record.get("request_id"), str) or not record["request_id"]):
                raise ValueError("review_entry_guard_stop_mismatch")
            if (record.get("guard_phase"), record.get("cdp_method")) != ("allow", "Fetch.continueRequest"):
                raise ValueError("review_entry_guard_method_mismatch")
            if record.get("error_category") not in (None, "invalid_interception_id", "other"):
                raise ValueError("review_entry_guard_error_category")
            failure = line, record
        elif record.get("needs_review") is True:
            raise ValueError("review_entry_guard_stop_mismatch")
        events += 1
        try:
            digest.update(canonical(record) + b"\n")
        except (UnicodeError, ValueError, RecursionError):
            raise ValueError(REQUEST_EVIDENCE_MISMATCH) from None

    if stop is None or failure is None:
        raise ValueError("review_entry_guard_stop_mismatch")
    stop_line, stopped = stop
    failure_line, failed = failure
    if any(record.get("navigation_stage", record.get("stage")) != "entry" or record.get("stage", "entry") != "entry"
           for record in (stopped, failed)):
        raise ValueError("review_entry_guard_stage_mismatch")
    try:
        stop_time, failure_time = _event_time(stopped), _event_time(failed)
    except ValueError:
        raise ValueError(REQUEST_EVIDENCE_MISMATCH) from None
    if not (stop_line < failure_line and attempt["started_at"] - 1 <= stop_time <= failure_time <= attempt["finished_at"] + 1):
        raise ValueError("review_entry_guard_stop_mismatch")
    return {"production_request_rows": count, "run": run, "navigation_stage": "entry", "guard_phase": failed["guard_phase"],
            "cdp_method": failed["cdp_method"],
            "error_category": failed.get("error_category"), "stop_line": stop_line, "stop_at": stopped["at"],
            "failure_line": failure_line, "failure_at": failed["at"], "attempt_event_count": events,
            "attempt_events_sha256": digest.hexdigest()}


def review_entry_reload_evidence(db, instance, attempt, target_paths):
    """One charged auxiliary request, with a complete journal cross-check."""
    attempt_id = attempt["id"]
    rows = {(row["run"], row["sequence"]): row for row in
            db.execute("SELECT * FROM production_requests WHERE attempt_id=?", (attempt_id,))}
    charged = [row for row in rows.values() if row["charged"] == 1]
    if len(charged) != 1:
        raise ValueError(REQUEST_EVIDENCE_MISMATCH)
    request = charged[0]
    run, sequence = request["run"], request["sequence"]
    cancelled = attempt["reason"] == CANCELLED_BY_NAVIGATION
    expected = CANCELLED_BY_NAVIGATION if cancelled else "unknown"
    if (not run or request["path"] in target_paths or request["outcome"] != expected
            or request["reason"] != attempt["reason"] or (request["http_status"] is not None and
                (not cancelled or not 200 <= request["http_status"] < 300))):
        raise ValueError(REQUEST_EVIDENCE_MISMATCH)
    for row in rows.values():
        if (row["run"] != run or not row["method"] or not (row["path"] or "").startswith("/")
                or row["ended_at"] is None or not attempt["started_at"] <= row["started_at"] <= row["ended_at"] <= attempt["finished_at"]
                or row is not request and (row["outcome"], row["charged"], row["http_status"]) != ("not_sent", 0, None)):
            raise ValueError(REQUEST_EVIDENCE_MISMATCH)

    expected_events = {key: ["business_request", "business_response"] if row is request else ["business_aborted"]
                       for key, row in rows.items()}
    intents, commits = [], []
    start = end = stopped = None
    digest = hashlib.sha256()
    for line, event in _request_events(instance):
        owner, action = event.get("official_attempt_id"), event.get("event")
        event_run, event_sequence = event.get("run"), event.get("sequence")
        key = (event_run, event_sequence) if isinstance(event_run, str) and type(event_sequence) is int else None
        wire = action in ("business_request", "business_response", "business_aborted")
        if owner not in (attempt_id, str(attempt_id)):
            if wire and key in rows:
                raise ValueError(REQUEST_EVIDENCE_MISMATCH)
            continue
        if (type(owner) is not int or event_run != run or not isinstance(action, str)
                or event.get("dataset", attempt["dataset"]) != attempt["dataset"]
                or event.get("http_status") in _PROTECTION_HTTP or str(event.get("business_status")) in _PROTECTION_BUSINESS
                or any(event.get(field) in _PROTECTION_REASONS for field in ("reason", "stop_reason"))
                or action == "untracked_business_response"):
            raise ValueError(REQUEST_EVIDENCE_MISMATCH)
        moment = _event_time(event)
        if not attempt["started_at"] - 1 <= moment <= attempt["finished_at"] + 1:
            raise ValueError(REQUEST_EVIDENCE_MISMATCH)
        digest.update(canonical(event) + b"\n")
        if action == "observation_stopped":
            if (event.get("reason") == attempt["reason"] and event.get("needs_review") is (not cancelled)
                    and stopped is None):
                stopped = line
            elif event.get("needs_review") is not False or event.get("reason") != "sampling_browser_guard_request_gone":
                raise ValueError(REQUEST_EVIDENCE_MISMATCH)
        if action == "production_navigation_intent" and event.get("navigation_stage") == "entry":
            intents.append((line, moment, event.get("navigation_id")))
        if action == "production_entry_navigation_committed" and event.get("navigation_stage") == "entry":
            commits.append((line, moment, event.get("navigation_id")))
        if not wire:
            continue
        row = rows.get(key)
        if row is None or not expected_events[key] or expected_events[key].pop(0) != action:
            raise ValueError(REQUEST_EVIDENCE_MISMATCH)
        if action != "business_response" and (event.get("method"), event.get("path")) != (row["method"], row["path"]):
            raise ValueError(REQUEST_EVIDENCE_MISMATCH)
        if action != "business_request" and (event.get("outcome"), event.get("http_status"), event.get("reason")) != (
                row["outcome"], row["http_status"], row["reason"]):
            raise ValueError(REQUEST_EVIDENCE_MISMATCH)
        if action == "business_request":
            start = line, moment
        elif action == "business_response":
            if event.get("response_complete") is not False:
                raise ValueError(REQUEST_EVIDENCE_MISMATCH)
            end = line, moment, event.get("navigation_cancellation")

    if (start is None or end is None or stopped is None or any(expected_events.values())
            or not start[0] < stopped or not start[1] <= end[1]):
        raise ValueError(REQUEST_EVIDENCE_MISMATCH)
    if cancelled:
        proof = end[2]
        if (not isinstance(proof, dict) or proof.get("target") is not False or proof.get("signal") not in CANCELLATION_SIGNALS
                or not isinstance(nav := proof.get("navigation_id"), str) or not re.fullmatch(r"[a-f0-9]{32}", nav)):
            raise ValueError(REQUEST_EVIDENCE_MISMATCH)
        windows = [(i, c) for i in intents for c in commits if i[2] == c[2] == nav and i[0] < c[0]]
        if (len(windows) != 1 or not start[0] < windows[0][1][0] < end[0] < stopped
                or not start[1] <= windows[0][1][1] <= end[1]):
            raise ValueError(REQUEST_EVIDENCE_MISMATCH)
        intent_line, commit_line = windows[0][0][0], windows[0][1][0]
        proof = {"entry_intent_line": intent_line, "entry_commit_line": commit_line, "signal": proof["signal"]}
    else:
        after_request = [line for line, moment, _ in intents if start[0] < line < stopped < end[0]
                         and start[1] < moment <= end[1] and request["started_at"] <= moment + .001]
        if len(after_request) != 1 or end[2] is not None:
            raise ValueError(REQUEST_EVIDENCE_MISMATCH)
        proof = {"entry_intent_line": after_request[0]}
    return {**proof, "run": run, "sequence": sequence, "path": request["path"], "outcome": expected,
            "request_rows": len(rows), "target_sent": 0, "charged": 1, "request_line": start[0], "terminal_line": end[0],
            "attempt_events_sha256": digest.hexdigest()}


def _event_time(event):
    value = event.get("at")
    if isinstance(value, str):
        moment = datetime.fromisoformat(value)
        if moment.tzinfo is not None:
            return moment.timestamp()
    raise ValueError(REQUEST_EVIDENCE_MISMATCH)


def _auth_stop(event, reason):
    return (event.get("event") == "observation_stopped" and event.get("needs_review") is True
            and event.get("reason") == reason and event.get("navigation_stage") is None)


def auth_block_attempt(instance, block):
    """Find the exact stop behind an auth block, including before blocks carried a request key."""
    if not isinstance(block, dict) or not isinstance(block.get("reason"), str):
        return None
    reason = block["reason"]
    category = AUTH_RECOLLECT_CATEGORIES.get(reason, "permission" if reason == NAVIGATION_AUTH_RECOLLECT_REASON else None)
    if (category is None or block.get("category") != category or block.get("keepalive_allowed") is not False):
        return None
    if "attempt" in block:
        attempt = block["attempt"]
        return attempt if type(attempt) is int and 0 < attempt < 2**63 else None
    at = _event_time(block)
    matches = [event.get("official_attempt_id") for _, event in _request_events(instance)
               if ((_auth_stop(event, reason) if reason in AUTH_RECOLLECT_CATEGORIES else
                    event.get("event") == "observation_stopped" and event.get("needs_review") is True
                    and event.get("reason") == reason)
                   and 0 <= _event_time(event) - at < 2)]
    return matches[0] if len(matches) == 1 and type(matches[0]) is int and 0 < matches[0] < 2**63 else None


def auth_target_evidence(db, instance, attempt, request):
    """Pair the charged, explicit target and its auth stop with the request journal."""
    reason = attempt["reason"]
    served = db.execute("SELECT * FROM production_requests WHERE attempt_id=?", (attempt["id"],)).fetchall()
    targets = [row for row in served if row["path"] == request["path"] and row["charged"] == 1]
    if len(targets) != 1:
        raise ValueError(REQUEST_EVIDENCE_MISMATCH)
    target, = targets
    page_login = reason in ("observation_login_route", "observation_login_form")
    terminal = (target["outcome"], target["reason"])
    if (target["method"] != request["method"].upper() or not target["run"]
            or not (terminal == ("stopped", reason) or page_login and terminal == ("finished", None))):
        raise ValueError(REQUEST_EVIDENCE_MISMATCH)
    for row in served:
        if (row["run"] != target["run"] or row["ended_at"] is None
                or not attempt["started_at"] <= row["started_at"] <= row["ended_at"] <= attempt["finished_at"]):
            raise ValueError(REQUEST_EVIDENCE_MISMATCH)
        if row is not target:
            if (row["outcome"], row["charged"], row["http_status"]) == ("not_sent", 0, None):
                continue
            if ((row["outcome"], row["charged"], row["reason"]) != ("finished", 1, None)
                    or row["http_status"] is None or not 100 <= row["http_status"] < 400
                    or row["ended_at"] > target["started_at"]):
                raise ValueError(REQUEST_EVIDENCE_MISMATCH)

    key = target["run"], target["sequence"]
    pair, stops = {}, []
    for line, event in _request_events(instance):
        owner = event.get("official_attempt_id")
        action = event.get("event")
        if owner == attempt["id"] and action == "observation_stopped" and event.get("needs_review") is True:
            stops.append((line, event))
        if ((event.get("run"), event.get("sequence")) == key
                and action in ("business_request", "business_response", "business_aborted")):
            if owner != attempt["id"] or action in pair:
                raise ValueError(REQUEST_EVIDENCE_MISMATCH)
            pair[action] = line, event
    if set(pair) != {"business_request", "business_response"} or len(stops) != 1:
        raise ValueError(REQUEST_EVIDENCE_MISMATCH)
    sent_line, sent = pair["business_request"]
    end_line, response = pair["business_response"]
    (stop_line, stop), = stops
    http, business = response.get("http_status"), response.get("business_status")
    if (not _auth_stop(stop, reason) or stop.get("run") != target["run"]
            or (sent.get("method"), sent.get("path")) != (target["method"], target["path"])
            or sent.get("navigation_stage") is not None or response.get("navigation_stage") is not None
            or (response.get("outcome"), response.get("reason"), http) != (*terminal, target["http_status"])
            or any(response.get(flag) is not True for flag in ("headers_received", "finish_confirmed", "response_complete"))
            or response.get("stage") != "classify" or response.get("failure") is not None
            or not isinstance(response.get("response_ended"), (int, float))
            or isinstance(response.get("response_ended"), bool)
            or type(http) is not int or business is not None and not isinstance(business, str)
            or attempt["http_status"] not in (None, http) or attempt["business_status"] not in (None, business)):
        raise ValueError(REQUEST_EVIDENCE_MISMATCH)

    source = stop.get("source")
    if terminal[0] == "stopped":
        ordered = (sent_line < stop_line < end_line and _event_time(sent) <= _event_time(stop) <= _event_time(response)
                   and response.get("source") == source)
    else:
        ordered = (source == "page_guard" and sent_line < end_line < stop_line
                   and _event_time(sent) <= _event_time(response) <= _event_time(stop))
    if (not ordered or not target["started_at"] - 1 <= _event_time(stop) <= attempt["finished_at"] + 1
            or not (source == "request_handler" or page_login and source == "page_guard")):
        raise ValueError(REQUEST_EVIDENCE_MISMATCH)

    if reason.startswith("observation_http_"):
        auth = (http == int(reason.rsplit("_", 1)[1])
                and business in {None, *platform.AUTH_STATUS, *platform.SUCCESS_STATUS, *platform.PERMISSION_STATUS})
    elif reason == "observation_business_unauthenticated":
        auth = http == 200 and business in {None, *platform.AUTH_STATUS}
    else:
        auth = 200 <= http < 400 and business in {None, *platform.AUTH_STATUS, *platform.SUCCESS_STATUS}
    if not auth:
        raise ValueError(REQUEST_EVIDENCE_MISMATCH)
    return {**dict(target), "business_status": business, "request_line": sent_line,
            "response_line": end_line, "stop_line": stop_line, "stop_at": stop["at"]}


def navigation_auth_target_evidence(db, instance, attempt, target_path, *, allowed_paths=()):
    """Prove a registered navigation request returned business 401 before the target.

    A page guard can close the gate before Chromium publishes the response. The
    durable ledger therefore identifies the denied navigation, while the event
    journal proves the request, stop and late response as one attempt.
    """
    if (attempt["outcome"], attempt["reason"]) != ("failed", NAVIGATION_AUTH_RECOLLECT_REASON):
        raise ValueError("review_navigation_auth_attempt_shape")
    if (attempt["http_status"], attempt["business_status"]) not in ((None, None), (200, "401")):
        raise ValueError("review_navigation_auth_attempt_shape")

    target_path = urlsplit(target_path).path
    allowed_paths = {urlsplit(path).path for path in allowed_paths}
    rows = db.execute("SELECT * FROM production_requests WHERE attempt_id=? ORDER BY sequence", (attempt["id"],)).fetchall()
    if not rows:
        raise ValueError("review_navigation_auth_candidate_missing")
    run = rows[0]["run"]
    if not isinstance(run, str) or not run or any(row["run"] != run for row in rows):
        raise ValueError("review_navigation_auth_candidate_missing")

    candidates = [row for row in rows
                  if row["charged"] == 1 and row["outcome"] == "stopped" and row["http_status"] == 200
                  and row["reason"] == NAVIGATION_AUTH_RECOLLECT_REASON]
    if len(candidates) != 1:
        raise ValueError("review_navigation_auth_candidate_missing")
    candidate = candidates[0]
    if candidate["path"] not in allowed_paths:
        raise ValueError("review_navigation_auth_candidate_missing")
    candidate_key = candidate["run"], candidate["sequence"]

    navigation_requests = 0
    target_aborted = 0
    for row in rows:
        if (not row["method"] or not isinstance(row["path"], str) or not row["path"].startswith("/")
                or row["ended_at"] is None or row["ended_at"] < row["started_at"]
                or not attempt["started_at"] - 1 <= row["started_at"] <= row["ended_at"] <= attempt["finished_at"] + 1):
            raise ValueError("review_navigation_auth_order")
        key = row["run"], row["sequence"]
        if key == candidate_key:
            if (row["charged"], row["outcome"], row["http_status"], row["reason"]) != (
                    1, "stopped", 200, NAVIGATION_AUTH_RECOLLECT_REASON):
                raise ValueError("review_navigation_auth_candidate_missing")
            navigation_requests += 1
            continue
        if (row["outcome"], row["charged"], row["http_status"]) == ("not_sent", 0, None):
            if row["path"] == target_path:
                target_aborted += 1
            continue
        if (row["path"] == target_path
                or (row["outcome"], row["charged"], row["reason"]) != ("finished", 1, None)
                or row["http_status"] is None or not 200 <= row["http_status"] < 400):
            raise ValueError("review_navigation_auth_target_sent")
        navigation_requests += 1

    # The new production shape has no target row or target event. The older
    # shape is retained when every target row is an uncharged pre-send abort.
    target_rows = [row for row in rows if row["path"] == target_path]
    if any((row["outcome"], row["charged"], row["http_status"]) != ("not_sent", 0, None)
           for row in target_rows):
        raise ValueError("review_navigation_auth_target_sent")

    request_event = response_event = None
    stops = []
    row_events = {candidate_key: []}
    target_selection_events = {
        "production_target_selected", "production_directory_target_selected", "production_directory_request_bound",
        "production_explicit_click", "component_period_matched",
    }
    owned_events = []
    for line, event in _request_events(instance):
        owner = event.get("official_attempt_id")
        if type(owner) is not int or owner != attempt["id"]:
            continue
        if event.get("run") != run:
            raise ValueError("review_navigation_auth_order")
        owned_events.append((line, event))
        action = event.get("event")
        key = event.get("run"), event.get("sequence")
        if action == "observation_stopped":
            stops.append((line, event))
        if action in target_selection_events:
            raise ValueError("review_navigation_auth_target_sent")
        event_path = event.get("path")
        if isinstance(event_path, str) and urlsplit(event_path).path == target_path:
            if action != "business_aborted" or key not in {
                    (row["run"], row["sequence"]) for row in target_rows}:
                raise ValueError("review_navigation_auth_target_sent")
        if key == candidate_key:
            row_events[candidate_key].append((line, event))
            if action == "business_request":
                if request_event is not None:
                    raise ValueError("review_navigation_auth_candidate_missing")
                request_event = line, event
            elif action == "business_response":
                if response_event is not None:
                    raise ValueError("review_navigation_auth_candidate_missing")
                response_event = line, event

    if len(stops) != 1:
        raise ValueError("review_navigation_auth_candidate_missing")
    if request_event is None or response_event is None:
        raise ValueError("review_navigation_auth_candidate_missing")
    if [event.get("event") for _, event in row_events[candidate_key]] != ["business_request", "business_response"]:
        raise ValueError("review_navigation_auth_candidate_missing")

    # Pair every ledger row with its durable business events. This rejects
    # missing rows and extra business activity while retaining late page-guard
    # responses and the old target-aborted shape.
    expected = {}
    for row in rows:
        key = row["run"], row["sequence"]
        expected[key] = ["business_request", "business_response"]
        if (row["outcome"], row["charged"], row["http_status"]) == ("not_sent", 0, None):
            expected[key] = ["business_aborted"]
    seen = {key: [] for key in expected}
    for line, event in owned_events:
        action = event.get("event")
        if action not in ("business_request", "business_response", "business_aborted"):
            continue
        key = event.get("run"), event.get("sequence")
        if key not in expected:
            raise ValueError("review_navigation_auth_candidate_missing")
        seen[key].append((line, event))
    for row in rows:
        key = row["run"], row["sequence"]
        entries = seen[key]
        if [event.get("event") for _, event in entries] != expected[key]:
            raise ValueError("review_navigation_auth_candidate_missing")
        for _, event in entries:
            action = event.get("event")
            if action in ("business_request", "business_aborted"):
                if (event.get("method"), event.get("path")) != (row["method"], row["path"]):
                    raise ValueError("review_navigation_auth_candidate_missing")
            elif action == "business_response":
                if event.get("failure") is not None or any(
                        event.get(flag) is not True for flag in ("headers_received", "finish_confirmed", "response_complete")):
                    raise ValueError("review_navigation_auth_candidate_missing")
                if event.get("http_status") != row["http_status"] or event.get("reason") != row["reason"]:
                    raise ValueError("review_navigation_auth_candidate_missing")
                if row["outcome"] == "finished" and event.get("outcome") != "finished":
                    raise ValueError("review_navigation_auth_candidate_missing")
                if row["outcome"] == "stopped" and event.get("outcome") != "stopped":
                    raise ValueError("review_navigation_auth_candidate_missing")
            elif (event.get("outcome"), event.get("http_status"), event.get("reason")) != (
                    "not_sent", None, row["reason"]):
                raise ValueError("review_navigation_auth_candidate_missing")

    request_line, request = request_event
    response_line, response = response_event
    stop_line, stop = stops[0]
    stage = request.get("navigation_stage")
    if (stage not in AUTH_NAVIGATION_STAGES
            or (request.get("method"), request.get("path")) != (candidate["method"], candidate["path"])
            or (response.get("outcome"), response.get("reason"), response.get("http_status"),
                response.get("business_status")) != ("stopped", NAVIGATION_AUTH_RECOLLECT_REASON, 200, "401")
            or response.get("stage") != "classify"
            or response.get("navigation_stage") not in (None, stage)
            or any(response.get(flag) is not True for flag in ("headers_received", "finish_confirmed", "response_complete"))
            or response.get("failure") is not None
            or type(response.get("response_ended")) not in (int, float)
            or stop.get("reason") != NAVIGATION_AUTH_RECOLLECT_REASON
            or stop.get("needs_review") is not True
            or stop.get("source") not in ("request_handler", "page_guard")
            or stop.get("navigation_stage") not in (None, stage)):
        raise ValueError("review_navigation_auth_candidate_missing")
    request_at, response_at, stop_at = _event_time(request), _event_time(response), _event_time(stop)
    if (not attempt["started_at"] - 1 <= request_at <= attempt["finished_at"] + 1
            or not attempt["started_at"] - 1 <= response_at <= attempt["finished_at"] + 1
            or not attempt["started_at"] - 1 <= stop_at <= attempt["finished_at"] + 1
            or request_line >= stop_line or request_line >= response_line
            or request_at > stop_at or request_at > response_at):
        raise ValueError("review_navigation_auth_order")
    if stop.get("source") == "request_handler":
        if stop_line >= response_line or stop_at > response_at:
            raise ValueError("review_navigation_auth_order")
    elif abs(stop_at - response_at) > 2:
        raise ValueError("review_navigation_auth_order")

    # Permit only the denied candidate and the resulting pre-send aborts to
    # carry the current authentication reason/status. All other protection
    # signals make the identity ineligible for automatic recollection.
    for line, event in owned_events:
        action = event.get("event")
        reason = event.get("reason")
        stop_reason = event.get("stop_reason")
        http = event.get("http_status")
        business = event.get("business_status")
        candidate_response = line == response_line and action == "business_response"
        candidate_stop = line == stop_line and action == "observation_stopped"
        allowed_denied = (candidate_response or candidate_stop
                          or action == "business_aborted" and reason == NAVIGATION_AUTH_RECOLLECT_REASON)
        if ((type(http) is int and http in _PROTECTION_HTTP)
                or (not candidate_response and str(business) in _PROTECTION_BUSINESS)
                or reason in _PROTECTION_REASONS and not allowed_denied
                or stop_reason in _PROTECTION_REASONS):
            raise ValueError("review_navigation_auth_protection")

    target = {**dict(candidate), "business_status": "401", "navigation_stage": stage,
              "request_line": request_line, "response_line": response_line,
              "stop_line": stop_line, "stop_at": stop["at"]}
    return {"target": target, "path": candidate["path"], "business_status": "401",
            "navigation_stage": stage,
            "target_not_sent": {"target_rows": 0, "target_aborted": target_aborted},
            "navigation_requests": navigation_requests}


def retry_state(db, now):
    row = db.execute("SELECT started_at,failures,retry_at,reason FROM production_retry").fetchone()
    if row is None:
        return None
    value = dict(zip(("started_at", "failures", "retry_at", "reason"), row))
    value["exhausted"] = value["retry_at"] is None or now >= value["started_at"] + RETRY_MAX_AGE
    if value["exhausted"]:
        value["retry_at"] = None
    return {**value, "max_attempts": RETRY_MAX_ATTEMPTS, "max_age_seconds": RETRY_MAX_AGE}


def request_metrics(db, now):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='production_requests'").fetchone():
        return {}
    hour, day, unavailable = db.execute(
        "SELECT COUNT(*) FILTER (WHERE charged=1 AND started_at>=?),"
        " COUNT(*) FILTER (WHERE charged=1),COUNT(*) FILTER (WHERE outcome='unavailable')"
        " FROM production_requests WHERE started_at BETWEEN ? AND ?",
        (now - 3600, now - DAY, now)).fetchone()
    used = db.execute("SELECT used FROM production_budget").fetchone()[0]
    pending = db.execute("SELECT COUNT(*) FROM production_requests WHERE outcome='pending'").fetchone()[0]
    return {"business_requests": {"charged_last_hour": hour, "charged_24h": day, "unavailable_24h": unavailable,
                                  "used": used, "pending": pending},
            "site_retry": retry_state(db, now)}


def reset_exhausted_retry(ledger):
    retry = retry_state(ledger.db, ledger.clock())
    if retry and retry["exhausted"]:
        ledger._write("DELETE FROM production_retry WHERE singleton=1 AND started_at=? AND failures=?",
                      (retry["started_at"], retry["failures"]))


def last_response_end(ledger):
    return ledger.db.execute(
        "SELECT COALESCE(MAX(ended_at),0) FROM production_requests WHERE charged=1"
    ).fetchone()[0]


def pacing_wait(ledger, policy, *, lane=None, minimum_interval=0):
    now = ledger.clock()
    starts = None
    if policy.max_per_hour is not None or policy.max_per_day is not None:
        starts = [row[0] for row in ledger.db.execute(
            "SELECT started_at FROM production_requests WHERE charged=1 AND started_at>=? ORDER BY started_at",
            (now - DAY,))]
    end = last_response_end(ledger)
    wait = wait_seconds(policy, now, end, starts, charged=True, lane=lane)
    if minimum_interval and end:
        wait = max(wait, end + max(policy.response_interval_seconds, minimum_interval) - now)
    return wait


class ProductionLog(EvidenceLog):
    def __init__(self, ledger, run):
        super().__init__(ledger.path.parent / "evidence/production_requests.jsonl")
        self.ledger, self.run, self.attempt = ledger, run, None

    def entry_unavailable(self, reason):
        db = self.ledger.db
        db.execute("BEGIN IMMEDIATE")
        try:
            self._retry(db, self.ledger.clock(), reason)
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise

    def append(self, record):
        event = record["event"]
        attempt = self.attempt
        if event == "business_aborted" and record.get("reason") in (REQUEST_AFTER_ATTEMPT, ENTRY_DRAIN_ABORT):
            attempt = None  # A late callback may belong to a different attempt.
        entry = {**record, "run": self.run, "official_attempt_id": attempt}
        if event == "business_request":
            # Keep structural evidence before reserving the slot. The SQLite
            # pending row is the final write before the route may continue.
            super().append(entry)
            self._business(record, attempt)
            return
        if event in ("business_response", "business_aborted"):
            entry["official_attempt_id"] = self._business(record, attempt)
        super().append(entry)

    def _business(self, record, attempt):
        db, now = self.ledger.db, self.ledger.clock()
        key = (self.run, record["sequence"])
        event, outcome = record["event"], record.get("outcome")
        reason = record.get("reason")
        try:
            db.execute("BEGIN IMMEDIATE")
            if event == "business_request":
                budget = self.ledger.request_budget()
                if attempt is None or (budget is not None and self.ledger.attempts_since_handoff() >= budget):
                    raise ValueError("production_admission_lost")
                if batch := record.get("directory_file_batch"):
                    from .directory_file import request_slot

                    reserved = db.execute("SELECT batch FROM directory_file_attempts WHERE attempt=?", (attempt,)).fetchone()
                    if (reserved is None or reserved[0] != batch
                            or not request_slot(db, batch, record["directory_file_max_requests"])):
                        raise ValueError("directory_file_budget_lost")
                db.execute("UPDATE production_budget SET used=used+1")
                db.execute("INSERT INTO production_requests VALUES(?,?,?,?,NULL,1,'pending',?,?,NULL,NULL)",
                           (*key, attempt, now, record["method"], record["path"]))
            elif event == "business_aborted":
                db.execute("INSERT INTO production_requests VALUES(?,?,?,?,?,0,'not_sent',?,?,NULL,?)",
                           (*key, attempt, now, now, record.get("method"), record.get("path"), reason))
            else:
                charged = int(outcome != "unavailable")
                changed = db.execute(
                    "UPDATE production_requests SET ended_at=?,charged=?,outcome=?,http_status=?,reason=? "
                    "WHERE run=? AND sequence=? AND outcome='pending'",
                    (now, charged, outcome, record.get("http_status"), reason, *key))
                if changed.rowcount != 1:
                    raise ValueError("production_request_fact_missing")
                # A late response belongs to its durable admission across an entry drain.
                attempt, = db.execute("SELECT attempt_id FROM production_requests WHERE run=? AND sequence=?", key).fetchone()
                if proof := record.get("directory_file_wire"):
                    changed = db.execute("UPDATE directory_file_attempts SET wire_json=? WHERE attempt=? AND wire_json IS NULL",
                                         (json.dumps(proof, sort_keys=True, ensure_ascii=False), attempt))
                    if changed.rowcount != 1:
                        raise ValueError("directory_file_wire_fact_missing")
                if not charged:
                    db.execute("UPDATE production_budget SET used=used-1")
                    self._retry(db, now, reason)
                elif record.get("http_status") is not None:
                    db.execute("DELETE FROM production_retry")
            db.execute("COMMIT")
            return attempt
        except (sqlite3.Error, ValueError):
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise ValueError("production_request_ledger_write_failed") from None

    @staticmethod
    def _retry(db, now, reason):
        previous = retry_state(db, now)
        first = previous["started_at"] if previous else now
        failures = previous["failures"] + 1 if previous else 1
        delay = min(RETRY_MAX_SECONDS, RETRY_MIN_SECONDS * 2 ** min(5, failures - 1))
        retry_at = now + delay
        if failures >= RETRY_MAX_ATTEMPTS or retry_at >= first + RETRY_MAX_AGE:
            retry_at = None
        db.execute("INSERT OR REPLACE INTO production_retry VALUES(1,?,?,?,?)",
                   (first, failures, retry_at, reason))
