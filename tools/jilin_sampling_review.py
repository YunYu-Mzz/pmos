"""Review the settled JL319 permission refusal before a separate Jilin sampling window."""

import argparse
from contextlib import closing
import fcntl
import hashlib
import json
import os
import re
import sqlite3

from pmos.browser.observation import EvidenceLog, province_owner
from pmos.production_jilin_filter_coverage import APPROVAL
from pmos.province import Province
from pmos.state import StateStore


DENIAL = "observation_business_denied"
BLOCK_AT = "2026-11-26T08:31:26+08:00"
WIRE_START = "2026-11-26T00:31:26.855+00:00"
WIRE_STOP = "2026-11-26T00:31:26.989+00:00"
WIRE_END = "2026-11-26T00:31:26.990+00:00"
TARGET = "/px-settlement-infpubquery/membersDisclosureNew/queryMemberBoById"
JL253_ISOLATION = "isolated:consumed_identity_requires_review"
JL253_REVIEW = "98f81bd8584cccbeb72a751971e806792189e86b05ccb1bb75c486ac56ef30da"


def _reviewed_jl253(instance):
    path = instance.parent / "jilin-prod/jilin/ledger.sqlite3"
    if not path.is_file() or path.resolve() != path:
        return False
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        receipt = db.execute("SELECT approval,receipt_json FROM production_consumed_reviews WHERE block_sha256=?",
                             (JL253_REVIEW,)).fetchone()
        task = db.execute("SELECT status,reason,artifact_sha256 FROM tasks WHERE (dataset,period,scope)=('JL253','2026-01-01','')"
                          ).fetchone()
        legacy = db.execute("SELECT state,consumed FROM legacy_records WHERE legacy_key='sample-attempt:56'").fetchone()
    if not receipt or receipt[0] != APPROVAL or task != ("failed", JL253_ISOLATION, None) or legacy != ("unknown", 1):
        return False
    expected = {"action": "isolate", "dataset": "JL253", "period": "2026-01-01", "scope": "", "outcome": "failed",
                "reason": JL253_ISOLATION, "matches": [{"action": "isolate", "code": JL253_ISOLATION.split(":")[1],
                "formal": [], "page": 1, "sampling": [{"ref": "sample-attempt:56", "status": "unknown"}]}]}
    return expected in json.loads(receipt[1])


def inspect(instance, expected_sha256):
    block_path = instance / "state/block.json"
    if not block_path.is_file() or block_path.resolve() != block_path:
        raise ValueError("sampling_review_block_missing")
    raw_block = block_path.read_bytes()
    block = json.loads(raw_block)
    if (hashlib.sha256(raw_block).hexdigest() != expected_sha256
            or (block.get("reason"), block.get("at"), block.get("category"), block.get("keepalive_allowed"))
            != (DENIAL, BLOCK_AT, "observation", False)):
        raise ValueError("sampling_review_block_changed")
    evidence = instance / "evidence/observe.jsonl"
    if not evidence.is_file() or evidence.resolve() != evidence:
        raise ValueError("sampling_review_evidence_missing")
    events = {}
    with evidence.open() as stream:
        for line in stream:
            row = json.loads(line)
            at = row["at"]
            if at in (WIRE_START, WIRE_STOP, WIRE_END):
                if at in events:
                    raise ValueError("sampling_review_evidence_ambiguous")
                events[at] = row
            if at > WIRE_END and row["event"] in {"business_request", "business_response", "observation_stopped"}:
                raise ValueError("sampling_review_newer_request")
    launch, stop, reply = (events.get(moment, {}) for moment in (WIRE_START, WIRE_STOP, WIRE_END))
    if ((launch.get("event"), launch.get("sequence"), launch.get("method"), launch.get("path"))
            != ("business_request", 4, "POST", TARGET)
            or (stop.get("event"), stop.get("reason"), stop.get("needs_review")) != ("observation_stopped", DENIAL, True)
            or (reply.get("event"), reply.get("sequence"), reply.get("outcome"), reply.get("reason"),
                reply.get("http_status"), reply.get("business_status"), reply.get("source"))
            != ("business_response", 4, "stopped", DENIAL, 200, "40302", "request_handler")
            or any(reply.get(key) is not True for key in ("headers_received", "finish_confirmed", "response_complete"))):
        raise ValueError("sampling_review_evidence_changed")
    ledger = instance / "ledger.sqlite3"
    if not ledger.is_file() or ledger.resolve() != ledger:
        raise ValueError("sampling_review_ledger_missing")
    with closing(sqlite3.connect(ledger.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        if (db.execute("SELECT 1 FROM attempts WHERE outcome='pending' LIMIT 1").fetchone()
                or db.execute("SELECT 1 FROM sampling_requests WHERE outcome='pending' LIMIT 1").fetchone()):
            raise ValueError("sampling_review_unsettled")
        unknown_attempts = db.execute("SELECT id,dataset,period,scope,kind,reason FROM attempts WHERE outcome='unknown'").fetchall()
        unknown_requests = db.execute("SELECT official_attempt_id,sequence,charged,http_status,reason FROM sampling_requests "
                                      "WHERE outcome='unknown'").fetchall()
        if (unknown_attempts or unknown_requests) and not (
                unknown_attempts == [(56, "JL253", "2026-01-01", "p1", "sample", "sampling_gate_blocked")]
                and unknown_requests == [(56, 1, 1, None, None)] and _reviewed_jl253(instance)):
            raise ValueError("sampling_review_unsettled")
    return {"dataset": "JL319", "reason": DENIAL, "business_status": "40302", "sequence": 4,
            "block_sha256": expected_sha256, "conclusion": "account_has_no_query_permission"}


def review(province, expected_sha256, approval, *, apply=False):
    if province.id != "jilin" or approval != APPROVAL or not re.fullmatch(r"[0-9a-f]{64}", expected_sha256):
        raise ValueError("sampling_review_approval_required")
    if json.loads((province.directory / "province.json").read_bytes()).get("release", {}).get("mode") != "sampling":
        raise ValueError("sampling_release_mode_required")
    instance = province.instance().resolve()
    if not apply:
        return inspect(instance, expected_sha256)
    with province_owner("jilin", create=False):
        path = instance / "observation.lock"
        descriptor = os.open(path, os.O_RDWR | os.O_NOFOLLOW)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            receipt = inspect(instance, expected_sha256)
            state = StateStore(instance / "state")
            EvidenceLog(instance / "operations.jsonl").append({"province": "jilin", "command": "review-sampling-denial",
                                                               "approval": approval, "arguments": receipt})
            state.clear_block(DENIAL)
            state.event("sampling_denial_reviewed", approval=approval, **receipt)
        finally:
            os.close(descriptor)
    return {**receipt, "reviewed": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--block-sha256", required=True)
    parser.add_argument("--approval", required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    try:
        result = review(Province.load("jilin"), args.block_sha256, args.approval, apply=args.apply)
    except (OSError, ValueError, KeyError, sqlite3.Error) as error:
        reason = str(error)
        parser.exit(2, f"error: {reason if re.fullmatch(r'[a-z0-9_]+', reason) else type(error).__name__}\n")
    print(json.dumps(result))


if __name__ == "__main__":
    main()
