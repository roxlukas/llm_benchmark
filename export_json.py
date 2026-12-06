"""Export benchmark ratings to a single JSON file for the static browser (browse.html).

Scores come from one judge (evaluation_results.evaluator). Model sizes come from Ollama /api/tags;
models no longer installed get an estimate from model_metadata (parameters x quantization bits).
Open-weight models run at an API provider (named provider/model, e.g. z-ai/glm-5.3-flash) get
parameters, weight format and weight size from Hugging Face, found via OpenRouter's hugging_face_id.
"""
import argparse
import json
import re
import statistics
from datetime import datetime, timezone

import mysql.connector
import requests
from db_env import add_db_args

DIMENSIONS = ['accuracy', 'completeness', 'clarity', 'domain_expertise', 'helpfulness']

# Approximate bits per weight of common GGUF quantizations (used only when the file size is unknown)
QUANT_BITS = {
    'F32': 32, 'F16': 16, 'BF16': 16, 'Q8_0': 8.5, 'Q6_K': 6.6, 'Q5_K_M': 5.7, 'Q5_K_S': 5.5, 'Q5_0': 5.5,
    'Q4_K_M': 4.9, 'Q4_K_S': 4.6, 'Q4_0': 4.5, 'Q4_1': 5.0, 'Q3_K_M': 3.9, 'Q3_K_S': 3.5, 'Q2_K': 2.8,
    'MXFP4': 4.3, 'IQ4_XS': 4.3, 'IQ3_M': 3.7, 'IQ2_M': 2.7,
}
KV_OVERHEAD_GB = 1.5  # runtime buffers + a modest KV cache at default context

# provider/model without an Ollama tag (':...'): run at an API provider, not in our Ollama.
# Ollama names always carry a tag (qwen3.8:27b, hf.co/org/repo:Q6_K, alibayram/smollm3:latest).
API_MODEL = re.compile(r'^[^/:\s]+/[^:\s]+$')
OPENROUTER_MODELS = 'https://openrouter.ai/api/v1/models'
HF_MODEL_API = 'https://huggingface.co/api/models/'


def parse_params_b(text):
    """'20.9B' / '751M' / '7B' -> billions of parameters, or None."""
    if not text:
        return None
    m = re.match(r'\s*([\d.]+)\s*([KMBT])', str(text).strip(), re.I)
    if not m:
        return None
    value, unit = float(m.group(1)), m.group(2).upper()
    return value * {'K': 1e-6, 'M': 1e-3, 'B': 1.0, 'T': 1e3}[unit]


def estimate_size_bytes(params_b, quant):
    if not params_b:
        return None
    bits = QUANT_BITS.get((quant or '').upper(), 4.9)
    return int(params_b * 1e9 * bits / 8)


def is_api_model(name):
    return bool(API_MODEL.match(name))


def openrouter_hf_ids(timeout=15):
    """OpenRouter model id and canonical slug -> Hugging Face repo id (only open-weight models have one)."""
    resp = requests.get(OPENROUTER_MODELS, timeout=timeout)
    resp.raise_for_status()
    ids = {}
    for m in resp.json().get('data', []):
        hf = m.get('hugging_face_id')
        if not hf:
            continue
        for key in (m.get('id'), m.get('canonical_slug')):
            if key:
                ids.setdefault(key, hf)
    return ids


def parse_hf_weights(info):
    """Hugging Face /api/models/<repo> answer -> params_b, size_bytes, quantization, family.

    size_bytes is the sum of the top-level *.safetensors files: the published weights as the provider
    would load them (subfolders such as original/ hold duplicate copies and are skipped)."""
    files = [s for s in info.get('siblings') or []
             if s.get('rfilename', '').endswith('.safetensors') and '/' not in s['rfilename']]
    size_bytes = sum(s.get('size') or 0 for s in files) or None
    st = info.get('safetensors') or {}
    params = st.get('total')
    config = info.get('config') or {}
    quant = ((config.get('quantization_config') or {}).get('quant_method') or '').upper() or None
    if not quant and st.get('parameters'):
        quant = max(st['parameters'].items(), key=lambda kv: kv[1])[0]  # dominant dtype, e.g. BF16
    return {
        'params_b': params / 1e9 if params else None,
        'size_bytes': size_bytes,
        'quantization': quant,
        'family': config.get('model_type'),
    }


def hf_weights(repo, timeout=15):
    resp = requests.get(HF_MODEL_API + repo, timeout=timeout,
                        params={'blobs': 'true', 'expand[]': ['safetensors', 'config', 'siblings']})
    resp.raise_for_status()
    return parse_hf_weights(resp.json())


def api_model_weights(names):
    """name -> (hf_repo, weights) for API models whose open weights are on Hugging Face.

    Network errors only leave the sizes empty; the export itself never fails because of them."""
    names = [n for n in names if is_api_model(n)]
    if not names:
        return {}
    try:
        hf_ids = openrouter_hf_ids()
    except (requests.exceptions.RequestException, ValueError) as e:
        print(f'OpenRouter not reachable ({e}); API models keep sizes from model_metadata')
        return {}
    out = {}
    for name in names:
        repo = hf_ids.get(name)
        if not repo:
            print(f'{name}: no Hugging Face id on OpenRouter (closed weights?)')
            continue
        try:
            out[name] = (repo, hf_weights(repo))
        except (requests.exceptions.RequestException, ValueError) as e:
            print(f'{name}: Hugging Face {repo} not readable ({e})')
    return out


def median(values):
    values = [v for v in values if v is not None]
    return round(statistics.median(values), 1) if values else None


def main():
    p = argparse.ArgumentParser(description=__doc__)
    add_db_args(p)
    p.add_argument('--ollama', default='http://192.168.1.250:11434')
    p.add_argument('--evaluator', default='anthropic/claude-haiku-5-5')
    p.add_argument('--output', default='results.json')
    args = p.parse_args()

    conn = mysql.connector.connect(host=args.host, port=args.port, user=args.user,
                                   password=args.password, database=args.database)
    cur = conn.cursor(dictionary=True)

    installed = {}
    try:
        for m in requests.get(f'{args.ollama}/api/tags', timeout=15).json().get('models', []):
            installed[m['name']] = m
    except requests.exceptions.RequestException as e:
        print(f'Ollama not reachable ({e}); sizes will be estimated')

    cur.execute('SELECT model_name, parameters, quantization, context_length, architecture FROM model_metadata')
    metadata = {r['model_name']: r for r in cur.fetchall()}

    cur.execute(
        """
        SELECT br.id, br.model, br.prompt_id, br.success, br.eval_count, br.eval_duration, p.category,
               er.overall_score, er.accuracy_score, er.completeness_score, er.clarity_score,
               er.domain_expertise_score, er.helpfulness_score
        FROM benchmark_results br
        JOIN prompts p ON p.id = br.prompt_id
        LEFT JOIN evaluation_results er ON er.benchmark_result_id = br.id AND er.evaluator = %s
        """, (args.evaluator,))
    rows = cur.fetchall()
    cur.execute('SELECT category, COUNT(*) AS n FROM prompts GROUP BY category ORDER BY category')
    categories = cur.fetchall()
    conn.close()

    per_model = {}
    for r in rows:
        m = per_model.setdefault(r['model'], {'failed': 0, 'scores': [], 'cat': {}, 'dim': {d: [] for d in DIMENSIONS}, 'tps': []})
        if not r['success']:
            m['failed'] += 1
            continue
        if r['eval_count'] and r['eval_duration']:
            m['tps'].append(r['eval_count'] / (r['eval_duration'] / 1e9))
        if r['overall_score'] is None:
            continue
        m['scores'].append(r['overall_score'])
        m['cat'].setdefault(r['category'], []).append(r['overall_score'])
        for d in DIMENSIONS:
            if r[f'{d}_score'] is not None:
                m['dim'][d].append(r[f'{d}_score'])

    api_weights = api_model_weights([n for n, m in per_model.items() if m['scores'] and n not in installed])

    models = []
    for name, m in sorted(per_model.items()):
        if not m['scores']:
            continue
        meta = metadata.get(name, {})
        tag = installed.get(name)
        details = (tag or {}).get('details', {})
        params_b = parse_params_b(details.get('parameter_size')) or parse_params_b(meta.get('parameters'))
        quant = details.get('quantization_level') or meta.get('quantization')
        family = details.get('family') or meta.get('architecture')
        hf_repo, hf = api_weights.get(name, (None, {}))
        if tag:
            size_bytes, estimated = tag['size'], False
        elif hf.get('size_bytes'):
            # Real size of the published weights; parameters and format from the same repo
            params_b = hf['params_b'] or params_b
            quant = hf['quantization'] or quant
            family = hf['family'] or family
            size_bytes, estimated = hf['size_bytes'], False
        else:
            size_bytes, estimated = estimate_size_bytes(params_b, quant), True
        models.append({
            'name': name,
            'api': is_api_model(name) and not tag,
            'hf_repo': hf_repo,
            'family': family,
            'params_b': round(params_b, 2) if params_b else None,
            'quantization': quant,
            'context_length': details.get('context_length') or meta.get('context_length'),
            'size_bytes': size_bytes,
            'size_estimated': estimated,
            'installed': bool(tag),
            'min_memory_gb': round(size_bytes / 1e9 + KV_OVERHEAD_GB, 1) if size_bytes else None,
            'overall': round(sum(m['scores']) / len(m['scores']), 3),
            'rated': len(m['scores']),
            'failed': m['failed'],
            'categories': {c: {'avg': round(sum(v) / len(v), 3), 'n': len(v)} for c, v in sorted(m['cat'].items())},
            'dimensions': {d: round(sum(v) / len(v), 3) for d, v in m['dim'].items() if v},
            'tokens_per_second': median(m['tps']),
        })

    out = {
        'generated_at': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
        'evaluator': args.evaluator,
        'dimensions': DIMENSIONS,
        'categories': [{'name': c['category'], 'prompts': c['n']} for c in categories],
        'models': models,
    }
    with open(args.output, 'w', encoding='utf-8') as f:
        json.dump(out, f, ensure_ascii=False, indent=1, default=float)  # MySQL AVG/DECIMAL columns come back as Decimal
    unknown = [m['name'] for m in models if not m['size_bytes']]
    print(f"Wrote {args.output}: {len(models)} models, {len(categories)} categories; "
          f"{sum(m['size_estimated'] for m in models)} sizes estimated; no size: {unknown}")


if __name__ == '__main__':
    main()
