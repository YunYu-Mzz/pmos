"""Rebuild the non-sensitive menu inventory from a retained Jibei installation."""
from __future__ import annotations

from collections import Counter
from hashlib import sha256
import json
from pathlib import Path

from ..province import PROVINCES

ORIGIN = "https://pmos.jibei.sgcc.com.cn"
INVENTORY = PROVINCES / "jibei" / "inventory.json"


def build_inventory(root: Path) -> dict:
    refs = {}

    def read(name):
        p = root / name
        if p.resolve() != root.resolve() / name or not p.is_file() or p.stat().st_size > 4 * 1024**2:
            raise ValueError("bounded_local_metadata_required")
        raw = p.read_bytes()
        refs[name] = sha256(raw).hexdigest()
        return json.loads(raw)

    catalog = read("config/dataset_catalog.json")
    registry = read("config/adapter_registry.json")
    leaves = read("state/menu_bindings.json")["leaves"]
    if catalog["origin"] != ORIGIN or registry["origin"] != ORIGIN or registry["marketId"] != "PHBJB":
        raise ValueError("jibei_origin_or_market_changed")
    expected = {f"JB{n:03d}" for n in range(1, 183)}
    menus = {m["guid"]: m for m in leaves}
    original = {r["id"]: r for r in registry["entries"]}
    sources = catalog["datasets"]
    if (len(leaves) != len(menus) or len(menus) != 182 or len(sources) != 182
            or len(registry["entries"]) != 182 or original.keys() != expected
            or {s["id"] for s in sources} != expected or {s["menu_guid"] for s in sources} != menus.keys()):
        raise ValueError("jibei_menu_set_changed")
    entries = []
    for s in sorted(sources, key=lambda row: row["id"]):
        key, guid = s["id"], s["menu_guid"]
        m, old, c = menus[guid], original[key], s["code_contract"]
        if old["menuGuid"] != guid or s["title"] != m["label"]:
            raise ValueError("jibei_menu_binding_changed")
        entries.append(dict(id=key, title=s["title"], menu=guid, info_code=m.get("infoCode"),
                            family=c["family"], component=c["component"], path=s["native_path"],
                            page_size=s["page_size"], historical_status=s["status"]))
    return {"province": "jibei", "sources_sha256": refs, "entries": entries}


def summary(inventory):
    rows = inventory["entries"]
    return {"province": "jibei", "menus": len(rows), "families": dict(Counter(x["family"] for x in rows)),
            "with_retained_path": sum(x["path"] is not None for x in rows),
            "legacy_status_counts": dict(Counter(x["historical_status"] for x in rows)), "dispatch_allowed": False}


def catalog():
    return {x["id"]: x for x in json.loads(INVENTORY.read_bytes())["entries"]}


def first_page_specs(inventory_path=INVENTORY):
    """Candidate specs for the old standard menu action; special routes stay separate."""
    from ..adapters.jibei import BASE, MEMBERS
    from ..spec import DatasetSpec

    specs = {}
    for s in json.loads(inventory_path.read_bytes())["entries"]:
        if (s["family"] not in {"publication", "members"} or s["id"] == "JB091"
                or s["historical_status"] not in {"queue_verified","empty_sample","terminal_verified"}
                or not s["info_code"] or type(s["page_size"]) != int):
            continue
        code = s["info_code"]
        if s["family"] == "members":
            route = MEMBERS
        else:
            tab = bool({"jyjgJbxx","dwqyjbxx_flb"}.intersection(code.split(",")))
            route = BASE + ("getDataJY" if tab else "getDataJykstzgk" if code == "jyjg_jykstzgk" else "getData")
        if route != s["path"]:
            continue
        args = {k:s[k] for k in ("menu", "title", "component", "info_code")}
        body_match = {"data.marketId":"PHBJB", "pageInfo.pageNum":1, "pageInfo.pageSize":s["page_size"]}
        if s["family"] == "publication":
            body_match["data.menuId"] = s["menu"]
        else:
            body_match["data.infoCode"] = code
        spec = DatasetSpec(s["id"], s["title"], "candidate", {"kind":"snapshot"},
                {"method":"POST", "path":route, "transport":"component",
                 "frame":"/pxf-settlement-outnetpub/columnHomeLeftMenuNew",
                 "required_native_body":body_match, "existing_frame_only":True,
                 "prepare":[{"script":"bind_jibei_menu","args":args}],
                 "component":"chAside", "match":{"__pmosJibeiBound":s["menu"], "marketAside":"PHBJB"},
                 "call":"__pmosJibeiFirstPage","args":[s["menu"]]},
                {"kind":"jibei_page","family":s["family"],"page":1,"page_size":s["page_size"]},
                source={"menu_guid":s["menu"],"legacy_status":s["historical_status"],"qualification":"offline_only"})
        spec.check()
        specs[s["id"]] = spec
    return specs
