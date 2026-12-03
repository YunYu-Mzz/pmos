#!/usr/bin/env python3
"""Publish a read-only Jilin production snapshot to its existing Feishu report."""

import argparse
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
from statistics import median
import subprocess
import sys
from urllib.parse import urlsplit
import uuid
import xml.etree.ElementTree as ET


DOC_ID = "Sjl0dWUD1oEmZqxTz7XczaHanKd"
DATA = Path("/home/mzz/pmos-data/jilin-prod/jilin")
BEIJING = timezone(timedelta(hours=8))
INDICATOR = re.compile(r"JL[0-9]+\Z")
PERIOD = re.compile(r"\d{4}-\d\d(?:-\d\d)?\Z")
OVERVIEW_HEADERS = ["省份", "已保存数量 / 数据量", "核对时间"]
DETAIL_HEADERS = ["编号", "指标", "已保存份数", "已归档账期 / 任务状态"]
DETAILED_HEADERS = ["序号", "指标编号", "指标名称", "已保存份数", "累计行数", "账期范围", "任务状态"]
SPEED_HEADERS = ["指标", "当前值"]
BIG_HEADERS = ["指标", "已保存份数", "累计行数", "数据量", "当前任务状态"]
ALIAS_HEADERS = ["指标", "孪生指标", "reason"]
PRICE_CODES = ("JL253", "JL254", "JL255", "JL262", "JL287", "JL291", "JL292", "JL293", "JL294", "JL296", "JL297")
ALIAS_BATCH = ("JL475", "JL516", "JL496", "JL500", "JL551")
COVERAGE_LABELS = {
    "no_filters": "已核验无筛选",
    "default_union": "已核验默认结果等于各选项并集",
    "default_covers_options": "已核验默认结果覆盖各选项",
    "default_and_options_empty": "已核验抽样账期默认与各选项均为空",
}
TASK_LABELS = {
    "saved": "归档", "empty": "查空", "pending": "待采", "running": "进行中",
    "deferred": "递延", "failed": "失败", "skipped": "跳过",
}
DETAILED_TASK_LABELS = {**TASK_LABELS, "saved": "已归档", "skipped": "已跳过"}


def timestamp(value):
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, BEIJING)
    parsed = datetime.fromisoformat(value)
    return parsed.astimezone(BEIJING) if parsed.tzinfo else parsed.replace(tzinfo=BEIJING)


def state_file(name):
    try:
        return json.loads((DATA / "state" / (name + ".json")).read_bytes())
    except FileNotFoundError:
        return {}


def filter_coverage(release):
    env = {**os.environ, "PMOS_DATA": str(DATA.parent), "PYTHONDONTWRITEBYTECODE": "1"}
    result = subprocess.run([sys.executable, "-m", "pmos", "jilin", "check", "--filter-coverage"],
                            cwd=release, env=env, capture_output=True, text=True, timeout=240)
    report = json.loads(result.stdout)
    incomplete = (result.returncode == 2 and report.get("ok") is False
                  and "jilin_filter_coverage_incomplete" in result.stderr)
    if report.get("province") != "jilin" or not (incomplete or (result.returncode == 0 and report.get("ok") is True)):
        raise ValueError("正式选项覆盖检查失败")
    return report["filter_coverage"]


def option_task_progress(release, coverage, tasks, evidence, day):
    option_codes = sorted(code for code, mode in coverage.items() if mode == "option_scopes")
    if not option_codes:
        return {}
    sys.path.insert(0, str(release))
    from pmos.production import annual_periods
    from pmos.province import Province

    specs = Province.load("jilin", root=release / "provinces").datasets()
    progress = {}
    for code in option_codes:
        spec = specs[code]
        rows = tasks.get(code, {})
        periods = annual_periods(spec, day)
        if spec.period["kind"] == "snapshot" and not spec.period.get("daily") and rows:
            periods = [max(period for period, scope in rows)]
        expected = {(period, scope) for period in periods for scope, _ in spec.scope_items() if scope}
        planned = expected | rows.keys()
        settled = sum(
            status == "empty" or (status == "saved" and (code, period, scope, digest) in evidence)
            for (period, scope), (status, digest) in rows.items()
        )
        progress[code] = {"settled": settled, "total": len(planned), "complete": bool(expected) and settled == len(planned)}
    return progress


def production_snapshot():
    release = (Path.home() / "pmos-releases/jilin-current").resolve(strict=True)
    specs = release / "provinces/jilin/datasets"
    catalog = [spec.stem for spec in sorted(specs.glob("*.json")) if INDICATOR.fullmatch(spec.stem)]
    if not catalog:
        raise ValueError("吉林发布目录没有指标规格")

    coverage = filter_coverage(release)
    now = datetime.now(BEIJING).replace(microsecond=0)
    since = now - timedelta(hours=1)
    tasks, periods, durations = {}, {}, {}
    option_tasks = {}
    ledger = DATA / "ledger.sqlite3"
    with closing(sqlite3.connect(ledger.as_uri() + "?mode=ro", uri=True)) as conn:
        conn.execute("PRAGMA query_only = ON")
        conn.execute("BEGIN")
        retired_details = {
            code: {"alias_of": alias, "reason": reason, "receipt_sha256": digest, "retired_at": retired_at}
            for code, alias, reason, digest, retired_at in conn.execute(
                "SELECT dataset, alias_of, reason, receipt_sha256, retired_at FROM retired_scope ORDER BY id"
            )
        }
        for code, status, count, first, last in conn.execute(
            "SELECT dataset, status, count(*), min(period), max(period) "
            "FROM tasks WHERE scope = '' GROUP BY dataset, status"
        ):
            tasks.setdefault(code, {})[status] = count
            if status == "saved":
                periods[code] = [first, last]
        for code, period, scope, status, digest in conn.execute(
            "SELECT dataset, period, scope, status, artifact_sha256 FROM tasks WHERE scope <> ''"
        ):
            if coverage.get(code) == "option_scopes":
                option_tasks.setdefault(code, {})[period, scope] = status, digest
        requests, = conn.execute(
            "SELECT count(*) FROM production_requests WHERE charged = 1 AND started_at > ? AND started_at <= ?",
            (since.timestamp(), now.timestamp()),
        ).fetchone()
        inflight, = conn.execute(
            "SELECT count(*) FROM production_requests WHERE charged = 1 AND outcome = 'pending' AND started_at <= ?",
            (now.timestamp(),),
        ).fetchone()
        for code, elapsed in conn.execute(
            "SELECT a.dataset, r.ended_at - r.started_at FROM production_requests r "
            "JOIN attempts a ON a.id = r.attempt_id "
            "WHERE r.charged = 1 AND r.outcome = 'finished' AND r.ended_at >= r.started_at "
            "AND r.ended_at > ? AND r.ended_at <= ?",
            (since.timestamp(), now.timestamp()),
        ):
            if INDICATOR.fullmatch(code):
                durations.setdefault(code, []).append(elapsed)

    archives, archive_periods, seen = {}, {}, set()
    last_saved = None
    option_evidence = set()
    original = DATA / "original"
    with (original / "manifest.jsonl").open("rb") as manifest:
        for line in manifest:
            if not line.endswith(b"\n"):
                break  # The last receipt may still be getting appended.
            entry = json.loads(line)
            archived = timestamp(entry["archived_at"])
            if archived > now or entry["path"] in seen:
                continue
            seen.add(entry["path"])
            code = entry["dataset"]
            scope = re.sub(r"\.p\d{4,}\Z", "", entry.get("scope", ""))
            if scope and code in option_tasks and (original / entry["path"]).is_file():
                option_evidence.add((code, entry["period"], scope, entry["sha256"]))
            count = archives.setdefault(code, Counter())
            rows = entry.get("records")
            count["files"] += 1
            count["bytes"] += entry["size"]
            count["rows"] += rows or 0
            count["unknown_rows"] += rows is None
            period = entry["period"]
            if PERIOD.fullmatch(period):
                first, last = archive_periods.get(code, (period, period))
                archive_periods[code] = (min(first, period), max(last, period))
            if archived > since:
                count["recent_files"] += 1
                count["recent_rows"] += rows or 0
                count["recent_unknown_rows"] += rows is None
            if last_saved is None or archived > last_saved:
                last_saved = archived

    holds = {
        code: hold.get("status", "paused")
        for code, hold in state_file("dataset_holds").items()
        if not hold.get("until") or now < timestamp(hold["until"])
    }
    unit_output = subprocess.run(
        ["systemctl", "--user", "show", "pmos-jilin.service", "--property=ActiveState",
         "--property=SubState", "--property=Result", "--property=NRestarts"],
        capture_output=True, text=True, check=True, timeout=8,
    ).stdout
    unit = dict(line.split("=", 1) for line in unit_output.splitlines() if "=" in line)
    status = state_file("status")
    control = state_file("control")
    block = state_file("block")
    current = status.get("dataset") or status.get("last_dataset")
    current_period = status.get("period" if status.get("dataset") else "last_period")
    response_interval = json.loads((specs.parent / "province.json").read_bytes())["policy"]["response_interval_seconds"]
    return {
        "checked_at": now.isoformat(timespec="seconds"),
        "since": since.isoformat(timespec="seconds"),
        "last_saved": last_saved.isoformat(timespec="seconds") if last_saved else None,
        "catalog": catalog, "tasks": tasks, "periods": periods, "archives": archives,
        "archive_periods": archive_periods, "release": release.name,
        "retired": {code: detail["alias_of"] for code, detail in retired_details.items()},
        "retired_details": retired_details, "holds": holds, "requests": requests,
        "inflight": inflight, "durations": durations,
        "unit": unit["ActiveState"], "unit_substate": unit["SubState"], "unit_result": unit["Result"],
        "unit_restarts": int(unit["NRestarts"]), "response_interval": response_interval,
        "block": bool(block), "blocked_category": block.get("category"),
        "paused": bool(control.get("paused") or control.get("stop_all") or control.get("collect") is False),
        "current": current if isinstance(current, str) and INDICATOR.fullmatch(current) else None,
        "current_period": current_period if isinstance(current_period, str) and PERIOD.fullmatch(current_period) else None,
        "current_page": status.get("page"),
        "phase": status.get("phase") or "未知",
        "coverage": coverage, "option_progress": option_task_progress(release, coverage, option_tasks, option_evidence, now.date()),
    }


def cli_json(command, *, input_text=None, env=None, timeout=45):
    result = subprocess.run(command, input=input_text, env=env, capture_output=True, text=True, timeout=timeout)
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        detail = result.stderr.strip().splitlines()
        raise RuntimeError(f"{Path(command[0]).name} 未返回有效数据（退出码 {result.returncode}）"
                           + (f"。{detail[-1]}" if detail else "")) from exc
    if result.returncode != 0 or payload.get("ok") is False or payload.get("code", 0) != 0:
        error = payload.get("error", {})
        raise RuntimeError(error.get("message") or payload.get("msg") or f"命令退出码 {result.returncode}")
    return payload


def snapshot_from_mzz():
    return cli_json(
        ["/usr/bin/ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
         "mzz", "PYTHONDONTWRITEBYTECODE=1 python3 - --snapshot-host"], input_text=Path(__file__).read_text(), timeout=275,
    )


def feishu(*args, body=None):
    env = os.environ.copy()
    # The Mac's interactive shell can retain an offline loopback proxy.
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        if urlsplit(env.get(key, "")).hostname in {"127.0.0.1", "localhost", "::1"}:
            env.pop(key)
    return cli_json(["/opt/homebrew/bin/lark-cli", *args, "--as", "user"], env=env,
                    input_text=json.dumps(body, ensure_ascii=False) if body is not None else None)["data"]


def get_document():
    doc = feishu("docs", "+fetch", "--doc", DOC_ID, "--detail", "full")["document"]
    if doc["document_id"] != DOC_ID:
        raise ValueError("飞书文档标识不符")
    return doc["revision_id"], ET.fromstring("<doc>" + doc["content"] + "</doc>")


def text(block):
    return "".join(block.itertext()).strip()


def only(items, label):
    if len(items) != 1:
        raise ValueError(f"飞书文档中找不到唯一的{label}")
    return items[0]


def table_rows(table):
    return list(table.iter("tr"))


def headers(table):
    return [text(cell) for cell in table_rows(table)[0]] if table_rows(table) else []


def section_after(doc, heading):
    blocks = list(doc)
    headings = [i for i, b in enumerate(blocks) if re.fullmatch(r"h[1-6]", b.tag)]
    start = only([i for i in headings if text(blocks[i]) == heading], heading)
    end = next((i for i in headings if i > start), len(blocks))
    return blocks[start + 1:end]


def section_text(section, tag, prefixes):
    return only([b for node in section for b in node.iter(tag) if text(b).startswith(prefixes)], str(prefixes))


def paragraph_after(doc, heading, prefixes):
    return only([b for b in section_after(doc, heading) if b.tag == "p" and text(b).startswith(prefixes)],
                heading + "中的统计说明")


def section_table(doc, heading, expected_headers):
    table = only([b for b in section_after(doc, heading) if b.tag == "table" and headers(b) == expected_headers],
                 heading + "中的统计表")
    rows = table_rows(table)[1:]
    if any(len(row) != len(expected_headers) for row in rows):
        raise ValueError(f"飞书文档{heading}表格的列数已变更")
    return rows


def period_range(dates):
    if not dates or not all(isinstance(date, str) and PERIOD.fullmatch(date) for date in dates):
        return ""
    first, last = dates
    return first if first == last else f"{first} 至 {last}"


def row_status(snapshot, code, *, detailed=False):
    counters = snapshot["tasks"].get(code, {})
    labels = DETAILED_TASK_LABELS if detailed else TASK_LABELS
    period = "" if detailed else period_range(snapshot["periods"].get(code))
    parts = [period] if period else []
    for status in dict.fromkeys([*labels, *counters]):
        if counters.get(status) and (status != "skipped" or code not in snapshot["retired"]):
            parts.append(f"{labels.get(status, status)} {counters[status]:,}")
    if code in snapshot["retired"]:
        parts.append(f"重复项已移出（同 {snapshot['retired'][code]}）")
    elif not counters:
        parts.append("未纳入正式采集")
    if code in snapshot["holds"]:
        parts.append("单项隔离" if snapshot["holds"][code] == "quarantined" else "单项暂缓")
    if code in snapshot["coverage"] and code not in snapshot["retired"]:
        mode = snapshot["coverage"][code]
        label = COVERAGE_LABELS.get(mode, "选项覆盖待核")
        if mode == "option_scopes":
            progress = snapshot["option_progress"][code]
            parts = ["默认 " + " · ".join(parts)]
            label = (f"全选项采完（{progress['total']:,} 个账期任务已结案）" if progress["complete"] else
                     f"按选项采集（账期任务已结案 {progress['settled']:,}/{progress['total']:,}）")
        parts.append(label)
    return " · ".join(parts)


def coverage_summary(snapshot):
    counts = Counter(snapshot["coverage"].values())
    verified = sum(counts[key] for key in COVERAGE_LABELS) + counts["option_scopes"]
    pending = len(snapshot["coverage"]) - verified
    complete = sum(progress["complete"] for progress in snapshot["option_progress"].values())
    option_count = counts["option_scopes"]
    option_note = (f"{option_count} 项按选项采集，{complete} 项账期任务已结案" if option_count != complete
                   else f"{option_count} 项按选项采集且账期任务已结案")
    return (f"选项覆盖已核验 {verified}/{len(snapshot['coverage'])} 项："
            f"{counts['no_filters']} 项无筛选，{counts['default_union'] + counts['default_covers_options']} 项默认结果覆盖全部选项，"
            f"{counts['default_and_options_empty']} 项抽样账期默认与各选项均为空，{option_note}。选项覆盖待核 {pending} 项。")


def cell_text(cell, label):
    return only(cell.findall("p"), label + "单元格中的段落")


def require_fresh(block, checked):
    prior = re.search(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d", text(block))
    if prior and prior[0] > checked:
        raise ValueError("文档已发布更新的核对时间")


def detailed_report(doc, snapshot, names, totals, active, queue, checked, set_text):
    def fill(cell, value, label):
        set_text(cell_text(cell, label), value)

    def tasks_for(code):
        return row_status(snapshot, code, detailed=True)

    def rank(metric, codes):
        return sorted(codes, key=lambda code: (-metric(code), int(code[2:])))

    archived, tasks, retired = (snapshot[key] for key in ("archives", "tasks", "retired"))
    holds = snapshot["holds"].keys() & active
    checked_label = checked.strftime("%Y-%m-%d %H:%M:%S")
    intro = only([b for b in doc if b.tag == "p" and text(b).startswith("核对时间为")], "文首的核对时间")
    require_fresh(intro, checked_label)
    queue_text = "、".join(f"{label} {queue[key]:,}" for key, label in DETAILED_TASK_LABELS.items()
                         if queue[key]) or "0 个任务"
    set_text(paragraph_after(doc, "已保存数据", "目录共"),
             f"目录共 {len(names)} 项。正式账本覆盖 {len(tasks)} 项，其中有效采集范围 {len(active)} 项，"
             f"已执行退休 {len(retired)} 项。已有正式原件的指标共 {len(archived)} 项。" + coverage_summary(snapshot))
    set_text(paragraph_after(doc, "已保存数据", ("有效范围默认采集任务为", "正式账本任务状态为")),
             f"有效范围默认采集任务为{queue_text}。其中 {len(holds)} 项有单项暂缓或隔离。")

    since = timestamp(snapshot["since"])
    since_label = since.strftime("%H:%M:%S" if checked.date() == since.date() else "%m-%d %H:%M:%S")
    service = f"{snapshot['unit']}/{snapshot['unit_substate']}"
    if snapshot["block"]:
        service_note = "采集因全省阻断已停止"
        block_note = "存在全省阻断（登录失效）" if snapshot["blocked_category"] == "auth" else "存在全省阻断"
    else:
        block_note = "无全省阻断"
        service_note = ("采集已暂停" if snapshot["paused"] else
                        "采集已启用" if snapshot["unit_substate"] == "running" else "服务当前未运行")
    current = snapshot["current"]
    phase = snapshot["phase"]
    page = snapshot["current_page"]
    page_label = f"，第 {page} 页" if isinstance(page, int) and page > 0 else ""
    current_label = (f"{current} {names[current]}，账期 {snapshot['current_period'] or '—'}{page_label}（{phase}）"
                     if current in names else f"暂无指标（{phase}）")
    recent_counts = f"{totals['recent_files']:,} 份、{totals['recent_rows']:,} 行"
    if totals["recent_unknown_rows"]:
        recent_counts += f"（{totals['recent_unknown_rows']:,} 份未登记行数）"
    speed = {
        "最近一小时业务请求": f"{snapshot['requests']:,} 笔计费业务请求（{since_label} 至 {checked:%H:%M:%S}，北京时间）",
        "最近一小时新增原件": recent_counts,
        "当前处理指标": current_label,
        "服务状态": (f"{service}，Result={snapshot['unit_result']}，{service_note}，重启 {snapshot['unit_restarts']} 次，"
                   f"响应后间隔配置 {snapshot['response_interval']:g} 秒"),
        "阻断与业务在途": f"{block_note}，计费业务在途 {snapshot['inflight']:,} 笔",
    }
    rows = section_table(doc, "采集速度与当前状态", SPEED_HEADERS)
    if [text(row[0]) for row in rows] != list(speed):
        raise ValueError("飞书采集速度表的行标签已变更")
    for label, value in rows:
        fill(value, speed[text(label)], text(label))
    latest = timestamp(snapshot["last_saved"]).strftime("%Y-%m-%d %H:%M:%S") if snapshot["last_saved"] else "暂无"
    recent = rank(lambda code: archived[code]["recent_files"],
                  (code for code, counts in archived.items() if counts.get("recent_files")))[:3]
    top = "、".join(f"{code} {names[code]}（{archived[code]['recent_files']:,} 份）" for code in recent) or "无新增原件"
    set_text(paragraph_after(doc, "采集速度与当前状态", "最近一小时入库最多"),
             f"最近一小时入库最多的指标为 {top}。最近一次入库为 {latest}（北京时间）。")

    large_rows = section_table(doc, "数据量较大的指标", BIG_HEADERS)
    big = rank(lambda code: archived[code]["rows"], archived)[:len(large_rows)]
    for i, row in enumerate(large_rows):
        if i < len(big):
            code = big[i]
            counts = archived[code]
            values = (f"{code} {names[code]}", f"{counts['files']:,}", f"{counts['rows']:,}",
                      f"{counts['bytes'] / 1024**2:,.2f} MiB", tasks_for(code))
        else:
            values = ["—"] * len(BIG_HEADERS)
        for cell, label, value in zip(row, BIG_HEADERS, values):
            fill(cell, value, label)
    big_note = "暂无正式原件。"
    if big:
        code = big[0]
        counts = archived[code]
        big_note = (f"{code} {names[code]}已保存 {counts['rows']:,} 行，近一小时新增 "
                    f"{counts.get('recent_files', 0):,} 份，账本状态为{tasks_for(code)}。")
    set_text(paragraph_after(doc, "数据量较大的指标", "按累计行数排列"), "按累计行数排列。" + big_note)

    durations = snapshot["durations"]
    medians = {code: median(values) for code, values in durations.items() if len(values) >= 3}
    by_median = rank(medians.__getitem__, medians)[:3]
    sums = {code: sum(values) for code, values in durations.items()}
    by_sum = rank(sums.__getitem__, sums)[:3]
    by_files = rank(lambda code: archived[code]["files"], archived)[:4]
    slow = "、".join(f"{code}（{medians[code]:.1f} 秒，{len(durations[code]):,} 笔）" for code in by_median) or "暂无足够样本"
    busy = "、".join(f"{code}（{sums[code] / 60:.1f} 分钟）" for code in by_sum) or "暂无已完成请求"
    files = "、".join(f"{code}（{archived[code]['files']:,} 份）" for code in by_files) or "暂无正式原件"
    price = "、".join(f"{code}（{tasks.get(code, {}).get('pending', 0):,}）" for code in PRICE_CODES if code in names)
    section = section_after(doc, "采集较费时间的指标")
    for prefix, value in (
        ("近一小时单笔业务请求耗时", f"近一小时单笔业务请求耗时中位数（按结束时间统计，至少 3 笔已完成）为 {slow}。"),
        ("近一小时累计请求耗时最多", f"近一小时累计请求耗时最多的是 {busy}。"),
        (("历史原件较多", "正式原件较多"), f"正式原件较多的指标包括 {files}。"),
        (("价格与约束表待采", "价格与约束等大表待采"), f"价格与约束等大表待采任务包括 {price or '暂无'}。"),
        (("综合查询区有", "有效范围暂无单项暂缓", "有效范围有"),
         f"有效范围有 {len(holds)} 项单独暂缓或隔离，其中 {len(holds - archived.keys())} 项尚无正式原件。"
         if holds else "有效范围暂无单项暂缓或隔离。"),
    ):
        set_text(section_text(section, "li", prefix), value)

    alias_rows = section_table(doc, "别名核对", ALIAS_HEADERS)
    if tuple(text(row[0]) for row in alias_rows) != ALIAS_BATCH:
        raise ValueError("飞书别名表与本批指标不一致")
    retired_batch = {code: snapshot["retired_details"][code] for code in ALIAS_BATCH if code in retired}
    awaiting = [code for code in ALIAS_BATCH if code not in retired_batch]
    execution = f"本批已执行 {len(retired_batch)} 项"
    if retired_batch:
        times = sorted({timestamp(info["retired_at"]).strftime("%Y-%m-%d %H:%M:%S") for info in retired_batch.values()})
        execution += f"（{'、'.join(retired_batch)}），登记时间为 {'、'.join(times)}（北京时间）"
    awaiting_note = f"（{'、'.join(awaiting)}）" if awaiting else ""
    set_text(paragraph_after(doc, "别名核对", "正式账本累计已执行退休"),
             f"正式账本累计已执行退休 {len(retired)} 项，其中此前批次 {len(retired) - len(retired_batch)} 项。"
             f"{execution}。已批准、待计划换版执行共 {len(awaiting)} 项{awaiting_note}。")
    for alias_cell, twin, reason in alias_rows:
        if (info := retired_batch.get(text(alias_cell))):
            fill(twin, info["alias_of"], "孪生指标")
            fill(reason, f"已执行 · {info['reason']}", "reason")
    receipts = sorted({info["receipt_sha256"] for info in retired_batch.values()})
    section = section_after(doc, "别名核对")
    proof = [b for b in section if b.tag == "p" and text(b).startswith("本批退休执行凭证")]
    if receipts or proof:
        receipt_value = "SHA-256 为 " + "、".join(receipts) if receipts else "暂无"
        set_text(only(proof, "本批退休执行凭证"), f"本批退休执行凭证 {receipt_value}。")

    # Update both report timestamps after planning all the statistical changes.
    return intro, (f"核对时间为 {checked_label}（北京时间）。正式发布目录为 {snapshot['release']}，"
                   f"服务 {service}，{service_note}。")


def document_changes(doc, snapshot):
    updates = {}
    targeted = set()

    def set_text(block, value, bold=""):
        block_id = block.get("id")
        if not block_id or block_id in targeted or block.tag not in {"p", "li"} or (bold and not value.startswith(bold)):
            raise ValueError("飞书统计段落的格式已变更")
        targeted.add(block_id)
        if text(block) != value:
            parts = [(bold, True), (value[len(bold):], False)] if bold else [(value, False)]
            updates[block_id] = {"block_id": block_id, "update_text_elements": {"elements": [
                {"text_run": {"content": part, "text_element_style": {"bold": is_bold}}}
                for part, is_bold in parts if part
            ]}}

    tables = doc.findall("table")
    summary = only([t for t in tables if headers(t) == OVERVIEW_HEADERS], "已保存数据表")
    summary_rows = table_rows(summary)
    if len(summary_rows) != 2 or len(summary_rows[1]) != len(OVERVIEW_HEADERS) or text(summary_rows[1][0]) != "吉林":
        raise ValueError("飞书汇总表的吉林行已变更")
    _, amount, time_cell = summary_rows[1]
    time_block = cell_text(time_cell, "核对时间")
    checked = timestamp(snapshot["checked_at"])
    checked_label = checked.strftime("%Y-%m-%d %H:%M:%S")
    require_fresh(time_block, checked_label)

    catalog = set(snapshot["catalog"])
    archived = snapshot["archives"]
    if (set(archived) | set(snapshot["tasks"]) | set(snapshot["retired"])) - catalog:
        raise ValueError("生产账本中有目录未收录的指标")
    totals = Counter()
    for counts in archived.values():
        totals.update(counts)
    active = set(snapshot["tasks"]) - snapshot["retired"].keys()
    if set(snapshot["coverage"]) != active:
        raise ValueError("正式选项覆盖和默认任务的有效范围不一致")
    queue = Counter()
    for code in active:
        queue.update(snapshot["tasks"][code])

    modern = [t for t in tables if headers(t) == DETAILED_HEADERS]
    legacy = [t for t in tables if headers(t) == DETAIL_HEADERS]
    if (modern and legacy) or not (modern or legacy):
        raise ValueError("飞书逐指标表头与支持的版式不一致")
    detailed = bool(modern)
    detail_tables = modern or legacy
    codes, names = [], {}
    for table in detail_tables:
        for row in table_rows(table)[1:]:
            if detailed:
                if len(row) != len(DETAILED_HEADERS) or text(row[0]) != str(len(codes) + 1):
                    raise ValueError("飞书逐指标表的列数或序号不一致")
                _, id_cell, name_cell, file_cell, rows_cell, period_cell, status_cell = row
            else:
                if len(row) != len(DETAIL_HEADERS):
                    raise ValueError("飞书逐指标表的列数不一致")
                id_cell, name_cell, file_cell, status_cell = row
            code = text(id_cell)
            if not INDICATOR.fullmatch(code) or code not in catalog:
                raise ValueError(f"飞书表格中有未识别的指标 {code}")
            codes.append(code)
            names[code] = text(name_cell)
            counts = archived.get(code, {})
            set_text(cell_text(file_cell, code + "份数"), f"{counts.get('files', 0):,}")
            set_text(cell_text(status_cell, code + "任务状态"), row_status(snapshot, code, detailed=detailed))
            if detailed:
                set_text(cell_text(rows_cell, code + "累计行数"), f"{counts.get('rows', 0):,}")
                set_text(cell_text(period_cell, code + "账期范围"), period_range(snapshot["archive_periods"].get(code)) or "—")
    if len(codes) != len(catalog) or set(codes) != catalog or codes != sorted(codes, key=lambda code: int(code[2:])):
        raise ValueError("飞书逐指标表与生产目录不一致，或编号未按升序排列")

    if snapshot["block"]:
        status = "全省阻断（登录失效）" if snapshot["blocked_category"] == "auth" else "全省阻断"
    elif snapshot["unit"] != "active":
        status = "服务启动中" if snapshot["unit"] == "activating" else "服务已停止"
    elif snapshot["paused"]:
        status = "采集暂停"
    else:
        status = "运行中，全省无阻断"
    if detailed:
        intro, intro_value = detailed_report(doc, snapshot, names, totals, active, queue, checked, set_text)
    else:
        since = timestamp(snapshot["since"])
        start_label = since.strftime("%H:%M:%S" if since.date() == checked.date() else "%m-%d %H:%M:%S")
        recent_title = f"最近一小时（{start_label}–{checked:%H:%M:%S}）"
        recent = (f" 新增 {totals['recent_files']:,} 份原件、{totals['recent_rows']:,} 行，"
                  f"实发 {snapshot['requests']:,} 笔业务请求。")
        if totals["recent_unknown_rows"]:
            recent += f"另有 {totals['recent_unknown_rows']:,} 份未登记行数。"
        set_text(paragraph_after(doc, "采集速度与当前状态", "最近一小时"), recent_title + recent, recent_title)

        last_saved = timestamp(snapshot["last_saved"]).strftime("%Y-%m-%d %H:%M:%S") if snapshot["last_saved"] else "暂无"
        latest_title = "最近一次入库"
        latest = f" {last_saved}（北京时间）。"
        busiest = sorted(archived, key=lambda code: (-archived[code].get("recent_files", 0), int(code[2:])))[:3]
        top = [f"{code} {names[code]}（{archived[code]['recent_files']:,} 份）"
               for code in busiest if archived[code].get("recent_files")]
        if top:
            latest += "本小时入库最多的是 " + "、".join(top) + "。"
        set_text(paragraph_after(doc, "采集速度与当前状态", ("正常运行实测", latest_title)),
                 latest_title + latest, latest_title)

        status_title = "采集状态"
        status_detail = f" {status}。"
        if snapshot["current"]:
            code = snapshot["current"]
            status_detail += f"最近处理 {code} {names.get(code, '')}。"
        status_detail += f"{len(snapshot['holds'].keys() & active)} 项指标单独暂缓或隔离。"
        set_text(paragraph_after(doc, "采集速度与当前状态", ("采集暂停", status_title)),
                 status_title + status_detail, status_title)

        note = (f"下表按编号升序列出 {len(catalog)} 项。份数按归档文件路径计，同一期的各页分别计数。"
                "查空计入任务状态。账期列出已归档任务的首尾，期间可能有缺口。")
        set_text(paragraph_after(doc, "指标明细", "下表按编号"), note)
        queue_text = "、".join(f"{queue[key]:,} 个{label}" for key, label in TASK_LABELS.items() if queue[key]) or " 0 个任务"
        overview = (f"目录共 {len(catalog)} 项指标，{len(active)} 项在正式采集范围内，"
                    f"{len(snapshot['retired'])} 个重复项已移出。{len(archived)} 项已有原件。"
                    f"当前范围的任务账本有{queue_text}。")
        set_text(paragraph_after(doc, "已保存数据", "目录共"), overview)

    size = f"{totals['files']:,} 份原件 / {totals['bytes'] / 1024**2:,.2f} MiB / {totals['rows']:,} 行"
    if totals["unknown_rows"]:
        size += f"（{totals['unknown_rows']:,} 份未登记行数）"

    set_text(cell_text(amount, "数据量"), size)
    # Keep the old checked times until all preceding batches have succeeded.
    if detailed:
        set_text(intro, intro_value)
    set_text(time_block, checked_label + "（北京时间）")
    return list(updates.values()), {
        "checked_at": snapshot["checked_at"], "indicators": len(codes), "active_indicators": len(active),
        "archive_indicators": len(archived), "retired_indicators": len(snapshot["retired"]),
        "files": totals["files"], "bytes": totals["bytes"], "rows": totals["rows"],
        "last_hour_files": totals["recent_files"], "last_hour_rows": totals["recent_rows"],
        "last_hour_requests": snapshot["requests"], "service": status, "last_indicator": snapshot["current"],
        "layout_columns": len(DETAILED_HEADERS if detailed else DETAIL_HEADERS),
        "pending_tasks": queue["pending"], "deferred_tasks": queue["deferred"], "failed_tasks": queue["failed"],
        "coverage": dict(Counter(snapshot["coverage"].values())), "option_progress": snapshot["option_progress"],
    }


def publish(preview):
    snapshot = snapshot_from_mzz()
    revision, doc = get_document()
    updates, result = document_changes(doc, snapshot)
    result.update(revision_before=revision, changed_blocks=len(updates))
    if not preview:
        for start in range(0, len(updates), 150):
            batch = updates[start:start + 150]
            reply = feishu("api", "PATCH", f"/open-apis/docx/v1/documents/{DOC_ID}/blocks/batch_update",
                           "--params", json.dumps({"document_revision_id": revision, "client_token": str(uuid.uuid4())}),
                           "--data", "-", body={"requests": batch})
            revision = reply["document_revision_id"]
        revision, readback = get_document()
        remaining, _ = document_changes(readback, snapshot)
        if remaining:
            raise RuntimeError(f"飞书回读有 {len(remaining)} 个统计段落未同步")
        result["revision_after"] = revision
        result["verified"] = True
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--preview", action="store_true", help="read production and Feishu, without updating")
    parser.add_argument("--snapshot-host", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    try:
        if args.snapshot_host:
            print(json.dumps(production_snapshot(), ensure_ascii=False))
        else:
            publish(args.preview)
    except (OSError, RuntimeError, ValueError, KeyError, ET.ParseError, sqlite3.Error, subprocess.SubprocessError) as exc:
        sys.exit(str(exc))
