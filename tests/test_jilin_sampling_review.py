"""Verify the evidence required to close the settled sampling refusal."""

import hashlib
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from tools import jilin_sampling_review as review


class SamplingReviewTests(unittest.TestCase):
    def test_only_the_completed_permission_refusal_is_reviewable(self):
        with TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            block = root / "state/block.json"
            block.parent.mkdir()
            raw = json.dumps({"at": review.BLOCK_AT, "reason": review.DENIAL, "category": "observation",
                              "keepalive_allowed": False}).encode()
            block.write_bytes(raw)
            digest = hashlib.sha256(raw).hexdigest()
            evidence = root / "evidence/observe.jsonl"
            evidence.parent.mkdir()
            events = [{"at": review.WIRE_START, "event": "business_request", "sequence": 4,
                       "method": "POST", "path": review.TARGET},
                      {"at": review.WIRE_STOP, "event": "observation_stopped", "needs_review": True,
                       "reason": review.DENIAL},
                      {"at": review.WIRE_END, "event": "business_response", "sequence": 4, "outcome": "stopped",
                       "reason": review.DENIAL, "http_status": 200, "business_status": "40302", "source": "request_handler",
                       "headers_received": True, "finish_confirmed": True, "response_complete": True}]
            evidence.write_text("\n".join(map(json.dumps, events)) + "\n")
            with sqlite3.connect(root / "ledger.sqlite3") as db:
                db.executescript("CREATE TABLE attempts(id,dataset,period,scope,kind,reason,outcome); "
                                 "CREATE TABLE sampling_requests(official_attempt_id,sequence,charged,http_status,reason,outcome)")
                self.assertEqual(review.inspect(root, digest)["dataset"], "JL319")
                with self.assertRaisesRegex(ValueError, "sampling_review_block_changed"):
                    review.inspect(root, "0" * 64)
                db.execute("INSERT INTO sampling_requests(outcome) VALUES ('pending')")
                db.commit()
                with self.assertRaisesRegex(ValueError, "sampling_review_unsettled"):
                    review.inspect(root, digest)
            self.assertEqual(block.read_bytes(), raw)
