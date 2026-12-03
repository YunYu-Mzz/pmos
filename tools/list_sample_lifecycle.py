"""List an instance's sampling lifecycle evidence for offline spec review."""
import argparse
import json
from pathlib import Path
import re


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("instance", type=Path, help="province instance directory, or an offline copy")
    args = parser.parse_args()
    root = args.instance / "samples" / "lifecycle"
    records = []
    try:
        for path in root.glob("attempt_*.json"):
            match = re.fullmatch(r"attempt_([1-9][0-9]*)\.json", path.name)
            if not match or path.is_symlink() or not path.is_file():
                continue
            record = json.loads(path.read_text(encoding="utf-8"))
            attempt = int(match[1])
            if not isinstance(record, dict) or record.get("official_attempt_id") != attempt:
                raise ValueError(f"attempt ID mismatch in {path.name}")
            records.append((attempt, record))
    except (OSError, ValueError) as error:
        parser.error(str(error))
    records.sort(key=lambda row: row[0])
    print(json.dumps([record for _, record in records], ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
