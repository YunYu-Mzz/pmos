"""用户批准的数据修复：把已保存但内容有误的账期放回待采，之后用 collect-triggered 重采。

原尝试和原件都留着：成功尝试记进 released_attempts（和 release_denied 同一机制），任务改回 pending、
reason 写明原因。整件事在一个 BEGIN IMMEDIATE 事务里做；每期释放后用 collect-triggered 自己的
scope_collection_status 复核确实是 pending，有一期不是就整批回滚。默认只试算（回滚），--apply 才提交。

只处理不分范围（scope 为空）的日报表。不发任何网络请求、不碰浏览器。

用法（在发布目录里）：
  PMOS_DATA=<数据目录> PYTHONPATH=. python -B tools/release_for_recollect.py shanxi \\
      --dataset queryTradePrice96 --periods 2026-11-07,2026-11-08 --approval "<用户原话>" \\
      --reason header_only_export [--apply]
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pmos.ledger import Ledger  # noqa: E402
from pmos.province import Province  # noqa: E402
from pmos.triggered import scope_collection_status  # noqa: E402

PERIOD_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
REASON_RE = re.compile(r"^[a-z][a-z0-9_]{2,40}$")


def release(ledger: Ledger, province_id: str, spec, periods: list[str], approval: str, reason: str,
            *, apply: bool) -> list[dict]:
    handoff = ledger.handoff()
    alias = handoff["account_alias"] if handoff else "offline-default"
    now = ledger.clock()
    out: list[dict] = []
    ledger.db.execute("BEGIN IMMEDIATE")
    try:
        if ledger.unsettled():
            raise ValueError("unsettled_attempt")
        for period in periods:
            task = ledger.db.execute("SELECT status FROM tasks WHERE dataset=? AND period=? AND scope=''",
                                     (spec.id, period)).fetchone()
            if task is None or task["status"] != "saved":
                raise ValueError(f"{period}_task_not_saved")
            attempts = [r["id"] for r in ledger.db.execute(
                "SELECT id FROM attempts WHERE dataset=? AND period=? AND scope=''"
                " AND kind IN ('collect','sample') AND outcome IN ('success','empty')"
                " AND id NOT IN (SELECT attempt_id FROM released_attempts) ORDER BY id",
                (spec.id, period))]
            if not attempts:
                raise ValueError(f"{period}_no_releasable_attempt")
            for attempt in attempts:
                ledger.db.execute("INSERT INTO released_attempts VALUES(?,?,?)", (attempt, approval, now))
            ledger.db.execute("UPDATE tasks SET status='pending', reason=?, updated_at=?"
                              " WHERE dataset=? AND period=? AND scope=''",
                              (f"recollect:{reason}", now, spec.id, period))
            status = scope_collection_status(ledger, province_id, alias, spec, period, "")
            if status != "pending":
                raise ValueError(f"{period}_still_{status}_after_release")
            out.append({"period": period, "released_attempts": attempts, "status_after": status})
        ledger.db.execute("COMMIT" if apply else "ROLLBACK")
    except BaseException:
        ledger.db.execute("ROLLBACK")
        raise
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("province")
    ap.add_argument("--dataset", required=True)
    ap.add_argument("--periods", required=True, help="逗号分隔的日期账期")
    ap.add_argument("--approval", required=True)
    ap.add_argument("--reason", required=True)
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args(argv)
    periods = [p.strip() for p in args.periods.split(",") if p.strip()]
    if not periods or any(PERIOD_RE.fullmatch(p) is None for p in periods) or len(set(periods)) != len(periods):
        raise SystemExit("invalid_periods")
    if not args.approval.strip():
        raise SystemExit("approval_required")
    if REASON_RE.fullmatch(args.reason) is None:
        raise SystemExit("invalid_reason")
    province = Province.load(args.province)
    spec = province.datasets().get(args.dataset)
    if spec is None or spec.scopes or spec.period.get("kind") != "day":
        raise SystemExit("dataset_must_be_unscoped_daily")
    ledger = Ledger(province.instance() / "ledger.sqlite3")
    try:
        result = release(ledger, province.id, spec, periods, args.approval, args.reason, apply=args.apply)
    finally:
        ledger.close()
    print(json.dumps({"province": province.id, "dataset": spec.id, "applied": args.apply,
                      "released": result}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
