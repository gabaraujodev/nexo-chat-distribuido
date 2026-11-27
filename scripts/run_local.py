#!/usr/bin/env python3
r"""Inicia todos os serviços em processos reais, sem precisar de Docker.

Windows: .venv\Scripts\python.exe scripts\run_local.py
Linux/macOS: python scripts/run_local.py --no-browser
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import secrets
import signal
import socket
import subprocess
import sys
import time
import urllib.request
import webbrowser

ROOT = Path(__file__).resolve().parents[1]


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chat-replicas", type=int, default=2)
    parser.add_argument("--auth-replicas", type=int, default=2)
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--host", default="127.0.0.1", help="Endereço público do gateway; serviços internos usam loopback.")
    parser.add_argument("--data-dir", type=Path, default=ROOT / "data")
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    if not 1 <= args.chat_replicas <= 8 or not 1 <= args.auth_replicas <= 8:
        parser.error("Use entre 1 e 8 réplicas por serviço.")
    if not 1024 <= args.port <= 65000:
        parser.error("Use uma porta entre 1024 e 65000.")
    return args


def main():
    args = parse_args()
    data = args.data_dir.resolve()
    data.mkdir(parents=True, exist_ok=True)
    logs = data / "logs"
    logs.mkdir(exist_ok=True)
    secret_path = data / "secrets.json"
    if secret_path.exists():
        credentials = json.loads(secret_path.read_text(encoding="utf-8"))
    else:
        credentials = {"JWT_SECRET": secrets.token_urlsafe(48), "INTERNAL_TOKEN": secrets.token_urlsafe(48)}
        fd = os.open(secret_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(credentials, stream)
    env = dict(os.environ)
    env.update(credentials)
    env.update({"PYTHONUNBUFFERED": "1", "DB_PATH": str(data / "nexo.sqlite3"),
                "STORE_URL": f"http://127.0.0.1:{args.port + 10}",
                "EVENT_POLL_INTERVAL": os.getenv("EVENT_POLL_INTERVAL", "0.05"),
                "AUTH_BACKENDS": ",".join(f"http://127.0.0.1:{args.port+21+i}" for i in range(args.auth_replicas)),
                "CHAT_BACKENDS": ",".join(f"http://127.0.0.1:{args.port+121+i}" for i in range(args.chat_replicas))})
    specs = [("store", "store", args.port + 10)]
    specs += [(f"auth-{i+1}", "auth", args.port+21+i) for i in range(args.auth_replicas)]
    specs += [(f"chat-{i+1}", "chat", args.port+121+i) for i in range(args.chat_replicas)]
    specs += [("gateway", "gateway", args.port)]
    for name, _, port in specs:
        with socket.socket() as check:
            # Um socket encerrado pode continuar em TIME_WAIT. No POSIX,
            # SO_REUSEADDR permite reinício imediato, mas não sobrepõe um
            # listener ativo. No Windows usamos exclusividade, pois lá
            # SO_REUSEADDR pode permitir que outro processo roube a porta.
            if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                check.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            elif os.name != "nt":
                check.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                check.bind((args.host if name == "gateway" else "127.0.0.1", port))
            except OSError:
                print(f"Porta {port} ocupada ({name}). Use outro --port ou encerre a execução anterior.", file=sys.stderr)
                return 2

    processes, log_handles = [], []
    stopping = False
    public_host = "127.0.0.1" if args.host == "0.0.0.0" else args.host
    state = {"runner_pid": os.getpid(), "base_url": f"http://{public_host}:{args.port}",
             "store_url": env["STORE_URL"], "data_dir": str(data),
             "started_at": datetime.now(timezone.utc).isoformat(), "processes": []}

    def stop_handler(signum, frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGINT, stop_handler)
    signal.signal(signal.SIGTERM, stop_handler)
    local_http = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def write_state():
        temp = data / "runtime.tmp"
        temp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        temp.replace(data / "runtime.json")

    def launch(name, module, port):
        child_env = dict(env, INSTANCE_ID=name)
        log_path = logs / f"{name}.log"
        handle = open(log_path, "a", encoding="utf-8")
        log_handles.append(handle)
        command = [sys.executable, "-m", "uvicorn", f"backend.{module}:app", "--host",
                   args.host if name == "gateway" else "127.0.0.1", "--port", str(port),
                   "--no-access-log", "--log-level", "warning", "--ws-max-size", "65536",
                   "--timeout-graceful-shutdown", "3"]
        child = subprocess.Popen(command, cwd=ROOT, env=child_env, stdout=handle, stderr=subprocess.STDOUT)
        processes.append((name, child))
        state["processes"].append({"name": name, "module": f"backend.{module}", "pid": child.pid,
                                   "port": port, "log": str(log_path)})
        write_state()
        deadline = time.monotonic() + 35
        while time.monotonic() < deadline and not stopping:
            if child.poll() is not None:
                raise RuntimeError(f"{name} encerrou com código {child.returncode}. Leia {log_path}")
            try:
                health_host = public_host if name == "gateway" else "127.0.0.1"
                with local_http.open(f"http://{health_host}:{port}/health", timeout=1) as response:
                    if response.status == 200:
                        print(f"  {name:<10} porta {port}  PID {child.pid}", flush=True)
                        return
            except OSError:
                pass
            time.sleep(0.12)
        raise RuntimeError(f"{name} não ficou pronto. Leia {log_path}")

    exit_code = 0
    try:
        print("Nexo Chat | inicializando serviços independentes", flush=True)
        for spec in specs:
            if stopping:
                break
            launch(*spec)
        if not stopping:
            print(f"\nAbra {state['base_url']}\nCtrl+C encerra todos os serviços. Histórico: {data}", flush=True)
            if not args.no_browser:
                webbrowser.open(state["base_url"])
        reported = set()
        while not stopping:
            for name, child in processes:
                if child.poll() is not None and name not in reported:
                    reported.add(name)
                    if name in {"store", "gateway"}:
                        print(f"[{name}] componente único indisponível. Encerre e reinicie a execução para restaurá-lo.", flush=True)
                    else:
                        prefix = name.split("-", 1)[0]
                        survivors = [other for other, process in processes
                                     if other.startswith(prefix + "-") and process.poll() is None]
                        if survivors:
                            print(f"[{name}] processo encerrado. Réplicas sobreviventes: {', '.join(survivors)}.", flush=True)
                        else:
                            print(f"[{name}] todas as réplicas de {prefix} estão indisponíveis.", flush=True)
            time.sleep(0.3)
    except Exception as exc:
        print(str(exc), file=sys.stderr, flush=True)
        exit_code = 1
    finally:
        print("\nEncerrando os serviços...", flush=True)
        for _, child in reversed(processes):
            if child.poll() is None:
                child.terminate()
        for _, child in reversed(processes):
            try:
                child.wait(timeout=6)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=3)
        for handle in log_handles:
            handle.close()
        state["stopped_at"] = datetime.now(timezone.utc).isoformat()
        write_state()
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
