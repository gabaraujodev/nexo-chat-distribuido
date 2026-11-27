#!/usr/bin/env python3
"""Calcula o resumo usado no relatório a partir dos JSONs de carga."""
import argparse
import json
from pathlib import Path
import sqlite3
import statistics


def summarize(folder):
    runs = []
    raw = []
    for replicas in (1, 2):
        for repetition in (1, 2, 3):
            data = json.loads((folder / f"chat{replicas}_r{repetition}" / "summary.json").read_text(encoding="utf-8"))
            if not data["success"]:
                raise ValueError(f"Execução sem aprovação: {data['label']}")
            raw.append(data)
            runs.append({
                "label": data["label"], "replicas": replicas, "repetition": repetition,
                "throughput": data["throughput_committed_messages_per_second"],
                "send_seconds": data["send_phase_seconds"],
                "ack_p50_ms": data["ack_latency"]["p50_ms"],
                "ack_p95_ms": data["ack_latency"]["p95_ms"],
                "ack_p99_ms": data["ack_latency"]["p99_ms"],
                "delivery_p50_ms": data["delivery_latency"]["p50_ms"],
                "delivery_p95_ms": data["delivery_latency"]["p95_ms"],
                "delivery_p99_ms": data["delivery_latency"]["p99_ms"],
                "delivery_max_ms": data["delivery_latency"]["max_ms"],
                "login_p95_ms": data["login_latency"]["p95_ms"],
                "login_seconds": data["login_duration_seconds"],
                "distribution": data["websocket_instance_distribution"],
                "groups_cross_replica": data["groups_spanning_multiple_chat_replicas"],
                "login_peak": data["maximum_concurrent_login_requests"],
                "success": data["success"],
            })
    aggregate = {"runs": runs, "scenarios": {},
                 "total_messages": sum(d["persisted_messages"] for d in raw),
                 "total_deliveries": sum(d["unique_authorized_deliveries"] for d in raw),
                 "sqlite_version": sqlite3.sqlite_version,
                 "method": "Medianas sobre três execuções por cenário. As medianas dos p95 não são percentis de amostras agrupadas.",
                 "environment": raw[0]["generator_environment"],
                 "final_evaluation": json.loads((folder / "evaluation_manifest.json").read_text(encoding="utf-8"))["success"]}
    for replicas in (1, 2):
        selected = [d for d in runs if d["replicas"] == replicas]
        aggregate["scenarios"][str(replicas)] = {
            f"median_{field}": statistics.median(d[field] for d in selected)
            for field in ("throughput", "ack_p50_ms", "ack_p95_ms", "delivery_p50_ms", "delivery_p95_ms")}
        aggregate["scenarios"][str(replicas)].update({
            "min_throughput": min(d["throughput"] for d in selected),
            "max_throughput": max(d["throughput"] for d in selected)})
    aggregate["throughput_speedup_median"] = aggregate["scenarios"]["2"]["median_throughput"] / aggregate["scenarios"]["1"]["median_throughput"]
    return aggregate


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results", type=Path, default=Path("results"))
    args = parser.parse_args()
    result = summarize(args.results)
    target = args.results / "aggregate.json"
    target.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Resumo calculado: {target}")
