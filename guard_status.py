"""Live status page for firmaris_guard.py.

Serves / (status_page.html) and /status.json from a background thread.
GPU is sampled every few seconds (with an hour of history), benchmark
progress is read from the database every minute.
"""
import argparse
import json
import os
import re
import subprocess
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import mysql.connector

from db_env import add_db_args

HERE = os.path.dirname(os.path.abspath(__file__))
PAGE = os.path.join(HERE, 'status_page.html')
GPU_FIELDS = ['util', 'power', 'power_limit', 'temp', 'mem_used', 'mem_total', 'fan', 'clock']


def read_gpu():
    try:
        out = subprocess.run(
            ['nvidia-smi', '--query-gpu=utilization.gpu,power.draw,power.limit,temperature.gpu,'
             'memory.used,memory.total,fan.speed,clocks.sm', '--format=csv,noheader,nounits'],
            capture_output=True, text=True, timeout=10).stdout.strip().splitlines()[0]
        vals = [float(v) if v.strip() not in ('[N/A]', 'N/A') else None for v in out.split(',')]
        return dict(zip(GPU_FIELDS, vals))
    except Exception as e:  # nvidia-smi missing or hung: report, don't crash the guard
        return {'error': str(e)}


def models_from_args(bench_args):
    if '--models' in bench_args:
        i = bench_args.index('--models')
        if i + 1 < len(bench_args):
            return [m.strip() for m in bench_args[i + 1].split(',') if m.strip()]
    return []


class GuardStatus:
    def __init__(self, bench_args, bench_log, idle, client, port=8765, host='0.0.0.0'):
        self.lock = threading.Lock()
        self.models = models_from_args(bench_args)
        self.bench_log = bench_log
        self.idle = idle
        self.client = client
        self.host, self.port = host, port
        self.started_at = time.time()
        self.prompt_texts = {}
        self.commands = []        # 'pause' / 'start' from the page's button, read by the guard loop
        self.manual_pause = False
        self.state = 'starting'
        self.last_activity = None
        self.last_activity_reason = None
        self.foreign_models = []
        self.pauses = 0
        self.events = deque(maxlen=50)
        self.gpu = {}
        self.gpu_history = deque(maxlen=720)  # 1 h at 5 s
        self.db = {}
        self.first_id = None

    # --- updates from the guard loop ---
    def set(self, **kw):
        with self.lock:
            self.__dict__.update(kw)

    def event(self, msg):
        with self.lock:
            self.events.appendleft({'t': time.time(), 'msg': msg})

    # --- background samplers ---
    def _gpu_loop(self):
        while True:
            g = read_gpu()
            with self.lock:
                self.gpu = g
                if 'error' not in g:
                    self.gpu_history.append({'t': time.time(), 'temp': g.get('temp'), 'power': g.get('power'),
                                             'util': g.get('util')})
            time.sleep(5)

    def _db_loop(self):
        p = argparse.ArgumentParser()
        add_db_args(p)
        a = p.parse_args([])
        while True:
            try:
                c = mysql.connector.connect(host=a.host, port=a.port, user=a.user, password=a.password,
                                            database=a.database, connection_timeout=10)
                cur = c.cursor()
                if self.first_id is None:
                    cur.execute("SELECT COALESCE(MAX(id), 0) FROM benchmark_results")
                    self.first_id = cur.fetchone()[0]
                cur.execute("SELECT COUNT(*) FROM prompts")
                total_prompts = cur.fetchone()[0]
                if len(self.prompt_texts) != total_prompts:
                    # first 100 characters of each prompt, shown under the banner
                    cur.execute("SELECT id, LEFT(prompt_text, 100) FROM prompts")
                    texts = {i: ' '.join((t or '').split()) for i, t in cur.fetchall()}
                    with self.lock:
                        self.prompt_texts = texts
                cur.execute("SELECT model, COUNT(DISTINCT prompt_id) FROM benchmark_results GROUP BY model")
                have = dict(cur.fetchall())
                complete = sum(1 for m in self.models if have.get(m, 0) >= total_prompts)
                remaining = sum(total_prompts - have.get(m, 0) for m in self.models if have.get(m, 0) < total_prompts)
                cur.execute("SELECT COUNT(*), SUM(success = 0) FROM benchmark_results WHERE id > %s", (self.first_id,))
                done_session, failed_session = cur.fetchone()
                # generation time of the last 300 answers: pauses for Firmaris don't count
                cur.execute("""SELECT COUNT(*), SUM(COALESCE(total_duration, 60)) FROM
                               (SELECT total_duration FROM benchmark_results ORDER BY id DESC LIMIT 300) x""")
                n, sec = cur.fetchone()
                rate = float(sec) / n if n and sec else None
                c.close()
                with self.lock:
                    self.db = {'total_prompts': total_prompts, 'models_complete': complete,
                               'models_total': len(self.models), 'remaining': remaining,
                               'done_session': done_session, 'failed_session': int(failed_session or 0),
                               'rate': rate, 'eta_s': remaining * rate if rate else None,
                               'updated': time.time()}
            except Exception as e:
                with self.lock:
                    self.db = dict(self.db, error=str(e), updated=time.time())
            time.sleep(60)

    def _bench_position(self):
        """Current model and prompt from the tail of benchmark.py's log."""
        model = prompt = None
        try:
            with open(self.bench_log, 'rb') as f:
                f.seek(max(0, os.path.getsize(self.bench_log) - 100_000))
                lines = f.read().decode('utf-8', errors='replace').splitlines()
        except OSError:
            return None, None
        for line in reversed(lines):
            if prompt is None:
                m = re.match(r'Running prompt (\d+) on model', line)
                if m:
                    prompt = int(m.group(1))
            if line.startswith('Benchmarking model: '):
                model = line.split(': ', 1)[1].strip()
                break
        return model, prompt

    def snapshot(self):
        model, prompt = self._bench_position()
        with self.lock:
            now = time.time()
            quiet = now - self.last_activity if self.last_activity else None
            return {
                'now': now, 'started_at': self.started_at, 'state': self.state,
                'idle_needed': self.idle, 'quiet_s': quiet,
                'resume_in_s': max(0, self.idle - quiet) if quiet is not None and self.state == 'waiting' else None,
                'client': self.client, 'last_activity': self.last_activity,
                'last_activity_reason': self.last_activity_reason, 'foreign_models': self.foreign_models,
                'pauses': self.pauses, 'model': model, 'prompt': prompt, 'manual_pause': self.manual_pause,
                'prompt_text': self.prompt_texts.get(prompt),
                'model_index': self.models.index(model) + 1 if model in self.models else None,
                'gpu': self.gpu, 'gpu_history': list(self.gpu_history), 'db': self.db,
                'events': list(self.events),
            }

    def serve(self):
        status = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path.startswith('/status.json'):
                    body = json.dumps(status.snapshot(), default=str).encode()
                    ctype = 'application/json'
                elif self.path in ('/', '/index.html'):
                    with open(PAGE, 'rb') as f:
                        body = f.read()
                    ctype = 'text/html; charset=utf-8'
                else:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header('Content-Type', ctype)
                self.send_header('Cache-Control', 'no-store')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                # /control?action=pause|start -- the start/pause button on the page
                path, _, query = self.path.partition('?')
                action = dict(kv.partition('=')[::2] for kv in query.split('&') if kv).get('action')
                if path != '/control' or action not in ('pause', 'start'):
                    self.send_error(400)
                    return
                with status.lock:
                    status.commands.append(action)
                    status.manual_pause = action == 'pause'
                self.send_response(204)
                self.end_headers()

            def log_message(self, *a):  # keep the guard log clean
                pass

        server = ThreadingHTTPServer((self.host, self.port), Handler)
        for target in (self._gpu_loop, self._db_loop, server.serve_forever):
            threading.Thread(target=target, daemon=True).start()
        return server
