"""Synthetic sampling profiles, decoder and browser transport; no website or secrets."""
import asyncio
import hashlib
import json
from pathlib import Path
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

from pmos.contracts import ParsedArtifact
from pmos.faults import Fault
from pmos.province import Province
from pmos.sampling import load_plan
from pmos.spec import DatasetSpec
from observation_helpers import Page, Request, Response, Route


def decode(raw, contract):
    data = json.loads(raw)["data"]
    if contract.get("request_page") != data["current"]:
        raise Fault("fixture_page_mismatch", "site_data")
    return ParsedArtifact(data["records"], not data["records"], {"page": data["current"], "selected_page_complete": True,
                                                               "all_pages_verified": False})


def decode_pages(pages, contract):
    rows = [row for page in pages for row in json.loads(page["raw"])["data"]["records"]]
    return ParsedArtifact(rows, not rows, {"received_pages": len(pages), "all_pages_verified": len(pages) == 2})


DECODER = SimpleNamespace(decode=decode, decode_pages=decode_pages)


def profile(root, *, pages=(1, 2), scoped=False, coverage_fixture=False, origin="https://example.invalid"):
    root = Path(root)
    directory = root / "provinces/jilin"
    (directory / "datasets").mkdir(parents=True)
    (directory / "province.json").write_text(json.dumps({"id": "jilin", "name": "合成抽样省",
        "origin": origin, "release": {"mode": "sampling"},
        "policy": {"response_interval_seconds": 0.2, "request_timeout_seconds": 10}}))
    from pmos.production_jilin_filter_coverage import option_id

    filter_option = option_id("fixture", 1, {"label": "Choice 0", "value": 0})
    dimensions = ({"filter_1": filter_option} if coverage_fixture else {"station": "synthetic-A"}) if scoped else {}
    args = ["{date}", 1, 1]
    prepare = {"prepare": [{"script": "jilin_bind_query", "args": {"filterScope": "{scope}"}}]} if coverage_fixture else {}
    if coverage_fixture:
        scripts = directory / "scripts"
        scripts.mkdir()
        (scripts / "jilin_bind_query.js").write_text("() => true\n")
    spec = DatasetSpec("fixture", "合成抽样", "candidate", {"kind": "day", "start": "2026-01-01", "end": "today"},
        {"transport": "component", "method": "POST", "path": "/sample-data", "frame": origin, "component": "Fixture",
         "call": "__pmosJilinQuery" if coverage_fixture else "query", "args": args, "existing_frame_only": True, **prepare,
         "pagination": {"page": "args.1", "page_size": 1, "first_page": 1, "records": "data.records", "total": "data.total"}},
        {"kind": "json"}, scopes=[dimensions] if scoped else [],
        source={"decoder_contract": {"kind": "json", "shape": "mybatis_page"},
                **({"native_filter_request_binding": {"filter_1": "synthetic"}} if coverage_fixture else {})})
    spec.save(directory / "datasets/fixture.json")
    other = DatasetSpec("outside", "范围外合成规格", "candidate", spec.period,
                        {key: "/outside" if key == "path" else value for key, value in spec.request.items()
                         if key != "prepare"}, spec.response, source=spec.source)
    other.save(directory / "datasets/outside.json")
    tasks = root / "tasks.json"
    tasks.write_text(json.dumps({"version": 1, "tasks": [{"dataset": "fixture", "period": "2026-01-19",
        "dimensions": dimensions, "page": page} for page in pages]}))
    province = Province.load("jilin", root / "provinces")
    return province, tasks


def plan(province, path):
    return load_plan(province, path, hashlib.sha256(path.read_bytes()).hexdigest(), "fixture-account")


@asynccontextmanager
async def fake_guard(page, gate):
    yield


class Native:
    def __init__(self, page, province, *, companion=False, hold=False, before_send=None,
                 status=200, payload_status=0, outside=False, pre_cancel=False, empty=False, companion_cancel=False,
                 total=2):
        self.page, self.province = page, province
        self.companion, self.hold, self.before_send = companion, hold, before_send
        self.status, self.payload_status = status, payload_status
        self.outside, self.pre_cancel, self.empty, self.companion_cancel = outside, pre_cancel, empty, companion_cancel
        self.total = total
        self.page.page = self.page
        self.calls = []
        self.routes = []
        self.tasks = []
        self.gate = None

    def factory(self, page, province, gate):
        self.gate = gate
        return self

    async def invoke(self, request):
        self.calls.append(request)
        page = request["args"][1]
        paths = ["/dictionary"] if self.companion else []
        paths += ["/outside", request["path"]] if self.outside else [request["path"]]
        self.gate.expect(self.page, request)
        for path in paths:
            answer = Response(status=self.status, payload={"status": self.payload_status,
                "data": {"records": [] if self.empty else [{"value": page}],
                         "total": 0 if self.empty else self.total, "current": page, "size": 1}}, hold=self.hold)
            answer.headers = {"content-type": "application/json"}
            native_request = Request(self.province.origin + path, body={"page": page}, response=answer)
            native_request.frame = self.page
            if self.pre_cancel or (self.companion_cancel and path == "/dictionary"):
                native_request.failure = "net::ERR_ABORTED"
            route = Route(native_request, before=self.before_send)
            self.routes.append(route)
            self.tasks.append(asyncio.create_task(self.page.context.handler(route)))
        await asyncio.sleep(0)


def browser(province, **kwargs):
    page = Page()
    driver = SimpleNamespace(stop=AsyncMock())
    native = Native(page, province, **kwargs)
    attach = AsyncMock(return_value=(driver, page))
    return attach, native, driver, page
