"""Run benchmark.py only while Firmaris (a remote Ollama client) is idle.

Firmaris shares this machine's Ollama. While it works, the benchmark is killed
(its in-flight prompt is not saved, so benchmark.py retries it later) and its
model is unloaded. Once Firmaris has been quiet for --idle seconds and none of
its models is loaded any more, the benchmark is started again; benchmark.py
skips prompts that already have results.

Activity signals, polled every --poll seconds:
  * a TCP connection from --client to the Ollama port that stays open for
    --min-conn seconds (a request being served; Firmaris's health checks
    open and close a connection within a second and are ignored),
  * a model other than the benchmark's current one being loaded, or its
    expires_at moving (Ollama pushes it forward after every request).

Usage:
  python firmaris_guard.py --log run.log -- --models "a,b,c"
Everything after "--" is passed to benchmark.py.
"""
import argparse
import os
import subprocess
import sys
import time
from datetime import datetime

import psutil
import requests

HERE = os.path.dirname(os.path.abspath(__file__))
STATUS = None  # GuardStatus when the status page is on


def say(msg):
    print(f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}", flush=True)
    if STATUS:
        STATUS.event(msg)


def client_ports(client_ip, port):
    return {c.raddr.port for c in psutil.net_connections('tcp')
            if c.laddr and c.laddr.port == port and c.raddr and c.raddr.ip == client_ip
            and c.status == psutil.CONN_ESTABLISHED}


def loaded_models(ollama):
    try:
        r = requests.get(f"{ollama}/api/ps", timeout=5)
        r.raise_for_status()
        return {m['name']: m.get('expires_at') for m in r.json().get('models', [])}
    except requests.RequestException as e:
        say(f"warning: cannot read {ollama}/api/ps: {e}")
        return None


def current_bench_model(log_path):
    """Model benchmark.py is working on, from the last 'Benchmarking model:' line of its log."""
    try:
        with open(log_path, 'rb') as f:
            f.seek(max(0, os.path.getsize(log_path) - 200_000))
            tail = f.read().decode('utf-8', errors='replace')
    except OSError:
        return None
    for line in reversed(tail.splitlines()):
        if line.startswith('Benchmarking model: '):
            return line.split(': ', 1)[1].strip()
    return None


def unload(ollama, model):
    try:
        requests.post(f"{ollama}/api/generate", json={'model': model, 'keep_alive': 0}, timeout=30)
        say(f"unloaded {model}")
    except requests.RequestException as e:
        say(f"warning: could not unload {model}: {e}")


def main():
    if '--' in sys.argv:
        i = sys.argv.index('--')
        own, bench_args = sys.argv[1:i], sys.argv[i + 1:]
    else:
        own, bench_args = sys.argv[1:], []
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--client', default='192.168.1.205', help='IP of the Firmaris host (default 192.168.1.205)')
    p.add_argument('--ollama', default='http://localhost:11434')
    p.add_argument('--ollama-port', type=int, default=11434)
    p.add_argument('--idle', type=int, default=240, help='quiet seconds before resuming (default 240)')
    p.add_argument('--poll', type=float, default=2.0, help='poll interval in seconds (default 2)')
    p.add_argument('--min-conn', type=float, default=2.0,
                   help='a connection open this long counts as a request (default 2 s; shorter = health check)')
    p.add_argument('--log', required=True, help='file that receives benchmark.py output (appended)')
    p.add_argument('--status-host', default='0.0.0.0', help='status page address (default 0.0.0.0 = LAN)')
    p.add_argument('--status-port', type=int, default=8765, help='status page port (default 8765)')
    p.add_argument('--no-status', action='store_true', help='do not serve the status page')
    args = p.parse_args(own)

    global STATUS
    if not args.no_status:
        from guard_status import GuardStatus
        STATUS = GuardStatus(bench_args, args.log, args.idle, args.client, args.status_port, args.status_host)
        STATUS.serve()
        say(f"status page on http://{args.status_host}:{args.status_port}/")

    def status(**kw):
        if STATUS:
            STATUS.set(**kw)

    child = None
    log_f = None
    last_activity = 0.0
    # ports open at startup are idle keep-alive connections: don't count them
    port_seen = {p: 0.0 for p in client_ports(args.client, args.ollama_port)}
    counted = set(port_seen)
    prev_models = loaded_models(args.ollama) or {}
    pauses = 0
    manual_pause = False  # paused with the page's button: don't resume on our own
    recent_bench = {}  # benchmark's own models -> last time seen as current (ignore their expires_at moves)

    def start():
        nonlocal child, log_f
        log_f = open(args.log, 'a', encoding='utf-8')
        env = dict(os.environ, PYTHONIOENCODING='utf-8')
        child = subprocess.Popen([sys.executable, '-u', os.path.join(HERE, 'benchmark.py'), *bench_args],
                                 cwd=HERE, stdout=log_f, stderr=subprocess.STDOUT, env=env)
        say(f"benchmark started (pid {child.pid})")
        status(state='running')

    def stop(reason):
        nonlocal child, log_f
        model = current_bench_model(args.log)
        child.kill()  # closes its HTTP request, so Ollama cancels the generation
        child.wait()
        log_f.write(f"\n[firmaris_guard] benchmark stopped: {reason}\n")
        log_f.close()
        child, log_f = None, None
        say(f"benchmark stopped: {reason}")
        status(state='waiting')
        if model:
            unload(args.ollama, model)

    say(f"watching {args.client} -> port {args.ollama_port}; resume after {args.idle}s idle")
    try:
        while True:
            ports = client_ports(args.client, args.ollama_port)
            models = loaded_models(args.ollama)
            bench_model = current_bench_model(args.log) if child else None
            if bench_model:
                recent_bench[bench_model] = time.time()

            reasons = []
            t = time.time()
            for p_ in ports:
                port_seen.setdefault(p_, t)
            for p_ in list(port_seen):
                if p_ not in ports:
                    del port_seen[p_]
                    counted.discard(p_)
            long_open = [p_ for p_, t0 in port_seen.items() if p_ not in counted and t - t0 >= args.min_conn]
            if long_open:
                counted.update(long_open)
                reasons.append(f"request from {args.client} ({len(long_open)} connection(s) open >= {args.min_conn:g}s)")
            if models is not None:
                for name, exp in models.items():
                    if time.time() - recent_bench.get(name, 0) < 60:
                        continue  # the benchmark's current or just-finished model
                    if name not in prev_models:
                        reasons.append(f"{name} loaded")
                    elif exp != prev_models[name]:
                        reasons.append(f"{name} used")
                prev_models = models

            if STATUS:
                with STATUS.lock:
                    commands, STATUS.commands = STATUS.commands, []
                for cmd in commands:
                    if cmd == 'pause' and not manual_pause:
                        manual_pause = True
                        say("paused by hand from the status page")
                        if child:
                            stop("paused by hand")
                    elif cmd == 'start':
                        manual_pause = False
                        if not child:
                            say("started by hand from the status page")
                            start()

            now = time.time()
            if models is not None:
                status(foreign_models=[n for n in models if time.time() - recent_bench.get(n, 0) >= 60])
            if reasons:
                last_activity = now
                status(last_activity=now, last_activity_reason=", ".join(reasons))
                say("Firmaris activity: " + ", ".join(reasons) + ("" if child else " (benchmark paused)"))
                if child:
                    pauses += 1
                    status(pauses=pauses)
                    stop("Firmaris active: " + ", ".join(reasons))

            if child and child.poll() is not None:
                code = child.returncode
                log_f.close()
                say(f"benchmark finished with exit code {code} after {pauses} pause(s)")
                if STATUS:
                    status(state='finished')
                    while True:  # keep the status page up until the guard is stopped
                        time.sleep(60)
                return code

            if not child:
                status(state='paused' if manual_pause else 'waiting')
                foreign = [n for n in (models or {})]
                quiet = now - last_activity
                if not manual_pause and quiet >= args.idle and not foreign and models is not None:
                    start()
            time.sleep(args.poll)
    except KeyboardInterrupt:
        if child:
            stop("guard interrupted")
        return 130


if __name__ == '__main__':
    sys.exit(main())
