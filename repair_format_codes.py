"""Repair provable duplicate prefixes in a fresh translation JSON export.

Preview: python repair_format_codes.py input.json
New export: python repair_format_codes.py input.json --output repaired.json
Original export, caches, review database and maps are never written.
"""
import argparse
from copy import deepcopy
import json
from pathlib import Path
from format_codes import repair_duplicate_prefix


def repair_export(data):
    result = deepcopy(data)
    changed, manual = 0, 0
    for row in result.get('entries', []):
        fixed = repair_duplicate_prefix(row.get('original_text'), row.get('translation'))
        if fixed is None:
            continue
        if row.get('translation_state', 'draft') != 'draft':
            manual += 1
            continue
        row['translation'] = fixed
        # An unconfirmed import must not become confirmed merely by this repair.
        if row.get('needs_writeback_confirmation'):
            row['needs_writeback_confirmation'] = True
        changed += 1
    return result, dict(repaired_draft_positions=changed, manual_review_positions=manual)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('input', type=Path)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    data = json.loads(args.input.read_text(encoding='utf-8-sig'))
    result, summary = repair_export(data)
    if args.output:
        if args.output.resolve() == args.input.resolve():
            parser.error('输出必须使用新文件，不能覆盖原件')
        # Exclusive creation prevents accidentally replacing any existing file.
        with args.output.open('x', encoding='utf-8') as handle:
            json.dump(result, handle, ensure_ascii=False, indent=2)
    print(json.dumps(summary, ensure_ascii=False))


if __name__ == '__main__':
    main()
