#!/usr/bin/env python3
"""Promote new-province specs offline from stopped sampling instances."""
import argparse
import json
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.dont_write_bytecode = True

from pmos.faults import Fault
from pmos.production_lifecycle import promote


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("province")
    parser.add_argument("--worktree", type=Path, required=True, help="province Git worktree root")
    parser.add_argument("--sample-instance", type=Path, action="append", required=True)
    parser.add_argument("--account-alias", required=True)
    parser.add_argument("--enable", action="append", default=[], metavar="DATASET")
    parser.add_argument("--only", action="append", default=[], metavar="DATASET")
    parser.add_argument("--legacy-spec-dir", type=Path, action="append", default=[], metavar="DIR")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    try:
        result = promote(args.worktree, args.province, args.sample_instance, args.account_alias, enable=args.enable,
                         only=args.only, legacy_spec_dirs=args.legacy_spec_dir, dry_run=args.dry_run)
    except (ValueError, OSError, sqlite3.Error, Fault) as error:
        parser.exit(1, f"{error}\n")
    except (KeyError, TypeError):
        parser.exit(1, "lifecycle_evidence_mismatch\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
