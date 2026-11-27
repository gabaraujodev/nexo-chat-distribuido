#!/usr/bin/env python3
"""Reproduz os estudos em processos reais e guarda evidências em results/.

O orquestrador inicia e encerra a própria aplicação. Nenhum servidor prévio
é necessário. A opção --browser acrescenta o ensaio de interface (Playwright).
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request

ROOT = Path(__file__).resolve().parents[1]


def timestamp():
    return datetime.now(timezone.utc).isoformat()


def json_write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


@contextmanager
def application(data_dir: Path, replicas=2, port=8080):
    data_dir.mkdir(parents=True, exist_ok=True)
    log = open(data_dir / "runner.log", "w", encoding="utf-8")
    runner = subprocess.Popen([sys.executable, "scripts/run_local.py", "--no-browser",
                               "--data-dir", str(data_dir), "--chat-replicas", str(replicas),
                               "--port", str(port)], cwd=ROOT, stdout=log, stderr=subprocess.STDOUT)
    try:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if runner.poll() is not None:
                raise RuntimeError(f"Falha ao iniciar serviços. Leia {data_dir / 'runner.log'}")
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1) as reply:
                    if reply.status == 200:
                        break
            except OSError:
                pass
            time.sleep(0.15)
        else:
            raise TimeoutError("Serviços não ficaram prontos em 60 segundos.")
        yield {"base_url": f"http://127.0.0.1:{port}", "data_dir": data_dir}
    finally:
        if runner.poll() is None:
            runner.terminate()
        try:
            runner.wait(timeout=25)
        except subprocess.TimeoutExpired:
            runner.kill()
            runner.wait(timeout=5)
        log.close()


def run_command(args, log_path):
    print("\nExecutando: " + " ".join(str(x) for x in args), flush=True)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("w", encoding="utf-8") as output:
        process = subprocess.Popen([str(x) for x in args], cwd=ROOT, stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, text=True, bufsize=1)
        for line in process.stdout:
            print(line, end="", flush=True)
            output.write(line)
        code = process.wait()
    if code:
        raise RuntimeError(f"Comando falhou com código {code}. Evidências: {log_path}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=ROOT / "results")
    parser.add_argument("--work-dir", type=Path, help="Dados sintéticos temporários dos serviços")
    parser.add_argument("--repetitions", type=int, default=3)
    parser.add_argument("--quick", action="store_true", help="Smoke de 10 usuários/2 grupos, sem cumprir a carga final")
    parser.add_argument("--browser", action="store_true", help="Inclui UI Chromium/Playwright")
    parser.add_argument("--skip-load", action="store_true")
    parser.add_argument("--skip-integration", action="store_true")
    parser.add_argument("--skip-unit", action="store_true")
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()
    if args.repetitions < 1:
        parser.error("--repetitions precisa ser positivo")
    out = args.output_dir.resolve()
    out.mkdir(parents=True, exist_ok=True)
    work = args.work_dir.resolve() if args.work_dir else Path(tempfile.mkdtemp(prefix="nexo-evaluation-"))
    work.mkdir(parents=True, exist_ok=True)
    started = timestamp()
    manifest = {"started_at": started, "quick": args.quick, "success": False,
                "method": "Processos independentes no mesmo host; cenários alternados; DB novo por rodada.",
                "replications": args.repetitions, "measurements": [], "work_directory": str(work)}
    try:
        if not args.skip_unit:
            run_command([sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"], out / "unit_tests.txt")
        if not args.skip_integration:
            data = work / "integration"
            with application(data, port=args.port) as app:
                run_command([sys.executable, "scripts/integration_test.py", "--base-url", app["base_url"],
                             "--runtime-file", data / "runtime.json", "--jwt-secret-file", data / "secrets.json",
                             "--failover", "--store-outage", "--output-dir", out / "integration"], out / "integration_console.txt")
        if args.browser:
            data = work / "browser"
            with application(data, port=args.port) as app:
                run_command([sys.executable, "scripts/browser_test.py", "--base-url", app["base_url"],
                             "--output-dir", out / "browser", "--runtime-file", data / "runtime.json"],
                            out / "browser_console.txt")
        if not args.skip_load:
            users, groups, messages = (10, 2, 3) if args.quick else (100, 20, 10)
            for repetition in range(1, args.repetitions + 1):
                for replicas in (1, 2):
                    label = f"chat{replicas}_r{repetition}"
                    data = work / label
                    with application(data, replicas=replicas, port=args.port) as app:
                        run_command([sys.executable, "scripts/load_test.py", "--base-url", app["base_url"],
                                     "--users", users, "--groups", groups, "--messages-per-user", messages,
                                     "--interval-ms", "20", "--expected-chat-replicas", replicas,
                                     "--dataset", work / "dataset.json", "--output-dir", out / label,
                                     "--label", label], out / f"{label}_console.txt")
                    manifest["measurements"].append(str((out / label / "summary.json").relative_to(out)))
                    json_write(out / "evaluation_manifest.json", manifest)
        manifest["success"] = True
    except Exception as exc:
        manifest["error"] = f"{type(exc).__name__}: {exc}"
        print(manifest["error"], file=sys.stderr, flush=True)
    finally:
        manifest["finished_at"] = timestamp()
        manifest["source_sha256"] = {
            str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest()
            for folder in ("backend", "frontend", "scripts", "tests")
            for path in sorted((ROOT / folder).glob("*"))
            if path.is_file() and path.suffix in {".py", ".js", ".css", ".html"}}
        json_write(out / "evaluation_manifest.json", manifest)
    print(f"\nEvidências: {out}", flush=True)
    return 0 if manifest["success"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
