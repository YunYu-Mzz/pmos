"""Replay an existing private PDF manifest; never download or modify PDFs."""
from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from pmos.adapters.jilin import classify_two_rules_grids, decode
from pmos.contracts import canonical


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--manifest', type=Path, required=True)
    parser.add_argument('--root', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--reuse-output', type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    if args.output.exists():
        raise SystemExit('immutable_pdf_replay_output_already_exists')
    args.output.mkdir(mode=0o700, parents=True)
    manifest = json.loads(args.manifest.read_text())
    results = []
    for record in manifest['records']:
        source = args.root / record['sha256'] / 'source.pdf' if args.root else Path(record['local_path'])
        if source.is_symlink() or not source.is_file():
            raise ValueError('regular_pdf_original_required')
        raw = source.read_bytes()
        if hashlib.sha256(raw).hexdigest() != record['sha256']:
            raise ValueError('pdf_original_hash_mismatch')
        reused = args.reuse_output / (record['sha256'] + '.parsed.json') if args.reuse_output else None
        if reused and reused.is_file() and not reused.is_symlink():
            prior = json.loads(reused.read_bytes())
            if prior.get('source_sha256') != record['sha256']:
                raise ValueError('reused_pdf_source_binding_changed')
            output = prior
            pagination = output['summary']['pagination']
            classified = classify_two_rules_grids(output['grids'])
            output['numbered_body'] = classified
        else:
            parsed = decode(raw, {'kind': 'pdf_tables', 'source_sha256': record['sha256'],
                             'max_pages': 100, 'allowed_column_counts': [4, 44, 45, 46],
                             'require_table_on_every_page': False})
            classified = classify_two_rules_grids(parsed.rows)
            output = {'source_sha256': record['sha256'], 'summary': parsed.summary(), 'grids': parsed.rows,
                  'numbered_body': classified, 'business_month': record.get('business_month'),
                  'document_type': record.get('type'), 'website_requests': 0}
            pagination = parsed.pagination
        body = canonical(output) + b'\n'
        dest = args.output / (record['sha256'] + '.parsed.json')
        with dest.open('xb') as file:
            file.write(body)
            file.flush()
            os.fsync(file.fileno())
        results.append({'source_sha256': record['sha256'], 'parsed_sha256': hashlib.sha256(body).hexdigest(),
            'pages': pagination['pdf_pages'], 'tables': pagination['tables'],
            'source_column_counts': classified['source_column_counts'],
            'numbered_body_rows': len(classified['body_rows']),
            'numbered_sequence_contiguous': classified['numbered_sequence_contiguous'],
            'first_sequence': classified['first_sequence'], 'last_sequence': classified['last_sequence'],
            'all_cells_kept': True, 'numeric_columns_assigned': False, 'semantic_totals_verified': False,
            'output_file': str(dest), 'reused_prior_offline_grid': bool(reused and reused.is_file())})
    receipt = {'schema': 'jilin-existing-pdf-replay/1', 'at': datetime.now().astimezone().isoformat(),
        'manifest_sha256': hashlib.sha256(args.manifest.read_bytes()).hexdigest(), 'website_requests': 0,
        'files': len(results), 'pages': sum(r['pages'] for r in results), 'results': results}
    with (args.output / 'receipt.json').open('xb') as file:
        file.write(canonical(receipt) + b'\n')
    print(json.dumps(receipt, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
