"""Verify retained production response bytes against their attempt receipts."""
import hashlib
import json
from pathlib import Path
import re

from .archive import EXTENSIONS


def decoder_original_sha(ledger, attempt):
    if ledger._table_exists("production_decoder_quarantines"):
        row = ledger.db.execute("SELECT source_sha256 FROM production_decoder_quarantines WHERE attempt_id=?",
                                (attempt,)).fetchone()
        if row is not None:
            return row[0]
    return None


def read_attempt_original(instance, province, entry, *, quarantined):
    root = instance / ("quarantine" if quarantined else "responses")
    manifest = root / "manifest.jsonl"
    if manifest.resolve() != manifest or not manifest.is_file():
        raise ValueError("quarantined_manifest_missing")
    scope = f"attempt_{entry['id']}"
    matches = []
    with manifest.open(encoding="utf-8") as stream:
        for line in stream:
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except ValueError:
                raise ValueError("quarantined_manifest_invalid") from None
            if not isinstance(record, dict):
                raise ValueError("quarantined_manifest_invalid")
            if record.get("scope") == scope:
                matches.append(record)
    if len(matches) != 1:
        raise ValueError("quarantined_manifest_entry_not_unique")
    record, = matches
    dataset, period = entry["dataset"], entry["period"]
    digest, size, relative = record.get("sha256"), record.get("size"), record.get("path")
    expected_fields = {"province": province, "dataset": dataset, "period": period}
    if quarantined:
        expected_fields["reason"] = entry["reason"]
    else:
        expected_fields["outcome"] = "saved" if entry["outcome"] == "success" else "empty"
    if (any(record.get(key) != expected for key, expected in expected_fields.items())
            or not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest)
            or (entry.get("decoder_sha256") is not None and entry["decoder_sha256"] != digest)
            or type(size) is not int or size < 1 or not isinstance(relative, str)):
        raise ValueError("quarantined_manifest_entry_mismatch")
    extension = ".bin" if quarantined else Path(relative).suffix
    expected = Path(dataset) / period / scope / (digest + extension)
    path = root / expected
    if (extension not in EXTENSIONS or relative != expected.as_posix() or not path.is_relative_to(root)
            or path.resolve() != path or not path.is_file()):
        raise ValueError("quarantined_original_missing_or_invalid_path")
    if path.stat().st_size != size:
        raise ValueError("quarantined_original_size_mismatch")
    raw = path.read_bytes()
    if len(raw) != size or hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("quarantined_original_hash_mismatch")
    return raw, digest
