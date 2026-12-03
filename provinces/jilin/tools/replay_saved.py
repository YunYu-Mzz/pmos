"""Read Jilin evidence by SHA; write private decoded rows and audit receipts.

This is an offline tool, not a collector: it has no browser/network imports,
does not write original evidence, and never advances DatasetSpec lifecycle.
"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import re
import sys

# A deployment has the package at its root, a checkout under pmos/.
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from pmos.adapters.jilin import (audit_rows, compare_table, decode, display_equal,
                                 publication_items)
from pmos.contracts import canonical
from pmos.faults import Fault


def read_hashed(root, reference, expected):
    path = root / reference
    if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(root.resolve()):
        raise ValueError("regular_in_root_evidence_required")
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError("saved_evidence_hash_mismatch")
    return raw


def private_json(path, value):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    data = canonical(value) + b"\n"
    # Each batch gets an immutable path; no original source path is written.
    with path.open("xb") as file:
        file.write(data)
        file.flush()
        os.fsync(file.fileno())
    path.chmod(0o600)
    return {"file": str(path), "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}


HEADERS = {
    "系统名称": "name", "机组名称": "name", "节点名称": "name", "断面名称": "name",
    "日期": "date", "月份": "date", "时段": "pointName", "有功值(MW)": "value",
    "有功预测值(MW)": "value", "价格": "value", "数值": "value", "意见": "value",
    "开始时间": "startTime", "结束时间": "endTime", "类型": "type",
    "预成交结果(MWh)": "value", "最大负荷预测值": "value",
    "主体名称": "title", "标题": "title", "更新时间": "operateDate",
    "上网电量": "energy", "电能量结算均价": "price", "实时市场交易均价": "ssprice"
}


def mapped_comparison(parsed, table):
    headers = table.get("headers") or []
    fields = {k for r in parsed.rows for k in r}
    columns = []
    for index, header in enumerate(headers):
        field = HEADERS.get(header)
        if parsed.semantic_state == "current_member_source_fields_only" and header == "主体名称":
            field = "sourceName"
        if field not in fields:
            # These are explicit alternate source names observed in Jilin
            # endpoints, not unit or field inference from numeric values.
            if header == "有功预测值(MW)" and "pointData" in fields:
                field = "pointData"
            elif header == "月份" and "month" in fields:
                field = "month"
            elif not parsed.rows:
                continue
            else:
                continue
        binding = {"field": field, "column": index}
        if field == "operateDate" and any(type(r.get(field)) in (int, float, Decimal) for r in parsed.rows):
            binding["format"] = "epoch_ms_date"
        elif field == "operateDate" and parsed.semantic_state == "current_member_source_fields_only":
            binding["format"] = "iso_datetime_date"
        columns.append(binding)
    if not columns:
        return {"source_rows": len(parsed.rows), "visible_data_rows": len(table.get("rows") or []),
                "row_count_match": len(parsed.rows) == len(table.get("rows") or []),
                "all_mapped_values_match": False, "mapped_columns": 0,
                "reason": "column_mapping_pending", "semantic_acceptance_complete": False}
    return compare_table(parsed.rows, table, columns)


def portal_pairs(root):
    result = {}
    latest = {}
    file = root / "evidence/observe.jsonl"
    for line in file.read_text().splitlines():
        item = json.loads(line)
        event = item.get("event")
        path = tuple(item.get("menu_path") or [])
        if event == "observe_armed":
            latest = {}
        if event == "business_snapshot":
            latest[path] = item
        if event not in ("data_snapshot", "supplement_snapshot") or path not in latest:
            continue
        reference = item.get("file") if event == "data_snapshot" else item.get("snapshot_file")
        sha = item.get("sha256") if event == "data_snapshot" else item.get("snapshot_sha256")
        if not reference:
            continue
        snapshot = root / reference
        if not snapshot.is_file():
            continue
        raw = snapshot.read_bytes()
        actual = hashlib.sha256(raw).hexdigest()
        if sha and sha != actual:
            continue
        value = json.loads(raw)
        result.setdefault(path, []).append({"sha256": latest[path].get("sha256"), "snapshot": value,
            "snapshot_sha256": actual, "snapshot_file": reference,
            "purpose": item.get("purpose"), "at": item.get("at")})
    return result


def replay(spec, root, output, pairs):
    source = spec["source"]
    contract = source["decoder_contract"]
    replays = []
    parsed_by_sha = {}
    for reference in source["originals"]:
        sha = reference["sha256"]
        if sha in parsed_by_sha:
            continue
        file = reference.get("file") or f"evidence/snapshots/raw/{sha}.bin"
        raw = read_hashed(root, file, sha)
        try:
            parsed = decode(raw, {**contract, "source_sha256": sha})
            parsed_by_sha[sha] = parsed
            expected = json.loads(raw, parse_float=Decimal)["data"]
            native = expected.get("records", expected.get("list"))
            native = [] if native is None and expected.get("total") == 0 else native
            numeric_fields = [key for key in {k for row in parsed.rows for k in row}
                              if key not in {"id", "guid", "informationId", "operateDate", "createTime", "updateTime",
                                             "marketId", "informationTypeId", "uploadDepartmentId"}]
            artifact = {"source_sha256": sha, "rows": parsed.rows, "summary": parsed.summary(),
                        "audit": audit_rows(parsed.rows, numeric_fields), "website_requests": 0}
            if contract["shape"] == "publication_page":
                artifact["attachment_candidates"] = publication_items(parsed.rows)
                artifact["attachment_candidates_are_download_attempts"] = False
            receipt = private_json(output / spec["id"] / (sha + ".parsed.json"), artifact)
            replays.append({"source_sha256": sha, "result": "decoded", "rows": len(parsed.rows),
                "source_rows_byte_semantics_preserved": canonical(native) == canonical(parsed.rows),
                "first_row_preserved": canonical(native[0]) == canonical(parsed.rows[0]) if native else not parsed.rows,
                "last_row_preserved": canonical(native[-1]) == canonical(parsed.rows[-1]) if native else not parsed.rows,
                "pagination": parsed.pagination, "unit": parsed.unit,
                "cell_audit_sha256": hashlib.sha256(canonical(artifact["audit"])).hexdigest(),
                "attachment_references": len(artifact.get("attachment_candidates", [])), "parsed": receipt})
        except (Fault, ValueError, KeyError, TypeError) as exc:
            replays.append({"source_sha256": sha, "result": "rejected", "code": getattr(exc, "code", type(exc).__name__)})
    comparisons = []
    fixed = source.get("snapshot")
    if fixed:
        try:
            snapshot = json.loads(read_hashed(root, fixed["file"], fixed["sha256"]))
            tables = (snapshot.get("survey") or snapshot).get("tables") or []
            chosen = parsed_by_sha.get(source.get("primary_sha256"))
            if chosen and tables:
                comparisons.append({"source_sha256": source["primary_sha256"], "snapshot_sha256": fixed["sha256"],
                    **mapped_comparison(chosen, tables[0])})
            # Native publication results deliberately differ in attachment
            # representation/content. Compare fields proved by the UI only.
        except (ValueError, KeyError, Fault):
            comparisons.append({"snapshot_sha256": fixed.get("sha256"), "result": "snapshot_binding_rejected"})
    path = tuple(source["menu_path"])
    if source.get("alias_of"):
        path = tuple(source.get("alias_source_menu_path") or path)
    for pair in pairs.get(path, []):
        chosen = parsed_by_sha.get(pair["sha256"])
        tables = pair["snapshot"].get("tables") or []
        if chosen is not None and tables:
            comparisons.append({"source_sha256": pair["sha256"], "snapshot_sha256": pair["snapshot_sha256"],
                **mapped_comparison(chosen, tables[0])})
    images = []
    for image in source.get("screenshots") or []:
        try:
            read_hashed(root, image["file"], image["sha256"])
            images.append({"kind": image["kind"], "sha256": image["sha256"], "hash_match": True})
        except (ValueError, FileNotFoundError):
            images.append({"kind": image["kind"], "sha256": image["sha256"], "hash_match": False})
    return {"id": spec["id"], "status": "candidate", "official_attempt_id": None, "replays": replays,
        "decoded_originals": sum(r["result"] == "decoded" for r in replays),
        "rejected_originals": sum(r["result"] != "decoded" for r in replays), "comparisons": comparisons,
        "matching_saved_tables": sum(c.get("all_mapped_values_match") is True for c in comparisons),
        "mismatching_row_counts": sum(c.get("row_count_match") is False for c in comparisons),
        "screenshots": images, "unit_state": "original_ui_headers_retained_no_unit_inference",
        "sum_state": "per_field_arithmetic_in_private_audit_not_semantic_total_acceptance",
        "null_zero_state": "original_fields_and_missing_keys_preserved",
        "boundary_status": "offline_saved_evidence_only_online_pending", "website_requests": 0}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--specs", type=Path, required=True)
    parser.add_argument("--batch", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    if args.output.exists():
        raise SystemExit("immutable_replay_output_already_exists")
    args.output.mkdir(mode=0o700, parents=True)
    pairs = portal_pairs(args.root)
    specs = [json.loads(p.read_text()) for p in sorted(args.specs.glob("*.json"))]
    specs = [s for s in specs if s.get("source", {}).get("batch") == args.batch]
    if not specs:
        raise SystemExit("batch_has_no_specs")
    result = {"schema": "jilin-offline-batch-replay/1", "batch": args.batch,
        "at": datetime.now().astimezone().isoformat(), "website_requests": 0,
        "results": [replay(s, args.root, args.output, pairs) for s in specs]}
    private_json(args.output / "receipt.json", result)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
