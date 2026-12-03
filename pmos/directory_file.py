"""Approved PDF attachments of a verified directory scan, independent of the old file queue."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import hashlib
import json
import os
import re
from urllib.parse import parse_qsl, urlsplit

from . import directory_scan as scans, documents, paging, platform
from .archive import Archive
from .browser.observation import save_bytes
from .contracts import TaskIdentity, canonical, reject_secrets
from .excel import check_document
from .faults import Fault
from .validate import CAPTURE_TYPE, Response, evaluate

OPERATION = "directory_file"
MIB = 1024 * 1024
DEFAULTS = dict(max_references=3, max_requests=10, per_file_bytes=32*MIB, total_bytes=96*MIB,
                interval_seconds=5, timeout_seconds=45)
BATCH_LIMIT = "directory_file_batch_budget_exhausted"
MEDIA = re.compile(r"[a-z0-9!#$&^_.+-]+/[a-z0-9!#$&^_.+-]+")

SCHEMA = """
CREATE TABLE IF NOT EXISTS directory_file_batches(
  key TEXT PRIMARY KEY, contract_sha256 TEXT NOT NULL, dataset TEXT NOT NULL, scan_key TEXT NOT NULL, first_request_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS directory_file_refs(
  key TEXT PRIMARY KEY, logical_key TEXT NOT NULL, dataset TEXT NOT NULL, version_kind TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'pending', reason TEXT, sha256 TEXT);
CREATE INDEX IF NOT EXISTS directory_file_logical ON directory_file_refs(logical_key);
CREATE TABLE IF NOT EXISTS directory_file_occurrences(
  batch TEXT NOT NULL REFERENCES directory_file_batches(key), page INTEGER NOT NULL, row_position INTEGER NOT NULL,
  reference_position INTEGER NOT NULL, key TEXT REFERENCES directory_file_refs(key), source_json TEXT NOT NULL,
  PRIMARY KEY(batch,page,row_position,reference_position));
CREATE TABLE IF NOT EXISTS directory_file_attempts(
  attempt INTEGER PRIMARY KEY REFERENCES attempts(id), key TEXT NOT NULL UNIQUE REFERENCES directory_file_refs(key),
  batch TEXT NOT NULL REFERENCES directory_file_batches(key), source_json TEXT NOT NULL,
  request_sha256 TEXT NOT NULL, byte_limit INTEGER NOT NULL, bytes_used INTEGER,
  recheck INTEGER NOT NULL, interval_seconds REAL NOT NULL, wire_json TEXT);
CREATE INDEX IF NOT EXISTS directory_file_attempt_batch ON directory_file_attempts(batch);
"""


def require(ok, reason):
    if not ok:
        raise ValueError("directory_file_" + reason)


def is_sha(value):
    return isinstance(value, str) and bool(scans.SHA.fullmatch(value))


def exact_keys(value, required, optional=()):
    return type(value) is dict and set(required) <= value.keys() <= set(required) | set(optional)


def atom(value):
    return (type(value) is int and abs(value) < 2**53 or isinstance(value, str) and 0 < len(value) <= 512
            and value == value.strip() and not re.search(r"[\x00-\x1f\x7f]", value))


def limits(rule):
    return {name: rule["batch"].get(name, default) for name, default in DEFAULTS.items()}


def check(spec):
    rule = spec.directory_file
    require(exact_keys(rule, ("series", "review_sha256", "route", "action", "fields", "batch"))
            and is_sha(rule["review_sha256"]), "reviewed_contract_required")
    reject_secrets(rule)
    series = next((item for item in spec.directory_scans if item["name"] == rule["series"]), None)
    require(series and series.get("attachment_field") and not spec.documents, "source_series_required")
    fields = rule["fields"]
    require(exact_keys(fields, ("id", "name"), ("version", "version_review_sha256", "title", "published", "period_fields"))
            and all(scans.path(value) for key, value in fields.items() if key not in ("version_review_sha256", "period_fields"))
            and ("version" in fields) == ("version_review_sha256" in fields)
            and ("version" not in fields or is_sha(fields["version_review_sha256"])), "reference_fields_invalid")
    # The existing document projector accepts flat attachment ID/name fields.
    require(all("." not in fields[key] for key in ("id", "name")), "flat_reference_fields_required")
    if "period_fields" in fields:
        period = fields["period_fields"]
        require(exact_keys(period, ("year",), ("month", "day")) and ("day" not in period or "month" in period)
                and all(scans.path(value) for value in period.values()), "period_fields_invalid")
    action = rule["action"]
    require(exact_keys(action, ("root", "row", "control", "parent_attributes", "reference_attribute"), ("version_attribute",))
            and all(isinstance(action[key], str) and 0 < len(action[key]) <= 200 for key in ("root", "row", "control"))
            and type(action["parent_attributes"]) is list and len(action["parent_attributes"]) == len(series["id_fields"])
            and ("version_attribute" in action) == ("version" in fields), "native_control_invalid")
    attributes = [*action["parent_attributes"], action["reference_attribute"]]
    if "version_attribute" in action:
        attributes.append(action["version_attribute"])
    require(all(isinstance(value, str) and re.fullmatch(r"data-[a-z0-9_-]{1,62}", value) for value in attributes),
            "native_control_attributes_invalid")
    route = rule["route"]
    require(exact_keys(route, ("method", "path", "query"), ("json",)) and route["method"] in ("GET", "POST")
            and isinstance(route["path"], str) and re.fullmatch(r"/[A-Za-z0-9_/-]+(?:\.[A-Za-z0-9_-]+)?", route["path"])
            and "//" not in route["path"] and route["path"] != spec.request["path"]
            and (route["method"] == "POST" or "json" not in route), "route_invalid")
    params = [route["query"], route.get("json", {})]
    refs = {"{reference}", *("{parent%d}" % i for i in range(len(series["id_fields"])))}
    if "version" in fields:
        refs.add("{version}")
    require(all(type(block) is dict and all(scans.path(key) and "." not in key and atom(value)
                and (not isinstance(value, str) or not ({"{", "}"} & set(value)) or value in refs)
                for key, value in block.items()) for block in params)
            and any("{reference}" in block.values() for block in params), "exact_reference_parameters_required")
    batch = rule["batch"]
    require(exact_keys(batch, ("approval_sha256", "handoff_sha256", "scan", "references"), (*DEFAULTS, "first_attempt"))
            and all(is_sha(batch[key]) for key in ("approval_sha256", "handoff_sha256", "scan")), "batch_approval_required")
    require("first_attempt" not in batch or scans.integer(batch["first_attempt"], 1, 2**63-1), "first_attempt_invalid")
    cap = limits(rule)
    require(scans.integer(cap["max_references"], 1, 30) and scans.integer(cap["max_requests"], 1, 100)
            and scans.integer(cap["per_file_bytes"], 1, 128*MIB)
            and scans.integer(cap["total_bytes"], cap["per_file_bytes"], 512*MIB)
            and type(cap["interval_seconds"]) in (int, float) and 5 <= cap["interval_seconds"] <= 600
            and type(cap["timeout_seconds"]) in (int, float) and 1 <= cap["timeout_seconds"] <= 180,
            "limits_invalid")
    chosen = batch["references"]
    require(type(chosen) is list and 0 < len(chosen) <= cap["max_references"], "batch_references_invalid")
    positions = set()
    for ref in chosen:
        require(exact_keys(ref, ("position",), ("recheck_sha256",)) and type(pos := ref["position"]) is list
                and len(pos) == 3 and all(scans.integer(n, int(i == 0), 10000) for i, n in enumerate(pos))
                and tuple(pos) not in positions and ("recheck_sha256" not in ref or is_sha(ref["recheck_sha256"])),
                "batch_reference_invalid")
        positions.add(tuple(pos))


def approved(engine, enabled):
    gate = engine.gate_registration
    if not (gate.directory_file and gate.production_directory_files):
        return None
    receipt = engine.ledger.handoff()
    if not receipt or receipt["account_alias"] != engine.account_alias or receipt["province"] != engine.province.id:
        return None
    matches = [spec for spec in enabled if spec.id in gate.production_directory_files and spec.directory_file
               and spec.id in receipt["scope"] and spec.status == "enabled"
               and spec.directory_file["batch"]["handoff_sha256"] == receipt["receipt_sha256"]]
    require(len(matches) <= 1, "one_active_batch_required")
    return matches[0] if matches else None


@dataclass(frozen=True)
class Target:
    identity: TaskIdentity
    source: dict
    method: str
    path: str
    query: dict
    body: dict | None
    origin: str

    @property
    def key(self):
        return self.identity.key

    @property
    def request_sha(self):
        return scans.digest([self.origin, self.method, self.path, self.query, self.body])

    def matches_url(self, url, method):
        try:
            parsed = urlsplit(url)
            query = parse_qsl(parsed.query, keep_blank_values=True, strict_parsing=True, errors="strict",
                              max_num_fields=len(self.query))
        except (ValueError, UnicodeError):
            return False
        return (f"{parsed.scheme}://{parsed.netloc}" == self.origin and not parsed.fragment
                and parsed.path == self.path and method == self.method
                and len(query) == len(self.query) and dict(query) == self.query)

    def matches_body(self, body):
        if self.body is None:
            return body is None
        try:
            return canonical(json.loads(body, object_pairs_hook=scans.unique_object)) == canonical(self.body)
        except (ValueError, TypeError, RecursionError):
            return False


def project(engine, spec, plan, receipt, position, row, ref, row_proof):
    key, content_sha, _, hashes, ids = row_proof
    fields = spec.directory_file["fields"]
    raw_id = scans.value_at(ref, fields["id"])
    require(atom(raw_id) and all(atom(parent) for parent in ids), "native_id_unverified")
    native_version = scans.value_at(ref, fields["version"]) if "version" in fields else None
    require("version" not in fields or atom(native_version), "native_version_unverified")
    batch = spec.directory_file["batch"]
    reference = [plan.rule["attachment_field"], raw_id]
    logical = scans.digest([engine.province.id, engine.account_alias, spec.id, engine.province.origin, ids, reference])
    # Without a reviewed native version, each new observation is provisional.
    # Only an expressly approved recheck may spend that identity again.
    version = (["native", native_version] if native_version is not None else ["observed", plan.key, position])
    identity = TaskIdentity(engine.province.id, engine.account_alias, spec.id, {"kind": "snapshot", "anchor": "undated"},
                            {"origin": engine.province.origin, "parent": ids, "reference": reference, "version": version},
                            operation=OPERATION)
    title = str(paging.get_path(row, fields.get("title", "title")) or "")
    published = None
    # A directory's update timestamp is not publication evidence.
    value = paging.get_path(row, fields["published"]) if "published" in fields else None
    try:
        published = documents._published(value, "epoch_ms" if type(value) is int else "date")
        if published:
            scans.day(published)
    except (ValueError, OSError, OverflowError):
        published = None
    try:
        period, basis = documents.derive_period(row, title, [{"fields": fields["period_fields"]}]
                                                if fields.get("period_fields") else [], published)
        if basis == "record_fields":
            from .periods import parse
            parse({4: "year", 7: "month", 10: "day"}[len(period)], period)
    except (ValueError, KeyError):
        period, basis = "undated", "fields_unverified"
    # Map the name for candidate selection only. It never establishes format or version.
    name = documents._attachments({"refs": [ref]}, {"path": "refs", "id": fields["id"], "name": fields["name"]})[0]["name"]
    source = {"scan": plan.key, "coordinates": position, "page_sha256": receipt["sha256"], "page_path": receipt["path"],
              "page_attempt": receipt["attempt"], "row_key": key, "row_sha256": content_sha,
              "reference_sha256": hashes[position[2]], "logical_key": logical, "period": period,
              "period_basis": basis, "pdf_candidate": name.lower().endswith(".pdf"),
              "review_sha256": spec.directory_file["review_sha256"], "batch": batch["approval_sha256"]}
    variables = {"{reference}": raw_id, "{version}": native_version,
                 **{"{parent%d}" % i: val for i, val in enumerate(ids)}}
    route = spec.directory_file["route"]
    query = {k: str(variables.get(v, v)) for k, v in route["query"].items()}
    body = {k: variables.get(v, v) for k, v in route["json"].items()} if "json" in route else None
    return Target(identity, source, route["method"], route["path"], query, body, engine.province.origin)


def parent_page(engine, plan, number):
    ledger, db = engine.ledger, engine.ledger.db
    page = db.execute("SELECT * FROM directory_pages WHERE scan_key=? AND pass_no=1 AND page=? AND reason IS NULL",
                      (plan.key, number)).fetchone()
    require(page is not None, "parent_page_missing")
    attempt = db.execute("SELECT a.*,i.identity_key FROM attempts a JOIN attempt_identities i ON a.id=i.attempt_id "
                         "WHERE a.id=?", (page["attempt"],)).fetchone()
    request, config = plan.request(number)
    require(attempt and attempt["outcome"] == "success" and attempt["identity_key"] == plan.identity(engine, 1, number).key,
            "parent_identity_mismatch")
    raw, sha, proof = scans.retained(engine, plan, attempt, request)
    require(page["sha256"] == sha and Archive(engine.instance / "directory_original", engine.province.id).verify(dict(page)),
            "parent_sha_mismatch")
    viewed = json.loads(proof["ui_json"])
    _, rows, reason = scans.inspect_page(plan, raw, viewed, number, page["total"])
    require(reason is None and page["rows"] == len(rows), "parent_evidence_unverified")
    body = json.loads(raw, object_pairs_hook=scans.unique_object, parse_float=Decimal)
    config.update(frame=plan.spec.request["frame"], attachment_field=plan.rule["attachment_field"],
                  visible_ids=[item[4] for item in rows])
    return page, config, viewed, paging.get_path(body, config["records"]), rows


def targets(engine, spec):
    ledger, db = engine.ledger, engine.ledger.db
    rule = spec.directory_file
    batch = rule["batch"]
    if not ledger._table_exists("directory_scans"):
        return []
    scan = db.execute("SELECT * FROM directory_scans WHERE scan_key=? AND dataset=? AND series=? AND state IN ('pending','complete')",
                      (batch["scan"], spec.id, rule["series"])).fetchone()
    if scan is None:
        return []
    plan = scans.load_plan(scan)
    current = next(r for r in spec.directory_scans if r["name"] == rule["series"])
    require(scan["stream"] == scans.stream_key(engine, spec, current), "source_scan_mismatch")
    # A proven parent page can support a pilot even while the scan is still
    # collecting other pages. An incomplete scan cannot start new file work.
    available_pages = {row[0] for row in db.execute("SELECT page FROM directory_pages WHERE scan_key=? AND pass_no=1 "
                                                   "AND reason IS NULL", (plan.key,))}
    if not {item["position"][0] for item in batch["references"]} <= available_pages:
        return []
    if not ledger._table_exists("directory_file_batches"):
        db.executescript("BEGIN IMMEDIATE;\n" + SCHEMA + "\nCOMMIT;")
    batch_key = batch["approval_sha256"]
    registered = db.execute("SELECT * FROM directory_file_batches WHERE key=?", (batch_key,)).fetchone()
    contract_sha = scans.digest([engine.province.origin, spec.id, rule])
    require(registered is None or registered["contract_sha256"] == contract_sha, "approval_already_bound")
    chosen = {tuple(item["position"]): item for item in batch["references"]}
    if registered:
        if not byte_allowance(db, rule):
            return []
        chosen = {position: selection for position, selection in chosen.items()
                  if available_position(db, batch_key, position, "recheck_sha256" in selection)}
        if not chosen:
            return []
    available = []
    # A reused, already-proved scan brings its charged navigation, preparation,
    # reconciliation and any interleaved keeper requests into the batch budget.
    # Do not redo any of those actions to get a file onto the screen.
    first = db.execute("SELECT MIN(a.started_at) FROM attempts a WHERE a.dataset=? AND a.period=? "
                       "AND EXISTS(SELECT 1 FROM production_requests w WHERE w.attempt_id=a.id AND w.charged=1)",
                       (spec.id, plan.key)).fetchone()[0]
    require(first is not None, "parent_request_cost_unverified")
    if first_attempt := batch.get("first_attempt"):
        earlier = db.execute("SELECT started_at FROM attempts WHERE id=?", (first_attempt,)).fetchone()
        require(earlier is not None and engine.ledger.handoff()["granted_at"] <= earlier[0] <= first,
                "prerequisite_attempt_unverified")
        first = earlier[0]
    pages = {p for p, _, _ in chosen}
    occurrences = []
    for number in sorted(pages):
        receipt, config, view, rows, proofs = parent_page(engine, plan, number)
        indexed = {(p, r): digest for p, r, digest in db.execute(
            "SELECT row_position,reference_position,reference_sha256 FROM directory_references "
            "WHERE scan_key=? AND pass_no=1 AND page=?", (plan.key, number))}
        for row_pos, (row, proof) in enumerate(zip(rows, proofs)):
            for ref_pos, ref in enumerate(scans.references(row, plan.rule["attachment_field"])):
                position = (number, row_pos, ref_pos)
                require(indexed.get((row_pos, ref_pos)) == proof[3][ref_pos], "reference_index_mismatch")
                try:
                    target = project(engine, spec, plan, receipt, list(position), row, ref, proof)
                except ValueError:
                    target = None
                if registered is None:
                    occurrences.append((position, target))
                if position in chosen and target and target.source["pdf_candidate"]:
                    available.append((target, config, view, "recheck_sha256" in chosen[position]))
    if registered is None:
        with db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT INTO directory_file_batches VALUES(?,?,?,?,?)", (batch_key, contract_sha, spec.id, plan.key, first))
            for position, target in occurrences:
                if target:
                    db.execute("INSERT OR IGNORE INTO directory_file_refs(key,logical_key,dataset,version_kind) VALUES(?,?,?,?)",
                               (target.key, target.source["logical_key"], spec.id, target.identity.dimensions["version"][0]))
                source = target.source if target else {"scan": plan.key, "coordinates": position, "reason": "reference_fields_unverified"}
                db.execute("INSERT INTO directory_file_occurrences VALUES(?,?,?,?,?,?)",
                           (batch_key, *position, target.key if target else None, canonical(source).decode()))
    return [(target, config, view, recheck) for target, config, view, recheck in available
            if eligible(db, target.key, target.source["logical_key"], recheck)]


def available_position(db, batch, position, recheck):
    row = db.execute("SELECT r.key,r.logical_key,source_json FROM directory_file_occurrences o JOIN directory_file_refs r USING(key) "
                     "WHERE (o.batch,o.page,o.row_position,o.reference_position)=(?,?,?,?)", (batch, *position)).fetchone()
    return row and json.loads(row["source_json"])["pdf_candidate"] and eligible(db, row["key"], row["logical_key"], recheck)


def eligible(db, key, logical, recheck):
    rows = db.execute("SELECT r.*,a.attempt,a.recheck FROM directory_file_refs r LEFT JOIN directory_file_attempts a "
                      "USING(key) WHERE r.logical_key=?", (logical,)).fetchall()
    current = next((row for row in rows if row["key"] == key), None)
    if current is None or current["state"] != "pending" or current["attempt"] is not None:
        return False
    prior = [row for row in rows if row["attempt"] is not None]
    if any(row["state"] != "linked" for row in prior):
        return False
    if not prior or current["version_kind"] == "native" and all(r["version_kind"] == "native" for r in prior):
        return not recheck
    return recheck and not any(row["recheck"] for row in prior)


def byte_allowance(db, rule):
    cap, batch = limits(rule), rule["batch"]["approval_sha256"]
    used = db.execute("SELECT COUNT(*),COALESCE(SUM(COALESCE(bytes_used,byte_limit)),0) "
                      "FROM directory_file_attempts WHERE batch=?", (batch,)).fetchone()
    if used[0] >= cap["max_references"] or not request_slot(db, batch, cap["max_requests"]):
        return 0
    return min(cap["per_file_bytes"], cap["total_bytes"] - used[1])


def request_slot(db, batch, max_requests):
    first = db.execute("SELECT first_request_at,scan_key FROM directory_file_batches WHERE key=?", (batch,)).fetchone()
    if first is None:
        return False
    used = db.execute("SELECT COUNT(*) FROM production_requests w WHERE charged=1 AND (started_at>=? "
                      "OR EXISTS(SELECT 1 FROM directory_file_attempts f WHERE f.attempt=w.attempt_id AND f.batch=?) "
                      "OR EXISTS(SELECT 1 FROM attempts a WHERE a.id=w.attempt_id AND a.period=?))",
                      (first[0], batch, first[1])).fetchone()[0]
    return used < max_requests


def last_interval(ledger):
    if not ledger._table_exists("directory_file_attempts"):
        return 0
    row = ledger.db.execute("SELECT f.interval_seconds FROM directory_file_attempts f WHERE f.attempt=("
                            "SELECT attempt_id FROM production_requests WHERE charged=1 AND ended_at IS NOT NULL "
                            "ORDER BY ended_at DESC LIMIT 1)").fetchone()
    return row[0] if row else 0


def claim(ledger, attempt, identity, target, rule, recheck, byte_limit, interval, handoff):
    db = ledger.db
    batch = rule["batch"]["approval_sha256"]
    occurrence = db.execute("SELECT key,source_json FROM directory_file_occurrences WHERE (batch,page,row_position,reference_position)="
                            "(?,?,?,?)", (batch, *target.source["coordinates"])).fetchone()
    require(identity == target.identity and handoff and identity.dataset in handoff["scope"]
            and handoff["receipt_sha256"] == rule["batch"]["handoff_sha256"]
            and occurrence and tuple(occurrence) == (target.key, canonical(target.source).decode())
            and target.source["coordinates"] in [item["position"] for item in rule["batch"]["references"]]
            and eligible(db, target.key, target.source["logical_key"], recheck) and byte_limit == byte_allowance(db, rule) and byte_limit > 0,
            "claim_not_authorized")
    db.execute("INSERT INTO directory_file_attempts(attempt,key,batch,source_json,request_sha256,byte_limit,recheck,interval_seconds) "
               "VALUES(?,?,?,?,?,?,?,?)", (attempt, target.key, batch, occurrence["source_json"], target.request_sha,
                                          byte_limit, int(recheck), interval))


def verdict(status, media, payload, capture_reason):
    """Return the reference state and any shared protection reason."""
    protection = f"observation_http_{status}" if status in (401, 403, 412, 429) else None
    if capture_reason:
        return "rejected", capture_reason, protection
    text = ""
    if payload and not payload.startswith(b"%PDF-"):
        text = payload.decode("utf-8", "replace")
    if re.search(r"访问频繁|访问过于频繁|请求过于频繁|请求太频繁|稍后再试|too many requests", text, re.I):
        protection = protection or "observation_rate_limited"
    elif platform.AUTH_TEXT.search(text):
        protection = protection or "observation_business_unauthenticated"
    elif re.search(r"无权限|无权访问|未登录", text):
        protection = protection or "observation_business_denied"
    elif re.search(r"<input\b[^>]*\btype\s*=\s*['\"]?password\b", text, re.I):
        protection = protection or "production_auth_html"
    elif media == "text/html" or text.lstrip().lower().startswith(("<!doctype html", "<html")):
        protection = protection or "production_business_html"
    elif status >= 400:
        protection = protection or "observation_http_error"
    if not payload:
        return "rejected", "directory_file_empty", protection
    try:
        outcome = evaluate({"kind": "pdf"}, Response(status, media, payload))
        require(status == 200 and media not in (CAPTURE_TYPE, "application/json", "text/json") and not media.endswith("+json")
                and outcome.extension == ".pdf" and check_document(payload)["format"] == ".pdf"
                and pdf_footer(payload), "pdf_contract_rejected")
        if protection is None:
            return "linked", None, None
    except Fault as fault:
        protection = protection or {"auth": "observation_business_unauthenticated", "permission": "observation_business_denied",
                                    "rate_limit": "observation_rate_limited"}.get(fault.category)
        return "isolated", fault.code, protection
    except ValueError:
        pass
    return "isolated", "directory_file_pdf_contract_rejected", protection


def pdf_footer(payload):
    if not re.match(rb"%PDF-\d\.\d[\r\n]", payload):
        return False
    marker = re.search(rb"(?:^|[\r\n])startxref\s+(\d{1,12})\s+%%EOF[\t\r\n\f ]*\Z", payload[-2048:])
    if not marker:
        return False
    offset = int(marker[1])
    if offset < 9 or offset >= len(payload) - 10:
        return False
    table = payload[offset:offset + 1024]
    return bool(re.match(rb"xref[\t\r\n ]", table) or
                re.match(rb"\d+\s+\d+\s+obj\s*<<", table) and re.search(rb"/Type\s*/XRef\b", table))


def finish_unsent(ledger, attempt, target, reason, *, defer=False):
    db = ledger.db
    with db:
        db.execute("BEGIN IMMEDIATE")
        require(not db.execute("SELECT 1 FROM production_requests WHERE attempt_id=? AND charged=1", (attempt,)).fetchone(),
                "unsent_evidence_missing")
        ledger.not_sent(attempt, reason)
        if defer:
            db.execute("DELETE FROM directory_file_attempts WHERE attempt=?", (attempt,))
        else:
            db.execute("UPDATE directory_file_attempts SET bytes_used=0 WHERE attempt=?", (attempt,))
            db.execute("UPDATE directory_file_refs SET state='rejected',reason=? WHERE key=?", (reason, target.key))


def original_archive(engine):
    return Archive(engine.instance / "directory_file_original", engine.province.id)


def save_and_settle(engine, attempt, payload):
    archive = original_archive(engine)
    if payload:
        archive.store("blob", "sha256", payload, ".bin", acquisition=OPERATION)
    require(settle(engine, attempt, archive), "wire_receipt_missing")


def settle(engine, attempt, archive):
    ledger, db = engine.ledger, engine.ledger.db
    row = db.execute("SELECT f.*,r.dataset,a.outcome FROM directory_file_attempts f JOIN directory_file_refs r USING(key) "
                     "JOIN attempts a ON a.id=f.attempt WHERE f.attempt=?", (attempt,)).fetchone()
    if row is None or row["outcome"] != "pending" or row["wire_json"] is None:
        return False
    proof = json.loads(row["wire_json"])
    source = json.loads(row["source_json"])
    wire = db.execute("SELECT * FROM production_requests WHERE run=? AND sequence=?", (proof["run"], proof["sequence"])).fetchone()
    require(wire and wire["attempt_id"] == attempt and wire["charged"] == 1 and wire["ended_at"] is not None
            and wire["outcome"] in ("finished", "stopped") and wire["http_status"] == proof["http_status"]
            and (wire["method"], wire["path"]) == (proof["method"], proof["path"])
            and proof["request_sha256"] == row["request_sha256"] and 0 <= proof["bytes_received"] <= row["byte_limit"],
            "wire_receipt_mismatch")
    parent = engine.instance / "directory_original" / source["page_path"]
    require(parent.resolve().is_relative_to((engine.instance / "directory_original").resolve()) and parent.is_file()
            and hashlib.sha256(parent.read_bytes()).hexdigest() == source["page_sha256"], "parent_sha_mismatch")
    sha = proof["sha256"]
    if sha is not None:
        require(is_sha(sha), "original_sha_invalid")
        original = dict(sha256=sha, path=f"blob/sha256/{sha}.bin", size=proof["bytes_received"])
        path = archive.root / original["path"]
        require(path.is_file() and path.stat().st_size == original["size"] and archive.verify(original), "original_unverified")
    else:
        original = None
        require(proof["state"] == "rejected", "complete_original_required")
    receipt = canonical({"version": 1, "attempt": attempt, "dataset": row["dataset"], "reference_key": row["key"],
                         "source": source, "wire": proof, "original": original})
    path = archive.root / "receipts" / f"{attempt}.json"
    if path.exists():
        require(path.read_bytes() == receipt, "archive_receipt_mismatch")
    else:
        save_bytes(path, receipt)
    # The data and the independently addressed receipt precede the SQLite link.
    for directory in (path.parent, archive.root / "blob", archive.root, archive.root.parent):
        if directory.is_dir():
            fd = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("UPDATE directory_file_refs SET state=?,reason=?,sha256=? WHERE key=? AND state='pending'",
                   (proof["state"], proof["reason"], sha, row["key"]))
        db.execute("UPDATE directory_file_attempts SET bytes_used=? WHERE attempt=?", (proof["bytes_received"], attempt))
        ledger.finish(attempt, "success" if proof["state"] == "linked" else "failed",
                      http_status=proof["http_status"], reason=proof["reason"])
    return True


def recover(engine):
    ledger = engine.ledger
    if engine._lock_fd is None or not ledger._table_exists("directory_file_attempts"):
        return
    rows = ledger.db.execute("SELECT f.attempt FROM directory_file_attempts f JOIN attempts a ON a.id=f.attempt "
                             "WHERE a.outcome='pending' AND f.wire_json IS NOT NULL").fetchall()
    if rows:
        archive = original_archive(engine)
        for (attempt,) in rows:
            try:
                settle(engine, attempt, archive)
            except (OSError, ValueError, KeyError):
                pass  # Unverifiable attempts keep the ordinary startup hold.


def report(db, names):
    entries = []
    for name in sorted(names):
        counts = dict(linked=0, pending=0, isolated=0, rejected=0, unknown=0)
        shas = set()
        rows = db.execute("SELECT r.state,r.sha256,a.outcome FROM directory_file_refs r LEFT JOIN directory_file_attempts f USING(key) "
                          "LEFT JOIN attempts a ON a.id=f.attempt WHERE r.dataset=?", (name,)).fetchall()
        unverified = db.execute("SELECT COUNT(*) FROM directory_file_occurrences o JOIN directory_file_batches b ON b.key=o.batch "
                                "WHERE b.dataset=? AND o.key IS NULL", (name,)).fetchone()[0]
        if not rows and not unverified:
            continue
        for state, sha, outcome in rows:
            counts["unknown" if state == "pending" and outcome not in (None, "not_sent") else state] += 1
            if sha:
                shas.add(sha)
        entries.append({"dataset": name, **counts, "unverified_reference_occurrences": unverified,
                        "distinct_original_sha256": len(shas)})
    return entries
