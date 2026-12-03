"""Verify the separately approved recovery of a settled Jilin list brake."""

from datetime import datetime
import hashlib
import re
import time

from .production_jilin_unknown_evidence import LIST_QUERY, PAGE_VIEW_APPROVAL


COOLDOWN_DECISION = "isolate-incomplete-after-cooldown"
HOURLY_COOLDOWN = 30 * 60
DAILY_COOLDOWN = 2 * 60 * 60
BASE_DAY_LIMIT = 8
EXTENDED_DAY_LIMIT = 12
FLEET_CHECK = re.compile(r"^\[设备：原绑定\]\s+(\S+)\s+jilin\s+check_only:\s+([a-z_]+)(?=\s|$)")


def guard_timeout_cooldown(target, counts):
    daily = counts["today"] >= BASE_DAY_LIMIT and counts.get("day_limit", BASE_DAY_LIMIT) == BASE_DAY_LIMIT
    hourly = counts["last_hour"] >= 3
    hard_limit = counts["today"] >= EXTENDED_DAY_LIMIT
    if not (daily or hourly or hard_limit):
        return None
    ended = target["ended_at"]
    return {"tier": "daily" if daily else "hourly" if hourly else "hard_limit", "settled_at": ended,
            "ready_at": None if hard_limit else ended + (DAILY_COOLDOWN if daily else HOURLY_COOLDOWN),
            "day_limit": EXTENDED_DAY_LIMIT if daily else counts.get("day_limit", BASE_DAY_LIMIT)}


def ensure_no_cooldown_requests(db, ended):
    if db.execute("SELECT 1 FROM production_requests WHERE ended_at IS NULL OR "
                  "(started_at>=? AND outcome!='not_sent') LIMIT 1", (ended,)).fetchone():
        raise ValueError("review_timeout_cooldown_requests_present")


def fleet_check_receipt(path):
    if path is None or not path.is_file() or path.is_symlink() or path.stat().st_size > 16384:
        raise ValueError("review_timeout_cooldown_fleet_receipt_invalid")
    raw = path.read_bytes()
    try:
        events = [(datetime.fromisoformat(match[1]), match[2]) for line in raw.decode("utf-8").splitlines()
                  if (match := FLEET_CHECK.match(line))]
    except (ValueError, UnicodeError):
        raise ValueError("review_timeout_cooldown_fleet_receipt_invalid") from None
    if (len(events) != 2 or [event[1] for event in events] != ["started", "logged_in"]
            or any(moment.tzinfo is None for moment, _ in events) or events[0][0] > events[1][0]):
        raise ValueError("review_timeout_cooldown_not_logged_in")
    return {"status": "logged_in", "started_at": events[0][0].timestamp(), "checked_at": events[1][0].timestamp(),
            "sha256": hashlib.sha256(raw).hexdigest()}


def validate_cooldown(ledger, target, counts, fleet, approval, *, now=None):
    if (approval != PAGE_VIEW_APPROVAL or (target["method"], target["path"], target["stage"], target["http_status"],
                                         target["headers_received"], target["response_complete"])
            != ("POST", LIST_QUERY, "response", None, False, False)):
        raise ValueError("review_timeout_cooldown_target_ineligible")
    if counts["today"] >= EXTENDED_DAY_LIMIT:
        raise ValueError("review_timeout_cooldown_hard_limit")
    daily = counts["today"] >= BASE_DAY_LIMIT and counts.get("day_limit", BASE_DAY_LIMIT) == BASE_DAY_LIMIT
    if not daily and counts["last_hour"] < 3:
        raise ValueError("review_timeout_cooldown_threshold_not_reached")
    current = time.time() if now is None else now
    ended = target["ended_at"]
    seconds = DAILY_COOLDOWN if daily else HOURLY_COOLDOWN
    ready_at = ended + seconds
    if current < ready_at:
        raise ValueError("review_timeout_cooldown_active")
    if ledger.unsettled():
        raise ValueError("review_timeout_cooldown_requests_present")
    ensure_no_cooldown_requests(ledger.db, ended)
    if (not fleet or fleet.get("status") != "logged_in"
            or not ready_at <= fleet["started_at"] <= fleet["checked_at"] <= current + 1
            or current - fleet["checked_at"] > 15 * 60):
        raise ValueError("review_timeout_cooldown_not_logged_in")
    return {"tier": "daily" if daily else "hourly", "settled_at": ended, "ready_at": ready_at,
            "day_limit": EXTENDED_DAY_LIMIT if daily else counts.get("day_limit", BASE_DAY_LIMIT), "fleet": fleet}
