"""Import prompts from a JSON file (list of {category, tags, prompt_text, goldenAnswer}) into the prompts table.

A prompt whose text is already in the table is skipped, so the import can be re-run safely.

    python import_prompts.py metadata_prompts.json
    python import_prompts.py metadata_prompts.json --dry-run
"""
import argparse
import json

import mysql.connector

from db_env import add_db_args


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('file', help='JSON file with a list of prompts')
    parser.add_argument('--dry-run', action='store_true', help='only report what would be inserted')
    add_db_args(parser)
    args = parser.parse_args()

    with open(args.file, encoding='utf-8') as fh:
        prompts = json.load(fh)
    for i, p in enumerate(prompts):
        if not p.get('prompt_text') or not p.get('category'):
            raise SystemExit(f'prompt #{i} has no prompt_text or category')
        # The prompts table is 3-byte utf8: emoji and other non-BMP characters are rejected by MySQL
        wide = {c for v in p.values() if isinstance(v, str) for c in v if ord(c) > 0xFFFF}
        if wide:
            raise SystemExit(f'prompt #{i} contains characters the utf8 prompts table cannot store: {" ".join(sorted(wide))}')

    conn = mysql.connector.connect(host=args.host, port=args.port, user=args.user,
                                   password=args.password, database=args.database)
    cur = conn.cursor()
    added = skipped = 0
    for p in prompts:
        cur.execute('SELECT id FROM prompts WHERE prompt_text = %s', (p['prompt_text'],))
        if cur.fetchone():
            skipped += 1
            continue
        if not args.dry_run:
            cur.execute('INSERT INTO prompts (prompt_text, category, tags, goldenAnswer) VALUES (%s, %s, %s, %s)',
                        (p['prompt_text'], p['category'], p.get('tags'), p.get('goldenAnswer')))
        added += 1
    if not args.dry_run:
        conn.commit()
    cats = sorted({p['category'] for p in prompts})
    print(f"{'Would add' if args.dry_run else 'Added'} {added}, skipped {skipped} already present ({', '.join(cats)})")
    conn.close()


if __name__ == '__main__':
    main()
