"""Opt-in directory windows. No legacy task, sample, or snapshot key is reused."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal
import hashlib
import json
import re
import sqlite3

from . import paging
from .contracts import TaskIdentity, canonical, reject_secrets
from .faults import Fault
from .periods import CHINA

OPERATION = "directory_page"
REQUEST_KEY = "_pmos_directory_scan"
MODEL_MISMATCH = "directory_native_model_mismatch"
NAME = re.compile(r"[a-z][a-z0-9_]{0,31}")
SHA = re.compile(r"[0-9a-f]{64}")
DAY = timedelta(days=1)
HISTORY_START = date(2026, 1, 1)
MAX_UNPAGED_ROWS = 10000


class NativeEvidenceError(ValueError):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def require(condition, reason):
    if not condition:
        raise ValueError("directory_" + reason)


def day(value):
    require(isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value), "day_invalid")
    return date.fromisoformat(value)


def integer(value, low, high):
    return type(value) is int and low <= value <= high


def path(value):
    return (isinstance(value, str) and bool(re.fullmatch(r"[A-Za-z_$][\w$]*(?:\.[A-Za-z_$][\w$]*)*", value))
            and not {"__proto__", "constructor", "prototype"}.intersection(value.split("."))
            and not re.search(r"password|passwd|cookie|token|ticket|authorization|secret|authcode", value, re.I))


def contains(value, key):
    if isinstance(value, dict):
        return any(contains(child, key) for child in value.values())
    if isinstance(value, list):
        return any(contains(child, key) for child in value)
    return value == key


def check(spec):
    from .spec import _placeholders

    scans = spec.directory_scans
    require(type(scans) is list, "declarations_invalid")
    if not scans:
        return
    base = spec.request
    pagination = base.get("pagination")
    require(spec.period["kind"] == "snapshot" and not spec.documents and not spec.keepalive
            and base["transport"] == "component" and spec.response["kind"] == "json"
            and not base.get("action") and base.get("capture", "response") == "response", "snapshot_component_required")
    names = set()
    for rule in scans:
        require(type(rule) is dict and set(rule) <= {"name", "generation", "review_sha256", "page_size", "max_pages", "source_page",
                "source_size", "source_total", "wire_page_fields", "model", "set", "match_request_body", "id_fields",
                "order", "ignore_fields", "attachment_field", "window", "visible_interval_days", "restart_incomplete"},
                "declaration_invalid")
        name = rule.get("name")
        require(isinstance(name, str) and NAME.fullmatch(name) and name not in names
                and integer(rule.get("generation"), 1, 2**31-1) and isinstance(rule.get("review_sha256"), str)
                and SHA.fullmatch(rule["review_sha256"]), "reviewed_series_required")
        names.add(name)
        reject_secrets(rule)
        require(type(rule.get("restart_incomplete", False)) is bool, "restart_policy_invalid")
        identity, order = rule.get("id_fields"), rule.get("order")
        require(type(identity) is list and identity and all(path(p) for p in identity)
                and len(set(identity)) == len(identity), "id_fields_required")
        require(type(order) is list and order and all(type(item) is list and len(item) == 3 and path(item[0])
                and item[1] in ("asc", "desc") and item[2] in ("text", "integer") for item in order)
                and len({item[0] for item in order}) == len(order) and {item[0] for item in order} >= set(identity),
                "unique_sort_required")
        ignored = rule.get("ignore_fields", [])
        attachment = rule.get("attachment_field")
        require(type(ignored) is list and all(path(p) and "." not in p for p in ignored)
                and not set(ignored).intersection({p.split(".")[0] for p in identity + ([attachment] if path(attachment) else [])}
                     | {"title", "content"}), "content_fields_invalid")
        require(attachment is None or path(attachment), "attachment_field_invalid")
        require(not spec.source.get("attachment_metadata_contract") or attachment, "attachment_field_required")
        model = rule.get("model")
        require(type(model) is dict and all(path(p) for p in model.values()), "native_model_invalid")
        wire = rule.get("wire_page_fields")
        if pagination:
            require(pagination.get("page") == "args.1" and paging.first_page(pagination) == 1 and pagination.get("total")
                    and type(base.get("args")) is list and len(base["args"]) == 3 and integer(rule.get("page_size"), 1, 1000)
                    and path(rule.get("source_page")) and path(rule.get("source_size"))
                    and set(model) == {"page", "size", "rows", "total"} and len(set(model.values())) == 4
                    and "source_total" not in rule, "paged_binding_invalid")
            require(wire is None or (type(wire) is list and len(wire) == 2 and all(path(p) for p in wire)
                    and wire[0] != wire[1]), "wire_pager_invalid")
            require(integer(rule.get("max_pages", 1), 1, pagination.get("max_pages", 500)) and
                    sum("preparePageSize" in step.get("args", {}) for step in base.get("prepare", ())) == 1,
                    "native_page_size_binding_required")
        else:
            require(set(model) == ({"rows", "total"} if "source_total" in rule else {"rows"})
                    and not (set(rule) & {"page_size", "max_pages", "source_page", "source_size", "wire_page_fields"})
                    and ("source_total" not in rule or path(rule["source_total"])), "flat_binding_invalid")
        setters, matcher = rule.get("set", {}), rule.get("match_request_body", {})
        require(all(type(block) is dict and all(path(p) for p in block) for block in (setters, matcher))
                and all(path(p) for p in base.get("set", {})) and not any(a == b or a.startswith(b + ".") or b.startswith(a + ".")
                            for a in (setters.keys() | base.get("set", {}).keys()) for b in model.values())
                and not set(matcher).intersection(wire or ()), "binding_fields_invalid")
        require(not matcher and not wire or base.get("method", "POST") == "POST", "wire_match_requires_post")
        require(not set(base.get("match_request_body", {})).intersection(set(matcher) | set(wire or ())),
                "base_wire_binding_changed")
        window = rule.get("window")
        variables = {"scan_start", "scan_end"} if window is not None else set()
        require(_placeholders([setters, matcher]) <= variables, "binding_placeholders_invalid")
        if window is not None:
            require(type(window) is dict and set(window) == {"basis", "field", "row_format", "bound_format", "end_inclusive",
                    "start", "history_end", "lag_days", "window_days", "cadence_days", "overlap_days", "reconcile_days"}
                    and window["basis"] in ("publication", "update", "business") and path(window["field"])
                    and window["row_format"] in ("date", "epoch_ms", "local_datetime")
                    and window["bound_format"] in ("date", "epoch_ms") and type(window["end_inclusive"]) is bool
                    and HISTORY_START <= day(window["start"]) < day(window["history_end"]) <= date(2027, 1, 1)
                    and integer(window["lag_days"], 0, 31) and integer(window["window_days"], 1, 31)
                    and integer(window["cadence_days"], 1, window["window_days"]) and integer(window["overlap_days"], 1, 31)
                    and integer(window["reconcile_days"], 0, 366) and "visible_interval_days" not in rule,
                    "window_contract_invalid")
            required = ("{scan_start}", "{scan_end}")
            require(all(contains(setters, value) and (not wire or contains(matcher, value)) for value in required),
                    "window_bound_values_required")
        else:
            require(integer(rule.get("visible_interval_days", 0), 0, 366), "visible_interval_invalid")


def observer_day(value, fmt):
    if fmt == "date":
        return day(value)
    if fmt == "epoch_ms" and type(value) is int:
        return datetime.fromtimestamp(value / 1000, CHINA).date()
    if fmt == "local_datetime" and isinstance(value, str) and re.fullmatch(
            r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?", value):
        return datetime.fromisoformat(value).date()
    raise ValueError("directory_row_date_invalid")


def bound_values(rule, start, end):
    if not (window := rule.get("window")):
        return {}
    left, right = day(start), day(end)
    if window["bound_format"] == "date":
        if window["end_inclusive"]:
            right -= DAY
        return {"scan_start": left.isoformat(), "scan_end": right.isoformat()}
    return {"scan_start": int(datetime.combine(left, time.min, CHINA).timestamp() * 1000),
            "scan_end": int(datetime.combine(right, time.min, CHINA).timestamp() * 1000) - int(window["end_inclusive"])}


def render_bounds(value, bounds):
    # The snapshot renderer interpolates text; a millis boundary in the native
    # model or matched wire body must remain a JSON number.
    if type(value) is str and "{" in value:
        if value.startswith("{") and value.endswith("}") and value[1:-1] in bounds:
            return bounds[value[1:-1]]
        return value.format_map(bounds)
    if type(value) is dict:
        return {key: render_bounds(child, bounds) for key, child in value.items()}
    if type(value) is list:
        return [render_bounds(child, bounds) for child in value]
    return value


@dataclass(frozen=True)
class Plan:
    key: str
    stream: str
    spec: object
    rule: dict
    purpose: str
    start: str
    end: str
    slot: str

    @property
    def max_pages(self):
        return self.rule.get("max_pages", self.spec.request.get("pagination", {}).get("max_pages", 500))

    def request(self, page):
        spec = self.spec
        rule = self.rule
        request = spec.build(self.slot, {})
        pagination = spec.request.get("pagination")
        values = bound_values(rule, self.start, self.end)
        model = {**request.get("set", {}), **render_bounds(rule.get("set", {}), values)}
        match = {**request.get("match_request_body", {}), **render_bounds(rule.get("match_request_body", {}), values)}
        if pagination:
            request = paging.apply(request, pagination, page)
            request["args"][2] = rule["page_size"]
            if wire := rule.get("wire_page_fields"):
                match.update(zip(wire, (page, rule["page_size"])))
        if model:
            request["set"] = {**request.get("set", {}), **model}
        if match:
            request["match_request_body"] = match
        return request, {"fields": rule["model"], "model": model, "component": request["component"],
                         "match": request.get("match", {}), "id_fields": rule["id_fields"],
                         "page": page, "page_size": rule.get("page_size"),
                         "records": pagination["records"] if pagination else spec.response.get("data_field", "data")}

    def identity(self, engine, pass_no, page):
        interval = ({"kind": "range", "start": self.start, "end": self.end} if self.start
                    else {"kind": "snapshot", "anchor": self.slot})
        return TaskIdentity(engine.province.id, engine.account_alias, self.spec.id, interval,
                            {"scan": self.key, "pass": pass_no, "_page_size": self.rule.get("page_size"),
                             "bounds": "half_open" if self.start else "visible"}, page, OPERATION)


def sized_spec(spec, rule):
    """Freeze the same size in parser, native binder and page arguments."""
    if "pagination" not in spec.request:
        return replace(spec, directory_scans=[], directory_file=None)
    value = spec.with_page_size(rule["page_size"])
    value.directory_scans = []
    value.directory_file = None
    bindings = [step for step in value.request.get("prepare", ()) if "preparePageSize" in step.get("args", {})]
    require(len(bindings) == 1, "native_page_size_binding_required")
    bindings[0]["args"]["preparePageSize"] = rule["page_size"]
    bindings[0]["args"]["wirePageFields"] = rule.get("wire_page_fields")
    value.request["args"][2] = rule["page_size"]
    return value


def stream_key(engine, spec, rule):
    # Changes to paging, review reference or cadence do not invalidate the
    # logical coverage line. Different filters, sort or date meanings must.
    logical = {k: rule[k] for k in ("name", "id_fields", "order", "ignore_fields", "attachment_field",
                                   "set", "match_request_body") if k in rule}
    if window := rule.get("window"):
        logical["window"] = {k: window[k] for k in ("start", "basis", "field", "row_format", "bound_format", "end_inclusive")}
    return digest([engine.province.id, engine.account_alias, spec.id, spec.source.get("menu_identity_sha256"),
                   spec.request["frame"], spec.request["path"], spec.request.get("method", "POST"),
                   spec.request.get("set"), spec.request.get("match_request_body"), logical])


def coordinates(pass_no, page):
    return f"d{pass_no}.p{page:04d}"


SCHEMA = """
CREATE TABLE IF NOT EXISTS directory_scans(
    id INTEGER PRIMARY KEY, scan_key TEXT NOT NULL UNIQUE, stream TEXT NOT NULL, dataset TEXT NOT NULL,
    series TEXT NOT NULL, generation INTEGER NOT NULL, purpose TEXT NOT NULL,
    start TEXT NOT NULL, end TEXT NOT NULL, slot TEXT NOT NULL, plan TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending', reason TEXT, coverage_sha256 TEXT,
    pass_no INTEGER NOT NULL DEFAULT 1, next_page INTEGER NOT NULL DEFAULT 1, total INTEGER);
CREATE INDEX IF NOT EXISTS directory_scan_stream ON directory_scans(stream,state,id);
CREATE INDEX IF NOT EXISTS directory_scan_dataset ON directory_scans(dataset,series,id);
CREATE TABLE IF NOT EXISTS directory_wire_proofs(
    attempt INTEGER PRIMARY KEY REFERENCES attempts(id), run TEXT NOT NULL, sequence INTEGER NOT NULL,
    sha256 TEXT NOT NULL, ui_json TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS directory_pages(
    scan_key TEXT NOT NULL REFERENCES directory_scans(scan_key), pass_no INTEGER NOT NULL, page INTEGER NOT NULL,
    attempt INTEGER NOT NULL UNIQUE, sha256 TEXT NOT NULL, path TEXT NOT NULL, total INTEGER, rows INTEGER,
    first_key TEXT, last_key TEXT, ordered_sha256 TEXT, reason TEXT,
    PRIMARY KEY(scan_key, pass_no, page));
CREATE TABLE IF NOT EXISTS directory_rows(
    scan_key TEXT NOT NULL, pass_no INTEGER NOT NULL, page INTEGER NOT NULL, position INTEGER NOT NULL,
    record_key TEXT NOT NULL, content_sha256 TEXT NOT NULL,
    PRIMARY KEY(scan_key, pass_no, page, position));
CREATE INDEX IF NOT EXISTS directory_row_identity ON directory_rows(scan_key,pass_no,record_key);
CREATE TABLE IF NOT EXISTS directory_references(
    scan_key TEXT NOT NULL, pass_no INTEGER NOT NULL, page INTEGER NOT NULL, row_position INTEGER NOT NULL,
    reference_position INTEGER NOT NULL, reference_sha256 TEXT NOT NULL,
    PRIMARY KEY(scan_key, pass_no, page, row_position, reference_position));
CREATE TABLE IF NOT EXISTS directory_versions(
    stream TEXT NOT NULL, record_key TEXT NOT NULL, content_sha256 TEXT NOT NULL, scan_key TEXT NOT NULL,
    page INTEGER NOT NULL, position INTEGER NOT NULL, PRIMARY KEY(stream, record_key, content_sha256));
CREATE TABLE IF NOT EXISTS directory_heads(
    stream TEXT NOT NULL, record_key TEXT NOT NULL, content_sha256 TEXT NOT NULL,
    scan_id INTEGER NOT NULL, live INTEGER NOT NULL, PRIMARY KEY(stream, record_key));
CREATE TABLE IF NOT EXISTS directory_changes(
    scan_key TEXT NOT NULL, record_key TEXT NOT NULL, previous_sha256 TEXT, content_sha256 TEXT NOT NULL,
    PRIMARY KEY(scan_key, record_key));
"""


def frontier(db, stream, start):
    end = start
    for left, right in db.execute("SELECT start,end FROM directory_scans WHERE stream=? AND state='complete' "
                                  "AND purpose IN ('history','incremental') ORDER BY start,end", (stream,)):
        if left > end:
            break
        end = max(end, right)
    return day(end)


def next_window(db, stream, rule, on):
    """Return (purpose, lower, exclusive upper, planning day); dates are China-local."""
    window = rule.get("window")
    if window is None:
        previous = db.execute("SELECT slot FROM directory_scans WHERE stream=? AND generation=? ORDER BY slot DESC LIMIT 1",
                              (stream, rule["generation"])).fetchone()
        interval = rule.get("visible_interval_days", 0)
        if not previous or (interval and day(previous[0]) + interval * DAY <= on):
            return "visible", "", "", on.isoformat()
        return None
    start = day(window["start"])
    due = on - window["lag_days"] * DAY
    current = frontier(db, stream, start.isoformat())
    historical = day(window["history_end"])
    first = db.execute("SELECT slot,plan FROM directory_scans WHERE stream=? ORDER BY id LIMIT 1", (stream,)).fetchone()
    # Freeze the catch-up cutover on the first approved round. Otherwise a
    # table started in November runs non-overlapping "history" until January.
    if first:
        first_window = json.loads(first["plan"])["rule"]["window"]
        historical = min(historical, day(first["slot"]) - first_window["lag_days"] * DAY)
    if current < min(historical, due):
        next_month = (current.replace(day=1) + 32 * DAY).replace(day=1)
        upper = min(due, historical, next_month, current + window["window_days"] * DAY)
        return "history", current.isoformat(), upper.isoformat(), on.isoformat()
    if due >= current + window["cadence_days"] * DAY:
        return ("incremental", max(start, current - window["overlap_days"] * DAY).isoformat(),
                min(due, current + window["window_days"] * DAY).isoformat(), on.isoformat())
    interval = window["reconcile_days"]
    if interval and current > start + window["overlap_days"] * DAY:
        previous = db.execute("SELECT end,slot FROM directory_scans WHERE stream=? AND purpose='reconcile' "
                              "AND state='complete' ORDER BY id DESC LIMIT 1", (stream,)).fetchone()
        if previous and day(previous["slot"]) + interval * DAY > on:
            return None
        limit = current - window["overlap_days"] * DAY
        left = day(previous["end"]) if previous and day(previous["end"]) < limit else start
        return "reconcile", left.isoformat(), min(limit, left + window["window_days"] * DAY).isoformat(), on.isoformat()
    return None


def active(engine, enabled):
    scope = set((engine.ledger.handoff() or {}).get("scope", ()))
    registered = engine.gate_registration.production_directory_scans
    return [(spec, rule, stream_key(engine, spec, rule)) for spec in enabled
            if spec.status == "enabled" and spec.id in registered and spec.id in scope
            for rule in spec.directory_scans]


def unresolved(db, dataset):
    # A crash can leave the attempt terminal before the scan checkpoint. A
    # manually settled unknown still prevents a new series from being used to
    # dispatch around it, even if the old declaration was removed.
    return db.execute("SELECT 1 FROM directory_scans s WHERE s.dataset=? AND (s.reason='directory_attempt_unresolved' "
                      "OR (s.state='pending' AND EXISTS (SELECT 1 FROM attempts a WHERE a.dataset=s.dataset AND a.period=s.scan_key "
                      "AND (a.outcome IN ('pending','unknown') OR (a.outcome='failed' AND NOT EXISTS "
                      "(SELECT 1 FROM directory_wire_proofs WHERE attempt=a.id)))))) LIMIT 1", (dataset,)).fetchone() is not None


def awaiting_review(db, dataset, series):
    row = db.execute("SELECT state,generation FROM directory_scans WHERE dataset=? AND series=? ORDER BY id DESC LIMIT 1",
                     (dataset, series)).fetchone()
    return row["generation"] if row and row["state"] == "incomplete" else None


def seed(engine, enabled, on):
    db = engine.ledger.db
    entries = active(engine, enabled)
    if not entries:
        return
    if not engine.ledger._table_exists("directory_scans"):
        db.executescript("BEGIN IMMEDIATE;\n" + SCHEMA + "\nCOMMIT;")
    for spec, rule, stream in entries:
        prior = db.execute("SELECT * FROM directory_scans WHERE stream=? ORDER BY id DESC LIMIT 1", (stream,)).fetchone()
        if prior and prior["state"] == "pending":
            continue  # Finish the original frozen plan, even after the configured size changes.
        if prior and prior["generation"] > rule["generation"]:
            continue
        if unresolved(db, spec.id):
            continue
        held_generation = awaiting_review(db, spec.id, rule["name"])
        if held_generation is not None and (not rule.get("restart_incomplete") or rule["generation"] <= held_generation):
            continue
        window = next_window(db, stream, rule, on)
        if window is None:
            continue
        purpose, start, end, slot = window
        frozen = sized_spec(spec, rule).to_json()
        plan = {"spec": frozen, "rule": rule}
        key = digest([stream, purpose, start, end, slot, plan])
        db.execute("INSERT OR IGNORE INTO directory_scans(scan_key,stream,dataset,series,generation,purpose,start,end,slot,plan) "
                   "VALUES(?,?,?,?,?,?,?,?,?,?)", (key, stream, spec.id, rule["name"], rule["generation"], purpose,
                                                  start, end, slot, canonical(plan).decode()))


def load_plan(row):
    from .spec import DatasetSpec

    value = json.loads(row["plan"])
    require(row["scan_key"] == digest([row["stream"], row["purpose"], row["start"], row["end"], row["slot"], value]),
            "plan_digest_mismatch")
    return Plan(row["scan_key"], row["stream"], DatasetSpec(**value["spec"]), value["rule"],
                row["purpose"], row["start"], row["end"], row["slot"])


def select(engine, enabled):
    db = engine.ledger.db
    if not engine.ledger._table_exists("directory_scans"):
        return None
    for spec, rule, stream in active(engine, enabled):
        if unresolved(db, spec.id):
            continue
        row = db.execute("SELECT * FROM directory_scans WHERE stream=? AND generation<=? AND state='pending' ORDER BY id LIMIT 1",
                         (stream, rule["generation"])).fetchone()
        if row:
            return row, load_plan(row)
    return None


def incomplete(ledger, scan, reason):
    ledger.db.execute("UPDATE directory_scans SET state='incomplete',reason=? WHERE id=? AND state='pending'",
                      (reason, scan["id"]))


def native_proof(ledger, attempt, run, sequence, payload, ui):
    ledger.db.execute("INSERT INTO directory_wire_proofs VALUES(?,?,?,?,?)",
                      (attempt, run, sequence, hashlib.sha256(payload).hexdigest(), canonical(ui).decode()))


def ui_proof(value, config):
    """Persist a bounded projection of the already selected component, not its data."""
    if type(value) is not dict or set(value) != set(config["fields"]) | {"model"}:
        raise NativeEvidenceError("directory_view_unavailable")
    if canonical(value["model"]) != canonical(config["model"]):
        raise NativeEvidenceError(MODEL_MISMATCH)
    if config["page_size"] is not None:
        if (type(value["page"]) is not int or value["page"] != config["page"]
                or type(value["size"]) is not int or value["size"] != config["page_size"]):
            raise NativeEvidenceError("directory_view_page_mismatch")
    if "total" in value and not integer(value["total"], 0, 2**63-1):
        raise NativeEvidenceError("directory_view_total_unverified")
    rows = value["rows"]
    if not (type(rows) is list and len(rows) <= (config["page_size"] or MAX_UNPAGED_ROWS)
            and all(type(row) is list and len(row) == len(config["id_fields"]) and all(
                type(item) is int or isinstance(item, str) and item.strip() for item in row) for row in rows)):
        raise NativeEvidenceError("directory_view_rows_unverified")
    return {**{key: value[key] for key in ("page", "size", "total") if key in value},
            "ids_sha256": digest(rows), "count": len(rows), "model_sha256": digest(value["model"])}


def response_ids(raw, config):
    try:
        rows = paging.get_path(json.loads(raw), config["records"])
        return digest([] if rows is None else [[value_at(row, field) for field in config["id_fields"]] for row in rows])
    except (TypeError, ValueError):
        return None


def prior_attempt(engine, plan, scan, identity):
    db, scope = engine.ledger.db, coordinates(scan["pass_no"], scan["next_page"])
    rows = db.execute("SELECT a.*,i.identity_key,i.identity_json FROM attempts a "
                      "LEFT JOIN attempt_identities i ON i.attempt_id=a.id WHERE a.outcome!='not_sent' "
                      "AND ((a.dataset,a.period,a.scope)=(?,?,?) OR i.identity_key=?)",
                      (plan.spec.id, scan_period(plan), scope, identity.key)).fetchall()
    if rows:
        require(len(rows) == 1 and rows[0]["kind"] == "collect" and rows[0]["dataset"] == plan.spec.id
                and rows[0]["period"] == scan_period(plan) and rows[0]["scope"] == scope
                and rows[0]["identity_key"] == identity.key and rows[0]["identity_json"] == canonical(identity.document()).decode()
                and rows[0]["outcome"] not in ("pending", "unknown") and rows[0]["finished_at"] is not None
                and not db.execute("SELECT 1 FROM released_attempts WHERE attempt_id=?", (rows[0]["id"],)).fetchone(),
                "attempt_unresolved")
        return rows[0]
    return None


def scan_period(plan):
    # An opaque archive/attempt coordinate, never passed to the old date parser.
    return plan.key


def retained(engine, plan, attempt, request):
    failed = attempt["outcome"] == "failed"
    require(attempt["outcome"] in ("success", "empty", "failed") and attempt["http_status"] == 200,
            "attempt_unresolved")
    db = engine.ledger.db
    proof = db.execute("SELECT p.*,w.* FROM directory_wire_proofs p JOIN production_requests w USING(run,sequence) "
                       "WHERE p.attempt=? AND w.attempt_id=p.attempt", (attempt["id"],)).fetchone()
    require(proof and SHA.fullmatch(proof["sha256"]) and proof["method"] == request["method"] and proof["path"] == request["path"]
            and (proof["outcome"], proof["http_status"], proof["charged"], proof["reason"]) == ("finished", 200, 1, None)
            and attempt["started_at"] <= proof["started_at"] <= proof["ended_at"] <= attempt["finished_at"]
            and not db.execute("SELECT 1 FROM production_requests WHERE attempt_id=? AND charged=1 "
                               "AND (outcome!='finished' OR ended_at IS NULL OR "
                               "((run!=? OR sequence!=?) AND (path=? OR path IS NULL)))",
                               (attempt["id"], proof["run"], proof["sequence"], request["path"])).fetchone(),
            "target_receipt_unverified")
    # The finished wire receipt already signs the exact response bytes. Look
    # up that attempt directly, without scanning the province's growing manifest.
    sha = proof["sha256"]
    root = engine.instance.resolve() / ("quarantine" if failed else "responses")
    original = root / plan.spec.id / plan.key / f"attempt_{attempt['id']}" / (sha + (".bin" if failed else ".json"))
    require(original.resolve() == original and original.is_file(), "attempt_original_missing")
    raw = original.read_bytes()
    require(hashlib.sha256(raw).hexdigest() == sha, "attempt_original_mismatch")
    return raw, sha, proof


def value_at(value, field):
    for key in field.split("."):
        require(isinstance(value, dict) and key in value, "row_field_missing")
        value = value[key]
    return value


def references(row, field):
    if not field:
        return []
    value = value_at(row, field)
    if isinstance(value, str):
        value = json.loads(value, object_pairs_hook=unique_object, parse_float=Decimal) if value.strip() else []
    if value is None:
        return []
    require(type(value) is list and all(type(ref) is dict and ref for ref in value), "reference_shape_changed")
    return value


def project(plan, row):
    rule = plan.rule
    identity = [value_at(row, field) for field in rule["id_fields"]]
    require(all(type(value) is int or isinstance(value, str) and value.strip() for value in identity), "record_id_invalid")
    order = [value_at(row, field) for field, _, _ in rule["order"]]
    require(all(type(value) is (int if kind == "integer" else str) for value, (_, _, kind) in zip(order, rule["order"])),
            "order_key_changed")
    field = rule.get("attachment_field")
    refs = references(row, field)
    content = {key: value for key, value in row.items() if key not in rule.get("ignore_fields", [])}
    if field:
        content = deepcopy(content)
        paging.set_path(content, field, refs)
    return digest(identity), content_digest(content), order, [content_digest(ref) for ref in refs], identity


def content_digest(value):
    def encode(item):
        if type(item) is Decimal:
            require(item.is_finite(), "nonfinite_content")
            return str(item).encode("ascii")
        if type(item) is dict:
            return b"{" + b",".join(canonical(key) + b":" + encode(item[key]) for key in sorted(item)) + b"}"
        if type(item) is list:
            return b"[" + b",".join(map(encode, item)) + b"]"
        return canonical(item)

    return hashlib.sha256(encode(value)).hexdigest()


def strictly_before(left, right, order):
    for a, b, (_, direction, _) in zip(left, right, order):
        if a != b:
            return a < b if direction == "asc" else a > b
    return False


def unique_object(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs), "response_duplicate_key")
    return result


def inspect_page(plan, raw, ui, page, expected_total):
    """Keep raw occurrences separate from the tests for closing a window."""
    rule, pagination = plan.rule, plan.spec.request.get("pagination")
    body = json.loads(raw, object_pairs_hook=unique_object, parse_float=Decimal)
    rows = paging.get_path(body, pagination["records"] if pagination else plan.spec.response.get("data_field", "data"))
    total_field = pagination["total"] if pagination else rule.get("source_total")
    total = paging.get_path(body, total_field) if total_field else None
    if total == 0 and type(total) is int and rows is None and pagination:
        rows = []  # Executed only after the reviewed decoder accepted this variant.
    if rows is None and total is None:
        return None, [], "directory_total_unverified"
    require(type(rows) is list and all(type(row) is dict for row in rows), "rows_unverified")
    require(len(rows) <= (1000 if pagination else MAX_UNPAGED_ROWS), "row_limit")
    observations = [project(plan, row) for row in rows]
    reason = None
    if ui.get("reason"):
        reason = ui["reason"]
    elif total_field is None:
        reason = "directory_unpaginated_extent_unverified"
    elif not integer(total, 0, 2**63-1) or type(ui.get("total")) is not int:
        reason = "directory_total_unverified"
    elif ui["total"] != total or expected_total is not None and total != expected_total:
        reason = "directory_total_drift"
    elif pagination:
        size = rule["page_size"]
        if (type(value_at(body, rule["source_page"])) is not int or value_at(body, rule["source_page"]) != page
                or type(value_at(body, rule["source_size"])) is not int or value_at(body, rule["source_size"]) != size
                or ui.get("page") != page or ui.get("size") != size):
            reason = "directory_page_binding_changed"
        elif page > max(1, (total + size - 1) // size) or len(rows) != min(size, max(0, total - (page - 1) * size)):
            reason = "directory_page_rows_inconsistent"
        elif pagination.get("last") and paging.get_path(body, pagination["last"]) is not (page == max(1, (total + size - 1) // size)):
            reason = "directory_last_page_conflict"
    elif len(rows) != total:
        reason = "directory_unpaginated_extent_unverified"
    if reason is None and ui.get("ids_sha256") != digest([item[4] for item in observations]):
        reason = "directory_view_rows_mismatch"
    if reason is None and (window := rule.get("window")):
        left, right = day(plan.start), day(plan.end)
        if any(not left <= observer_day(value_at(row, window["field"]), window["row_format"]) < right for row in rows):
            reason = "directory_row_outside_window"
    return total if integer(total, 0, 2**63-1) else None, observations, reason


def save_page(ledger, plan, scan, attempt, receipt, total, rows, reason, archive):
    db = ledger.db
    pass_no, page = scan["pass_no"], scan["next_page"]
    first, last = (rows[0][2], rows[-1][2]) if rows else (None, None)
    ordered_sha = digest([(item[0], item[1], item[2]) for item in rows]) if rows is not None else None
    size = plan.rule.get("page_size")
    pages = max(1, (total + size - 1) // size) if size and total is not None else 1
    with db:
        db.execute("BEGIN IMMEDIATE")
        earlier = db.execute("SELECT page,last_key FROM directory_pages WHERE scan_key=? AND pass_no=? "
                             "ORDER BY page DESC LIMIT 1", (plan.key, pass_no)).fetchone()
        if reason is None and page != (earlier["page"] + 1 if earlier else 1):
            reason = "directory_page_gap"
        if reason is None and rows:
            order = plan.rule["order"]
            if not all(strictly_before(a[2], b[2], order) for a, b in zip(rows, rows[1:])) or (
                    earlier and (not earlier["last_key"] or not strictly_before(json.loads(earlier["last_key"]), first, order))):
                reason = "directory_order_drift"
            seen = set()
            for key, *_ in rows:
                if key in seen or db.execute("SELECT 1 FROM directory_rows WHERE scan_key=? AND pass_no=? AND record_key=?",
                                             (plan.key, pass_no, key)).fetchone():
                    reason = "directory_repeated_record_identity"
                    break
                seen.add(key)
        if reason is None and pass_no == 2:
            original = db.execute("SELECT ordered_sha256,total FROM directory_pages WHERE scan_key=? AND pass_no=1 AND page=?",
                                  (plan.key, page)).fetchone()
            if not original:
                reason = "directory_page_gap"
            elif (original["ordered_sha256"], original["total"]) != (ordered_sha, total):
                reason = "directory_reconciliation_drift"
        if reason is None and page >= plan.max_pages and page < pages:
            reason = "directory_page_limit"
        db.execute("INSERT INTO directory_pages VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                   (plan.key, pass_no, page, attempt, receipt["sha256"], receipt["path"], total,
                    None if rows is None else len(rows), json.dumps(first) if first else None,
                    json.dumps(last) if last else None, ordered_sha, reason))
        occurrences = [(plan.key, pass_no, page, pos, key, body_sha)
                       for pos, (key, body_sha, *_) in enumerate(rows or [])]
        db.executemany("INSERT INTO directory_rows VALUES(?,?,?,?,?,?)", occurrences)
        db.executemany("INSERT INTO directory_references VALUES(?,?,?,?,?,?)",
                       ((plan.key, pass_no, page, position, index, ref_sha) for position, item in enumerate(rows or [])
                        for index, ref_sha in enumerate(item[3])))
        if reason:
            db.execute("UPDATE directory_scans SET state='incomplete',reason=?,total=COALESCE(total,?) WHERE id=?",
                       (reason, total, scan["id"]))
        elif page < pages:
            db.execute("UPDATE directory_scans SET next_page=?,total=? WHERE id=?", (page + 1, total, scan["id"]))
        elif size is not None and pass_no == 1 and pages > 1:
            # Fixed offsets are not a frozen view. Require a second, separately
            # charged traversal with identical ordered row versions.
            db.execute("UPDATE directory_scans SET pass_no=2,next_page=1,total=? WHERE id=?", (total, scan["id"]))
        else:
            complete(ledger, plan, scan, pages, total, archive)


def complete(ledger, plan, scan, pages, total, archive):
    db = ledger.db
    pass_no = scan["pass_no"]
    page_rows = db.execute("SELECT pass_no,page,total,rows,sha256,ordered_sha256,path FROM directory_pages WHERE scan_key=? "
                           "ORDER BY pass_no,page", (plan.key,)).fetchall()
    if ([(item["pass_no"], item["page"]) for item in page_rows] !=
            [(n, page) for n in range(1, pass_no + 1) for page in range(1, pages + 1)]
            or any(item["total"] != total for item in page_rows)
            or any(sum(item["rows"] for item in page_rows if item["pass_no"] == n) != total for n in range(1, pass_no + 1))):
        incomplete(ledger, scan, "directory_page_gap")
        return
    try:
        for item in page_rows:
            if not archive.verify(dict(item)):
                raise ValueError("directory_original_unverified")
    except (ValueError, OSError):
        incomplete(ledger, scan, "directory_attempt_unresolved")
        return
    live = int(plan.purpose != "history")
    # Keep distinct row versions even when a later completed scan sees an
    # already archived value again (A -> B -> A). Observed history doesn't
    # replace a newer current head; the differing occurrence is still kept.
    for row in db.execute("SELECT * FROM directory_rows WHERE scan_key=? AND pass_no=1 ORDER BY page,position", (plan.key,)):
        key, sha = row["record_key"], row["content_sha256"]
        added = db.execute("INSERT OR IGNORE INTO directory_versions VALUES(?,?,?,?,?,?)",
                           (plan.stream, key, sha, plan.key, row["page"], row["position"])).rowcount
        prior = db.execute("SELECT * FROM directory_heads WHERE stream=? AND record_key=?", (plan.stream, key)).fetchone()
        if prior is None or (prior["content_sha256"] != sha and (live or not prior["live"] or added)):
            db.execute("INSERT INTO directory_changes VALUES(?,?,?,?)", (plan.key, key, prior["content_sha256"] if prior else None, sha))
        if prior is None or (prior["scan_id"] < scan["id"] and (live or not prior["live"])):
            db.execute("INSERT OR REPLACE INTO directory_heads VALUES(?,?,?,?,?)", (plan.stream, key, sha, scan["id"], live))
    coverage = digest([plan.key, [tuple(item) for item in page_rows]])
    db.execute("UPDATE directory_scans SET state='complete',coverage_sha256=?,total=? WHERE id=?", (coverage, total, scan["id"]))


def report(db, names):
    entries = []
    cursor = db.cursor()
    cursor.row_factory = sqlite3.Row
    for name in sorted(set(names)):
        for row in cursor.execute("SELECT * FROM directory_scans s WHERE dataset=? AND id=(SELECT MAX(id) FROM directory_scans "
                                  "WHERE stream=s.stream) ORDER BY series,id", (name,)):
            rule = load_plan(row).rule
            window = rule.get("window")
            counts = {status: count for status, count in db.execute("SELECT state,COUNT(*) FROM directory_scans WHERE stream=? "
                                                                   "GROUP BY state", (row["stream"],))}
            total = row["total"]
            size = rule.get("page_size")
            recorded = db.execute("SELECT COUNT(*) FROM directory_pages WHERE scan_key=? AND pass_no=1 AND reason IS NULL",
                                  (row["scan_key"],)).fetchone()[0]
            expected = (max(1, (total + size - 1) // size) if size else 1) if total is not None else None
            entries.append({"dataset": name, "series": row["series"], "states": counts, "last_scan": row["scan_key"],
                            "purpose": row["purpose"], "start": row["start"] or None, "end_exclusive": row["end"] or None,
                            "reason": row["reason"], "next_page": row["next_page"], "pass": row["pass_no"], "total": total,
                            "verified_pages": recorded, "pages_missing": max(expected - recorded, 0) if expected is not None else None,
                            "coverage_sha256": row["coverage_sha256"], "history_boundary_verified": False,
                            "continuous_through_exclusive": frontier(db, row["stream"], window["start"]).isoformat() if window else None})
    return entries
