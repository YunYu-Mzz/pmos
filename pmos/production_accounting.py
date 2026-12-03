"""Durable business-request facts and retry state for the new-province owner."""
import sqlite3

from .browser.observation import EvidenceLog
from .pacing import DAY, wait_seconds

RETRY_MIN_SECONDS = 300
RETRY_MAX_SECONDS = 1800
RETRY_MAX_ATTEMPTS = 24
RETRY_MAX_AGE = 12 * 3600
SCHEMA = """
CREATE TABLE IF NOT EXISTS production_budget(
  singleton INTEGER PRIMARY KEY CHECK(singleton=1), used INTEGER NOT NULL CHECK(used>=0));
INSERT OR IGNORE INTO production_budget VALUES(1,0);
CREATE TABLE IF NOT EXISTS production_requests(
  run TEXT NOT NULL, sequence INTEGER NOT NULL, attempt_id INTEGER,
  started_at REAL NOT NULL, ended_at REAL, charged INTEGER NOT NULL,
  outcome TEXT NOT NULL, method TEXT, path TEXT, http_status INTEGER, reason TEXT,
  PRIMARY KEY(run,sequence));
CREATE INDEX IF NOT EXISTS production_requests_charge ON production_requests(started_at) WHERE charged=1;
CREATE INDEX IF NOT EXISTS production_requests_pending ON production_requests(attempt_id) WHERE outcome='pending';
CREATE INDEX IF NOT EXISTS production_requests_end ON production_requests(ended_at) WHERE charged=1;
CREATE TABLE IF NOT EXISTS production_retry(
  singleton INTEGER PRIMARY KEY CHECK(singleton=1), started_at REAL NOT NULL,
  failures INTEGER NOT NULL, retry_at REAL, reason TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS production_sample_pages(
  identity_key TEXT PRIMARY KEY, path TEXT NOT NULL, sha256 TEXT NOT NULL, state TEXT NOT NULL);
"""


def initialize_accounting(ledger):
    ledger.db.executescript(SCHEMA)


def retry_state(db, now):
    row = db.execute("SELECT started_at,failures,retry_at,reason FROM production_retry").fetchone()
    if row is None:
        return None
    value = dict(zip(("started_at", "failures", "retry_at", "reason"), row))
    value["exhausted"] = value["retry_at"] is None or now >= value["started_at"] + RETRY_MAX_AGE
    if value["exhausted"]:
        value["retry_at"] = None
    return {**value, "max_attempts": RETRY_MAX_ATTEMPTS, "max_age_seconds": RETRY_MAX_AGE}


def request_metrics(db, now):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='production_requests'").fetchone():
        return {}
    hour, day, unavailable = db.execute(
        "SELECT COUNT(*) FILTER (WHERE charged=1 AND started_at>=?),"
        " COUNT(*) FILTER (WHERE charged=1),COUNT(*) FILTER (WHERE outcome='unavailable')"
        " FROM production_requests WHERE started_at BETWEEN ? AND ?",
        (now - 3600, now - DAY, now)).fetchone()
    used = db.execute("SELECT used FROM production_budget").fetchone()[0]
    pending = db.execute("SELECT COUNT(*) FROM production_requests WHERE outcome='pending'").fetchone()[0]
    return {"business_requests": {"charged_last_hour": hour, "charged_24h": day, "unavailable_24h": unavailable,
                                  "used": used, "pending": pending},
            "site_retry": retry_state(db, now)}


def reset_exhausted_retry(ledger):
    retry = retry_state(ledger.db, ledger.clock())
    if retry and retry["exhausted"]:
        ledger._write("DELETE FROM production_retry WHERE singleton=1 AND started_at=? AND failures=?",
                      (retry["started_at"], retry["failures"]))


def last_response_end(ledger):
    return ledger.db.execute(
        "SELECT COALESCE(MAX(ended_at),0) FROM production_requests WHERE charged=1"
    ).fetchone()[0]


def pacing_wait(ledger, policy, *, lane=None):
    now = ledger.clock()
    starts = None
    if policy.max_per_hour is not None or policy.max_per_day is not None:
        starts = [row[0] for row in ledger.db.execute(
            "SELECT started_at FROM production_requests WHERE charged=1 AND started_at>=? ORDER BY started_at",
            (now - DAY,))]
    return wait_seconds(policy, now, last_response_end(ledger), starts, charged=True, lane=lane)


class ProductionLog(EvidenceLog):
    def __init__(self, ledger, run):
        super().__init__(ledger.path.parent / "evidence/production_requests.jsonl")
        self.ledger, self.run, self.attempt = ledger, run, None

    def entry_unavailable(self, reason):
        db = self.ledger.db
        db.execute("BEGIN IMMEDIATE")
        try:
            self._retry(db, self.ledger.clock(), reason)
            db.execute("COMMIT")
        except BaseException:
            db.execute("ROLLBACK")
            raise

    def append(self, record):
        event = record["event"]
        if event == "business_request":
            # Keep structural evidence before reserving the slot. The SQLite
            # pending row is the final write before the route may continue.
            super().append({**record, "run": self.run, "official_attempt_id": self.attempt})
            self._business(record)
            return
        if event in ("business_response", "business_aborted"):
            self._business(record)
        super().append({**record, "run": self.run, "official_attempt_id": self.attempt})

    def _business(self, record):
        db, now = self.ledger.db, self.ledger.clock()
        key = (self.run, record["sequence"])
        event, outcome = record["event"], record.get("outcome")
        reason = record.get("reason")
        try:
            db.execute("BEGIN IMMEDIATE")
            if event == "business_request":
                budget = self.ledger.request_budget()
                if self.attempt is None or (budget is not None and self.ledger.attempts_since_handoff() >= budget):
                    raise ValueError("production_admission_lost")
                db.execute("UPDATE production_budget SET used=used+1")
                db.execute("INSERT INTO production_requests VALUES(?,?,?,?,NULL,1,'pending',?,?,NULL,NULL)",
                           (*key, self.attempt, now, record["method"], record["path"]))
            elif event == "business_aborted":
                db.execute("INSERT INTO production_requests VALUES(?,?,?,?,?,0,'not_sent',?,?,NULL,?)",
                           (*key, self.attempt, now, now, record.get("method"), record.get("path"), reason))
            else:
                charged = int(outcome != "unavailable")
                changed = db.execute(
                    "UPDATE production_requests SET ended_at=?,charged=?,outcome=?,http_status=?,reason=? "
                    "WHERE run=? AND sequence=? AND outcome='pending'",
                    (now, charged, outcome, record.get("http_status"), reason, *key))
                if changed.rowcount != 1:
                    raise ValueError("production_request_fact_missing")
                if not charged:
                    db.execute("UPDATE production_budget SET used=used-1")
                    self._retry(db, now, reason)
                elif record.get("http_status") is not None:
                    db.execute("DELETE FROM production_retry")
            db.execute("COMMIT")
        except (sqlite3.Error, ValueError):
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise ValueError("production_request_ledger_write_failed") from None

    @staticmethod
    def _retry(db, now, reason):
        previous = retry_state(db, now)
        first = previous["started_at"] if previous else now
        failures = previous["failures"] + 1 if previous else 1
        delay = min(RETRY_MAX_SECONDS, RETRY_MIN_SECONDS * 2 ** min(5, failures - 1))
        retry_at = now + delay
        if failures >= RETRY_MAX_ATTEMPTS or retry_at >= first + RETRY_MAX_AGE:
            retry_at = None
        db.execute("INSERT OR REPLACE INTO production_retry VALUES(1,?,?,?,?)",
                   (first, failures, retry_at, reason))
