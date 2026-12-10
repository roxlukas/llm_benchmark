"""Deterministic JSON check for categories that require a JSON reply (default: "Metadata extraction").

For each model it reports how many responses are:
  strict  - the whole reply parses with json.loads and is an object,
  fenced  - parses only after stripping a ```json fence / <think> block (the prompt forbids fences),
  embedded- prose (often leaked reasoning) before a JSON object that ends the reply,
  keys    - any of the above AND has exactly the top-level keys the prompt's structure names.

The expected keys are read from the "Struktura odpowiedzi:" block of the prompt (example object or
JSON Schema "properties"). Complements the LLM judge, which can be lenient about format.

    python json_check.py
    python json_check.py --model "qwen4:35b" --show-failures
"""
import argparse
import json
import re
from collections import defaultdict

import mysql.connector

from db_env import add_db_args

STRUCTURE_RE = re.compile(r'Struktura odpowiedzi:\n(\{.*?\n\})\n', re.DOTALL)
FENCE_RE = re.compile(r'^```(?:json)?\s*(.*?)\s*```$', re.DOTALL | re.IGNORECASE)
THINK_RE = re.compile(r'<think>.*?</think>', re.DOTALL)


def expected_keys(prompt_text):
    """Top-level keys named by the structure in the prompt, or None if it cannot be read."""
    m = STRUCTURE_RE.search(prompt_text)
    if not m:
        return None
    block = m.group(1)
    try:
        schema = json.loads(block)
        if isinstance(schema.get('properties'), dict):
            return set(schema['properties'])
    except json.JSONDecodeError:
        pass
    # Example objects are not valid JSON (they contain descriptions), so take keys at nesting depth 1
    keys, depth = set(), 0
    for tok in re.finditer(r'"((?:[^"\\]|\\.)*)"\s*:|[{}\[\]]', block):
        t = tok.group(0)
        if t in '{[':
            depth += 1
        elif t in '}]':
            depth -= 1
        elif depth == 1:
            keys.add(tok.group(1))
    return keys or None


def classify(response):
    """Return (kind, obj): kind is 'strict', 'fenced' or 'invalid'."""
    text = (response or '').strip()
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return 'strict', obj
    except json.JSONDecodeError:
        pass
    text = THINK_RE.sub('', text).strip()
    m = FENCE_RE.match(text)
    if m:
        text = m.group(1)
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return 'fenced', obj
    except json.JSONDecodeError:
        pass
    # Prose (often leaked reasoning) followed by a JSON object that runs to the end of the reply
    decoder = json.JSONDecoder()
    for m in re.finditer(r'\{', text):
        try:
            obj, end = decoder.raw_decode(text, m.start())
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and not text[end:].strip(' \t\r\n`'):
            return 'embedded', obj
    return 'invalid', None


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--category', default='Metadata extraction')
    parser.add_argument('--model', help='only this model')
    parser.add_argument('--show-failures', action='store_true', help='print what went wrong per response')
    add_db_args(parser)
    args = parser.parse_args()

    conn = mysql.connector.connect(host=args.host, port=args.port, user=args.user,
                                   password=args.password, database=args.database)
    cur = conn.cursor(dictionary=True)
    query = ('SELECT br.model, br.prompt_id, br.response_text, p.prompt_text FROM benchmark_results br '
             'JOIN prompts p ON p.id = br.prompt_id WHERE p.category = %s AND br.success = 1')
    params = [args.category]
    if args.model:
        query += ' AND br.model = %s'
        params.append(args.model)
    cur.execute(query + ' ORDER BY br.model, br.prompt_id', params)
    rows = cur.fetchall()
    conn.close()
    if not rows:
        print(f'No successful responses for category "{args.category}"')
        return

    stats = defaultdict(lambda: defaultdict(int))
    for r in rows:
        s = stats[r['model']]
        s['n'] += 1
        kind, obj = classify(r['response_text'])
        s[kind] += 1
        want = expected_keys(r['prompt_text'])
        ok_keys = obj is not None and (want is None or set(obj) == want)
        s['keys'] += ok_keys
        if args.show_failures and (kind != 'strict' or not ok_keys):
            detail = kind
            if obj is not None and want is not None and set(obj) != want:
                detail += f'; missing {sorted(want - set(obj))}, extra {sorted(set(obj) - want)}'
            print(f"  {r['model']}  prompt {r['prompt_id']}: {detail}")

    print(f'\n{"model":40s} {"n":>3s} {"strict":>7s} {"fenced":>7s} {"embedded":>8s} {"invalid":>7s} {"keys ok":>8s}')
    for model, s in sorted(stats.items(), key=lambda kv: (-kv[1]['keys'] / kv[1]['n'], -kv[1]['strict'] / kv[1]['n'], kv[0])):
        pct = lambda k: f"{100 * s[k] / s['n']:6.0f}%"
        print(f"{model:40s} {s['n']:3d} {pct('strict')} {pct('fenced')} {pct('embedded'):>8s} {pct('invalid')} {pct('keys'):>8s}")


if __name__ == '__main__':
    main()
