"""Dated list evidence for scopes that bind more than one native control."""
from dataclasses import dataclass, replace
import hashlib
import json
import re
import sqlite3

from .browser.observation import save_bytes
from .contracts import canonical
from .ledger import OPTION_LIST_EMPTY, OPTION_NOT_LISTED
from .production_accounting import (REQUEST_EVIDENCE_MISMATCH, _unique_json_fields, completed_option_list, option_list_source_fields,
                                    option_list_source_reference, option_list_values, witnessed_option_list_source)
from .production_option_retry import witnessed_source
from .province_registry import NAVIGATION_KEY, OPTION_LIST_EMPTY_FAULT, OPTION_NOT_LISTED_FAULT


MULTI_OPTION_LIST_SOURCES = """
CREATE TABLE IF NOT EXISTS production_option_list_deferral_sources(
    attempt_id INTEGER NOT NULL REFERENCES production_option_list_deferrals(attempt_id),
    scope_field TEXT NOT NULL, request_run TEXT NOT NULL, request_sequence INTEGER NOT NULL,
    response_sha256 TEXT NOT NULL, mount_generation TEXT NOT NULL, menu_sha256 TEXT NOT NULL,
    PRIMARY KEY(attempt_id,scope_field))
"""
SOURCE_TABLE = "production_option_list_deferral_sources"
_CHANNEL_TARGETS = {
    "HL022": "/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport023",
    "HL030": "/px-dif-settlement-infpubquery/pdbljReportController/pdbljReport031",
}


def _channel_lists(binding, target_path, period, scope):
    if _CHANNEL_TARGETS.get(binding.get("dataset")) != target_path or scope.keys() != {"corridor", "dataType"}:
        return {}
    body = {"date": period, "mdate": period, "corridor": None, "dataType": None}
    return {
        "dataType": {"path": target_path + "DataTypeList", "valueField": "data_type", "matchRequestBody": body},
        "corridor": {"path": target_path + "CorridorList", "valueField": "corridor",
                     "matchRequestBody": {**body, "dataType": scope["dataType"]}},
    }


def dated_option_lists(binding, target_path, period, scope):
    """A list contract states its exact native POST body, including other filters."""
    native = _channel_lists(binding, target_path, period, scope)
    if "dateOptionLists" in binding:
        lists = binding["dateOptionLists"]
    else:
        lists = native
        if not lists:
            return {}
    invalid = "production_multi_option_list_binding_invalid"
    if not isinstance(lists, dict) or len(scope) < 2 or lists.keys() != scope.keys():
        raise ValueError(invalid)
    configs = {}
    for key, list_spec in sorted(lists.items()):
        if not isinstance(list_spec, dict) or list_spec.keys() != {"path", "valueField", "matchRequestBody"}:
            raise ValueError(invalid)
        path, field, body = (list_spec[name] for name in ("path", "valueField", "matchRequestBody"))
        if (not isinstance(path, str) or not re.fullmatch(r"/[a-zA-Z0-9_/.-]+", path)
                or path.startswith("//") or path == target_path or path in configs
                or not isinstance(field, str) or not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]*", field)
                or not isinstance(body, dict)):
            raise ValueError(invalid)
        dates = body.keys() & {"date", "mdate"}
        if (not dates or any(body[name] != period for name in dates)
                or any(value is not None and not isinstance(value, str) for value in body.values())
                or any(body[name] is not None and body[name] != scope[name] for name in body.keys() & scope.keys())):
            raise ValueError(invalid)
        bodies = (body,)
        if (reviewed := native.get(key)) and path == reviewed["path"]:
            bound = reviewed["matchRequestBody"]
            bodies = (bound, {**bound, "dataType": None}) if key == "corridor" else (bound,)
            if field != reviewed["valueField"] or body not in bodies:
                raise ValueError(invalid)
        # Hash the exact body used by the page. Only the null form can be
        # used for another type, and the original typed hash stays reviewable.
        bindings = {hashlib.sha256(canonical({"scope_field": key, "request_body": candidate})).hexdigest(): candidate
                    for candidate in bodies}
        configs[path] = {"path": path, "period": period, "field": field, "value": scope[key],
                         "scope_field": key, "bindings": bindings,
                         "accept_leaf": bool(reviewed and path == reviewed["path"])}
    return configs


def _retained_body(instance, digest):
    if not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
        raise ValueError(REQUEST_EVIDENCE_MISMATCH)
    path = instance / "evidence" / digest
    if path.resolve() != path or not path.is_file():
        raise ValueError(REQUEST_EVIDENCE_MISMATCH)
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError(REQUEST_EVIDENCE_MISMATCH)
    return raw


@dataclass(frozen=True)
class ListSource:
    wire: sqlite3.Row
    mount: object
    config: dict
    payload: bytes
    values: tuple[str, ...]
    digest: str
    start: int
    stage: str | None

    def fields(self):
        return option_list_source_fields(self.config, self.digest, empty=not self.values)


@dataclass(frozen=True)
class ListRoute:
    request: object
    sequence: int
    config: dict
    frame_changes: int
    stage: str | None


def missing_options(sources):
    """An empty roster takes precedence and supplies the primary receipt."""
    for source in sources:
        if not source.values:
            return OPTION_LIST_EMPTY_FAULT, OPTION_LIST_EMPTY, source
    return OPTION_NOT_LISTED_FAULT, OPTION_NOT_LISTED, sources[0]


class MultiOptionLists:
    """Track the latest proved list on each path, within one mounted day."""

    def __init__(self, gate):
        self.gate = gate
        self.context = self.mount = self.start = None
        self.configs = {}
        self.sources = {}
        self.routes = {}
        self.staged = {}

    def invalidate(self):
        self.mount = None
        self.sources.clear()
        self.end()

    def end(self):
        self.routes.clear()
        self.staged.clear()

    def begin(self, request, start):
        configs = request.get("_production_multi_option_lists", {}) if request else {}
        context = (request["_production_collecting_dataset"], request["frame"], request["path"],
                   request[NAVIGATION_KEY]["menu_sha256"],
                   tuple((path, config["period"]) for path, config in configs.items())) if configs else None
        if context != self.context or start is None:
            self.invalidate()
        self.context, self.configs, self.start = context, configs, start
        self.end()

    def bind(self, mount, *, date_matches):
        if self.mount is not mount or not date_matches:
            self.sources.clear()
        self.mount = mount
        self.routes.clear()
        staged, self.staged = self.staged, {}
        gate = self.gate
        if date_matches:
            for route, source in staged.values():
                if (route.request.frame is mount.frame and route.frame_changes == gate._frame_changes
                        and source.wire["attempt_id"] == gate.attempt):
                    self._publish(source)

    def track(self, request, path, sequence):
        config = self.configs.get(path)
        gate = self.gate
        if not config:
            return
        # An incomplete, stale or otherwise unproved replacement supersedes
        # the previous list just as a successful replacement does.
        self.routes.pop(path, None)
        self.sources.pop(path, None)
        self.staged.pop(path, None)
        if (gate.closed or gate.refusal or gate.operation is not None or gate.attempt is None or self.start is None
                or request.method != "POST" or request.url != gate.origin + path):
            return
        frame = request.frame
        if gate.stage == "leaf":
            if (not config["accept_leaf"] or gate.navigation_request.get("_production_multi_option_lists") is not self.configs
                    or frame.page != gate.page or not gate.navigation_registration.same_route(
                    frame.url, gate.navigation_request["frame"], gate.origin)):
                return
        elif gate.stage is not None or self.mount is None or frame is not self.mount.frame:
            return
        try:
            body = json.loads(request.post_data, object_pairs_hook=_unique_json_fields)
        except (TypeError, ValueError, RecursionError):
            return
        for digest, candidate in config["bindings"].items():
            if body == candidate:
                self.routes[path] = ListRoute(request, sequence, {**config, "binding_sha256": digest},
                                              gate._frame_changes, gate.stage)
                break

    def request_fields(self, sequence):
        for route in self.routes.values():
            if sequence == route.sequence:
                return {**(self.mount.fields() if route.stage is None else {}),
                        "option_list_period": route.config["period"],
                        "option_list_binding_sha256": route.config["binding_sha256"]}
        return {}

    def remember(self, request, path, status, payload):
        route = self.routes.get(path)
        gate = self.gate
        if not route or route.request is not request:
            return
        del self.routes[path]
        if (status != 200 or gate.closed or gate.refusal or gate.stage != route.stage
                or gate._frame_changes != route.frame_changes):
            return
        values = option_list_values(payload, route.config["field"], allow_empty=True, strict=True)
        wire = completed_option_list(gate.engine.ledger.db, gate.attempt, path, gate.log.run, route.sequence)
        if values is None or wire is None:
            return
        source = ListSource(wire, self.mount, route.config, payload, tuple(values), hashlib.sha256(payload).hexdigest(),
                            self.start, route.stage)
        if route.stage == "leaf":
            self.staged[path] = route, source
        else:
            self._publish(source)

    def _publish(self, source):
        gate, digest, payload = self.gate, source.digest, source.payload
        retained = gate.instance / "evidence" / digest
        if not retained.exists():
            save_bytes(retained, payload)
        elif _retained_body(gate.instance, digest) != payload:
            raise ValueError(REQUEST_EVIDENCE_MISMATCH)
        gate.record("production_option_list_source", sequence=source.wire["sequence"], **self.mount.fields(),
                    **source.fields(), **({"option_list_source_stage": source.stage} if source.stage else {}))
        self.sources[source.config["path"]] = replace(source, mount=self.mount)

    def missing(self):
        """Return the complete set of sources if it proves this scope absent."""
        if not self.mount or not self.configs or self.configs.keys() != self.sources.keys():
            return ()
        missing = False
        for path, config in self.configs.items():
            source = self.sources[path]
            binding = source.config["binding_sha256"]
            if (source.mount is not self.mount
                    or binding not in config["bindings"]
                    or source.fields() != option_list_source_fields(
                        {**config, "binding_sha256": binding}, source.digest, empty=not source.values)):
                return ()
            missing |= config["value"] not in source.values
        return tuple(self.sources[path] for path in self.configs) if missing else ()

    def _checked(self, sources):
        for source in sources:
            try:
                wire = source.wire
                valid = (completed_option_list(self.gate.engine.ledger.db, wire["attempt_id"], wire["path"],
                                               wire["run"], wire["sequence"]) == wire
                         and _retained_body(self.gate.instance, source.digest) == source.payload
                         and witnessed_option_list_source(self.gate.instance, wire, source.config, source.digest,
                             start=source.start, empty=not source.values, stage=source.stage))
                if valid and wire["attempt_id"] != self.gate.attempt:
                    db = self.gate.engine.ledger.db
                    attempt = db.execute("SELECT kind FROM attempts WHERE id=?", (wire["attempt_id"],)).fetchone()
                    valid = attempt is not None and (attempt["kind"] == "collect" or attempt["kind"] == "probe"
                        and witnessed_source(db, wire, self.context[0], source.config["period"], self.context[2], source.digest))
            except (OSError, ValueError, sqlite3.Error):
                valid = False
            if not valid:
                self.sources.pop(source.config["path"], None)
                return ()
        return sources

    def checked_missing(self):
        return self._checked(self.missing())

    def checked_nonempty(self):
        # Apply the same binding, mount and journal checks as for a missing
        # choice, but require every fresh list to contain real options.
        if not self.mount or not self.configs or self.configs.keys() != self.sources.keys():
            return ()
        sources = tuple(self.sources[path] for path in self.configs)
        if any(source.mount is not self.mount or not source.values or source.wire["attempt_id"] != self.gate.attempt
               or source.config["binding_sha256"] not in self.configs[source.config["path"]]["bindings"]
               for source in sources):
            return ()
        return self._checked(sources)

    def record_reuse(self, sources, target_path):
        gate = self.gate
        for source in sources:
            if source.wire["attempt_id"] != gate.attempt:
                gate.record("production_option_list_reused", **source.mount.fields(),
                            **source.fields(),
                            **option_list_source_reference(source.wire))
                if not witnessed_option_list_source(gate.instance, source.wire, source.config, source.digest,
                        start=source.start, reused_by=gate.attempt, empty=not source.values,
                        target_path=target_path, stage=source.stage):
                    return False
        return True


def review_multi_option_lists(db, instance, attempt, configs, entry, rows, *, reason, menu_sha256):
    """Verify every saved list, its wire row and its mount before reopening."""
    invalid = REQUEST_EVIDENCE_MISMATCH
    by_field = {row["scope_field"]: row for row in rows}
    if not configs or by_field.keys() != {config["scope_field"] for config in configs.values()}:
        raise ValueError(invalid)
    mounts = {(row["mount_generation"], row["menu_sha256"]) for row in rows}
    if len(mounts) != 1:
        raise ValueError(invalid)
    mount, = mounts
    if mount[1] != menu_sha256:
        raise ValueError(invalid)
    if len({row["request_run"] for row in rows}) != 1:
        raise ValueError(invalid)
    receipts, missing, empty = {}, False, []
    for path, config in configs.items():
        field = config["scope_field"]
        row = by_field[field]
        coordinate = row["request_run"], row["request_sequence"]
        digest = row["response_sha256"]
        fact = db.execute("SELECT attempt_id FROM production_requests WHERE run=? AND sequence=?", coordinate).fetchone()
        wire = completed_option_list(db, fact["attempt_id"], path, *coordinate) if fact else None
        source = db.execute("SELECT * FROM attempts WHERE id=?", (wire["attempt_id"],)).fetchone() if wire else None
        if (not source or source["id"] > attempt["id"] or source["finished_at"] is None
                or (source["dataset"], source["period"]) != (attempt["dataset"], attempt["period"])
                or not (source["kind"] == "collect" or source["kind"] == "probe" and witnessed_source(
                    db, wire, attempt["dataset"], attempt["period"], entry["target_path"], digest))
                or not source["started_at"] <= wire["started_at"] <= wire["ended_at"] <= source["finished_at"]):
            raise ValueError(invalid)
        reused = source["id"] != attempt["id"]
        if db.execute("SELECT 1 FROM production_requests WHERE attempt_id=? AND path=? "
                      "AND (run<>? OR sequence>?) LIMIT 1", (attempt["id"], path, *coordinate)).fetchone():
            raise ValueError(invalid)
        values = option_list_values(_retained_body(instance, digest), config["field"], allow_empty=True, strict=True)
        if (values is None or reused and source["finished_at"] > attempt["started_at"]
                or not witnessed_option_list_source(instance, wire, config, digest, empty=not values, expected_mount=mount,
                    reused_by=attempt["id"] if reused else None, target_path=entry["target_path"])):
            raise ValueError(invalid)
        missing |= config["value"] not in values
        receipts[field] = {**option_list_source_reference(wire), "response_sha256": digest}
        if not values:
            empty.append(field)
    head = receipts[empty[0]] if empty else next(iter(receipts.values()))
    if (not missing or reason != (OPTION_LIST_EMPTY if empty else OPTION_NOT_LISTED)
            or (head["source_run"], head["source_sequence"], head["response_sha256"]) != (
                entry["request_run"], entry["request_sequence"], entry["response_sha256"])):
        raise ValueError(invalid)
    return receipts
