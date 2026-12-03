"""Verify the state and accounting receipts for specific approved Jilin incidents."""

from datetime import datetime
import hashlib
import json


UNKNOWN_REQUEST = "observation_unknown_request"
GUARD_UNKNOWN = "sampling_browser_guard_failed"
PAGE_VIEW_APPROVAL = "你直接监督codex一直到吉林稳定运行起来"
REVIEWED_PAGE_VIEW = ("19ba1ec02dd74fa4ba7b7009c78bd544", 215, 44524)
HELD_INCOMPLETE = ("05dccddc68e84f8e873be2dd656a7ae0", 160, 44644)
HELD_DATASET = "JL254"
HELD_PERIOD = "2026-11-26"
HELD_REASON = "operator:jilin_incomplete_day_review"
HELD_CURSOR = "jilin_held_cursor_44644"
HELD_BLOCK = {"reason": UNKNOWN_REQUEST, "at": "2026-11-26T01:05:14+08:00", "category": "unknown",
              "keepalive_allowed": False, "http_status": None}
HELD_FIRST_PAGE = ("453af0c37159465d95a66b9bbc0f434d", 33, 52259)
FIRST_PAGE_DECISION = "recollect-first-page-unknown"
FIRST_PAGE_HOLD = "operator:jilin_first_page_unknown_review"
LIST_QUERY = "/px-spottrade-sn-out/spottradeGeneral/queryList"
PROOF_UNKNOWN = ("d2f2c6ec36514c129c631c85e6448593", 149, 52394)
PROOF_UNKNOWN_DECISION = "restart-filter-proof-unknown"
PROOF_UNKNOWN_HOLD = "operator:jilin_filter_proof_unknown_review"
PROOF_UNKNOWN_SCOPE = "jlproof_9e126decd282a99e5fee12b7466ebcaa.p0135"
PROOF_UNKNOWN_BLOCK = {"reason": UNKNOWN_REQUEST, "at": "2026-11-26T16:54:36+08:00", "category": "unknown",
                       "keepalive_allowed": False, "http_status": None}
LIST_TIMEOUT_DECISION = "review-list-timeout"
LIST_TIMEOUT_HOLD = "operator:jilin_list_timeout_review"
# One explicitly approved review for the third JL254 guard timeout.
EXPLICIT_GUARD_TIMEOUT_REVIEW = (90914, "JL254", "2026-01-26", "p0044")
RECOLLECT_PAGE_TIMEOUT = "resume-recollection-list-page"
INTERRUPTED_LIST_RETRY = (68465, "JL254", "2026-05-20", "p0096")


def guard_response_deadline(response):
    return (response.get("source") == "page_guard" and response.get("reason") == GUARD_UNKNOWN
            and response.get("http_status") == 200 and response.get("headers_received") is True
            and response.get("response_complete") is False and response.get("business_status") is None
            and response.get("failure") == "deadline"
            and (response.get("stage"), response.get("finish_confirmed")) in (("finish", False), ("body", True))
            and type(response.get("finish_confirmed")) is bool)


def _events(path):
    if not path.is_file() or path.resolve() != path:
        raise ValueError("review_unknown_event_file_invalid")
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            if not line.endswith("\n"):
                break
            entry = json.loads(line)
            if not isinstance(entry, dict):
                raise ValueError("review_unknown_event_file_invalid")
            yield entry


def reviewed_page_view(db, events):
    facts = db.execute(
        "SELECT a.kind,a.dataset,a.period,a.scope,a.outcome,a.reason,r.method,r.path,r.charged,r.outcome,"
        "r.http_status,r.reason,r.ended_at,a.finished_at FROM production_requests r "
        "JOIN attempts a ON a.id=r.attempt_id WHERE (r.run,r.sequence,r.attempt_id)=(?,?,?)",
        REVIEWED_PAGE_VIEW,
    ).fetchone()
    if facts is None:
        return set()
    if (tuple(facts[:12]) != ("collect", "JL245", "2026-11-26", "p0001", "not_sent", UNKNOWN_REQUEST,
                            "POST", "/px-gateway/GatewayConfig/recordPageViews", 1, "unknown", 200, UNKNOWN_REQUEST)
            or facts[12] is None or facts[13] is None or facts[12] > facts[13]
            or db.execute("SELECT count(*) FROM production_requests WHERE attempt_id=? AND charged=1",
                          (REVIEWED_PAGE_VIEW[2],)).fetchone()[0] != 1):
        raise ValueError("review_page_view_receipt_mismatch")
    stream = _events(events)
    for entry in stream:
        if entry == {"at": "2026-11-26T00:42:55+08:00", "phase": "block_acknowledged", "reason": UNKNOWN_REQUEST,
                     "approval": PAGE_VIEW_APPROVAL}:
            break
    else:
        raise ValueError("review_page_view_receipt_mismatch")
    if not any(entry == {"at": "2026-11-26T00:42:56+08:00", "phase": "dataset_released", "dataset": "JL245",
                         "reason": "unsent:" + UNKNOWN_REQUEST, "approval": PAGE_VIEW_APPROVAL}
               for entry in stream):
        raise ValueError("review_page_view_receipt_mismatch")
    return {REVIEWED_PAGE_VIEW}


def held_incomplete(db, state, approval, *, verify_events=False):
    hold = (state.read("dataset_holds") or {}).get(HELD_DATASET)
    cursor_path = state.path(HELD_CURSOR)
    history_path = state.path("block_history_last")
    if (approval != PAGE_VIEW_APPROVAL or not isinstance(hold, dict)
            or (hold.get("status"), hold.get("reason"), hold.get("attempt_id"), hold.get("period"), hold.get("until"))
            != ("paused", HELD_REASON, HELD_INCOMPLETE[2], HELD_PERIOD, None)
            or state.blocked() is not None or hold.get("block") != HELD_BLOCK
            or not history_path.is_file() or history_path.resolve() != history_path
            or state.read("block_history_last") != HELD_BLOCK
            or hashlib.sha256(history_path.read_bytes()).hexdigest() != hold.get("block_sha256")
            or not cursor_path.is_file() or cursor_path.resolve() != cursor_path
            or hashlib.sha256(cursor_path.read_bytes()).hexdigest() != hold.get("cursor_sha256")):
        raise ValueError("review_held_incomplete_state_mismatch")
    facts = db.execute(
        "SELECT a.kind,a.dataset,a.period,a.scope,a.outcome,a.reason,r.method,r.path,r.charged,r.outcome,"
        "r.http_status,r.reason FROM production_requests r JOIN attempts a ON a.id=r.attempt_id "
        "WHERE (r.run,r.sequence,r.attempt_id)=(?,?,?) AND r.ended_at BETWEEN a.started_at AND a.finished_at "
        "AND NOT EXISTS(SELECT 1 FROM released_attempts WHERE attempt_id=a.id)", HELD_INCOMPLETE,
    ).fetchone()
    if facts is None or tuple(facts) != ("collect", HELD_DATASET, HELD_PERIOD, "p0078", "unknown", UNKNOWN_REQUEST,
                                        "POST", "/px-spottrade-sn-out/spottradeGeneral/queryList", 1, "unknown", 200,
                                        UNKNOWN_REQUEST):
        raise ValueError("review_held_incomplete_attempt_mismatch")
    if verify_events:
        events = _events(state.root / "events.jsonl")
        expected_change = {HELD_DATASET: {"before": None, "after": hold}}
        for entry in events:
            if (entry.get("phase"), entry.get("approval"), entry.get("changes"), entry.get("datasets")) == (
                    "dataset_holds_operator_applied", approval, expected_change, [HELD_DATASET]):
                break
        else:
            raise ValueError("review_held_incomplete_receipt_mismatch")
        cleared = next((entry for entry in events if entry.get("phase") == "block_cleared"), {})
        ack = next((entry for entry in events if entry.get("phase") == "block_acknowledged"), {})
        if (cleared.get("reason") != UNKNOWN_REQUEST or ack.get("reason") != UNKNOWN_REQUEST
                or ack.get("approval") != approval or not cleared.get("at")
                or not 0 <= (datetime.fromisoformat(ack["at"]) - datetime.fromisoformat(cleared["at"])).total_seconds() <= 1
                or not 0 <= (datetime.fromisoformat(ack["at"]) - datetime.fromisoformat(hold["at"])).total_seconds() <= 120):
            raise ValueError("review_held_incomplete_receipt_mismatch")
    return hold


def held_first_page(db, state, approval, attempt, *, verify_events=False):
    rows = db.execute(
        "SELECT a.dataset,a.period,r.run,r.sequence,r.ended_at FROM attempts a "
        "JOIN production_requests r ON r.attempt_id=a.id WHERE a.id=? AND "
        "(a.kind,a.scope,a.outcome,a.reason)=('collect','p0001','unknown',?) AND "
        "a.http_status IS NULL AND a.business_status IS NULL AND "
        "(r.method,r.path,r.charged,r.outcome,r.reason)=('POST',?,1,'unknown',?) AND "
        "r.http_status IS NULL AND r.ended_at BETWEEN a.started_at AND a.finished_at AND "
        "NOT EXISTS(SELECT 1 FROM released_attempts WHERE attempt_id=a.id)",
        (attempt, UNKNOWN_REQUEST, LIST_QUERY, UNKNOWN_REQUEST),
    ).fetchall()
    if len(rows) != 1:
        raise ValueError("review_first_page_attempt_mismatch")
    dataset, period, run, sequence, ended = rows[0]
    hold = (state.read("dataset_holds") or {}).get(dataset)
    block = hold.get("block") if isinstance(hold, dict) else None
    if (approval != PAGE_VIEW_APPROVAL or state.blocked() is not None or not isinstance(block, dict)
            or (hold.get("status"), hold.get("reason"), hold.get("attempt_id"), hold.get("period"), hold.get("until"),
                hold.get("approval")) != ("paused", FIRST_PAGE_HOLD, attempt, period, None, approval)
            or (block.get("reason"), block.get("category"), block.get("keepalive_allowed"), block.get("http_status"),
                block.get("business_status"), block.get("dataset")) != (UNKNOWN_REQUEST, "unknown", False, None, None, None)
            or abs(datetime.fromisoformat(block["at"]).timestamp() - ended) >= 2):
        raise ValueError("review_first_page_hold_mismatch")
    if verify_events:
        events = _events(state.root / "events.jsonl")
        for entry in events:
            if (entry.get("phase"), entry.get("reason"), entry.get("at")) == ("blocked", UNKNOWN_REQUEST, block["at"]):
                break
        else:
            raise ValueError("review_first_page_ack_missing")
        cleared = next((entry for entry in events if entry.get("phase") == "block_cleared"), {})
        if cleared.get("reason") != UNKNOWN_REQUEST or not cleared.get("at"):
            raise ValueError("review_first_page_ack_missing")
        for entry in events:
            if (entry.get("phase"), entry.get("reason"), entry.get("approval")) == (
                    "block_acknowledged", UNKNOWN_REQUEST, approval):
                acknowledged = datetime.fromisoformat(entry["at"])
                if (0 <= (acknowledged - datetime.fromisoformat(hold["at"])).total_seconds() <= 120
                        and 0 <= (acknowledged - datetime.fromisoformat(cleared["at"])).total_seconds() <= 1):
                    break
        else:
            raise ValueError("review_first_page_ack_missing")
    return (run, sequence, attempt), hold


def held_proof_unknown(db, state, approval, *, verify_events=False):
    hold = (state.read("dataset_holds") or {}).get("JL254") or {}
    if (approval != PAGE_VIEW_APPROVAL or state.blocked() is not None or hold.get("block") != PROOF_UNKNOWN_BLOCK
            or (hold.get("status"), hold.get("reason"), hold.get("attempt_id"), hold.get("period"),
                hold.get("until"), hold.get("approval")) !=
            ("paused", PROOF_UNKNOWN_HOLD, PROOF_UNKNOWN[2], "2026-11-26", None, approval)):
        raise ValueError("review_proof_unknown_hold_mismatch")
    facts = db.execute(
        "SELECT a.kind,a.dataset,a.period,a.scope,a.outcome,a.reason,r.method,r.path,r.charged,r.outcome,"
        "r.http_status,r.reason FROM production_requests r JOIN attempts a ON a.id=r.attempt_id "
        "WHERE (r.run,r.sequence,r.attempt_id)=(?,?,?) AND r.ended_at BETWEEN a.started_at AND a.finished_at "
        "AND a.http_status IS NULL AND a.business_status IS NULL "
        "AND NOT EXISTS(SELECT 1 FROM released_attempts WHERE attempt_id=a.id)", PROOF_UNKNOWN,
    ).fetchone()
    if facts is None or tuple(facts) != ("collect", "JL254", "2026-11-26", PROOF_UNKNOWN_SCOPE, "unknown", UNKNOWN_REQUEST,
                                        "POST", LIST_QUERY, 1, "unknown", 200, UNKNOWN_REQUEST):
        raise ValueError("review_proof_unknown_attempt_mismatch")
    if verify_events:
        events = _events(state.root / "events.jsonl")
        expected = {"JL254": {"before": None, "after": hold}}
        for entry in events:
            if (entry.get("phase"), entry.get("approval"), entry.get("changes"), entry.get("datasets")) == (
                    "dataset_holds_operator_applied", approval, expected, ["JL254"]):
                break
        else:
            raise ValueError("review_proof_unknown_ack_missing")
        cleared = next((entry for entry in events if entry.get("phase") == "block_cleared"), {})
        ack = next((entry for entry in events if entry.get("phase") == "block_acknowledged"), {})
        if (cleared.get("reason") != UNKNOWN_REQUEST or ack.get("reason") != UNKNOWN_REQUEST
                or ack.get("approval") != approval
                or not 0 <= (datetime.fromisoformat(ack["at"]) - datetime.fromisoformat(cleared["at"])).total_seconds() <= 1
                or not 0 <= (datetime.fromisoformat(ack["at"]) - datetime.fromisoformat(hold["at"])).total_seconds() <= 120):
            raise ValueError("review_proof_unknown_ack_missing")
    return PROOF_UNKNOWN
