#!/usr/bin/env python3
"""Carga real com clientes HTTP/WebSocket, sem métricas simuladas.

Exemplo: python scripts/load_test.py --users 100 --groups 20 --messages-per-user 10
Use o mesmo --dataset nos ensaios com uma e duas réplicas.
"""

import argparse
import asyncio
from collections import Counter, defaultdict
import csv
import json
from pathlib import Path
import random
import sys
import time
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx

from tests.support import (SocketProbe, all_messages, dump_json, environment_info,
                           latency_stats, now_iso, request_json)

PASSWORD = "CargaAcademica2026!"  # Conta sintética de teste, nunca uma credencial real.


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8080")
    parser.add_argument("--users", type=int, default=100)
    parser.add_argument("--groups", type=int, default=20)
    parser.add_argument("--messages-per-user", type=int, default=10)
    parser.add_argument("--interval-ms", type=float, default=20,
                        help="Pausa por cliente após cada ACK; mantém no máximo um envio pendente por usuário")
    parser.add_argument("--timeout", type=float, default=90)
    parser.add_argument("--seed", type=int, default=2026)
    parser.add_argument("--dataset", type=Path,
                        help="JSON de contas/grupos sintéticos reutilizável entre cenários; não contém tokens")
    parser.add_argument("--output-dir", type=Path, default=Path("evidence/load"))
    parser.add_argument("--label", default="carga")
    parser.add_argument("--expected-chat-replicas", type=int,
                        help="Quando informado, falha se a quantidade de réplicas observada diferir")
    args = parser.parse_args()
    if args.users < 2 or args.groups < 1 or args.users % args.groups:
        parser.error("--users precisa ser divisível por --groups e deve ser >=2")
    if not 2 <= args.users // args.groups <= 100:
        parser.error("Cada grupo deve ter entre 2 e 100 participantes")
    if args.messages_per_user < 1 or args.interval_ms < 0 or args.timeout <= 0:
        parser.error("Parâmetros de envio/timeout inválidos")
    return args


def write_csv(path, rows, fields):
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


async def run(args):
    started_at = now_iso()
    run_start = time.perf_counter()
    args.output_dir.mkdir(parents=True, exist_ok=True)
    result = {"schema_version": 1, "label": args.label, "started_at": started_at,
              "parameters": {"base_url": args.base_url, "users": args.users, "groups": args.groups,
                             "group_size": args.users // args.groups,
                             "messages_per_user": args.messages_per_user,
                             "interval_ms_after_ack": args.interval_ms, "timeout_seconds": args.timeout,
                             "seed": args.seed, "one_in_flight_per_user": True,
                             "expected_chat_replicas": args.expected_chat_replicas},
              "meets_syllabus_load_dimensions": args.users >= 100 and args.groups >= 20,
              "generator_environment": environment_info(), "success": False, "errors": []}
    connections, ack_rows, delivery_rows, login_rows = [], [], [], []
    probes = []
    timeout = httpx.Timeout(max(args.timeout, 180), connect=10)
    limits = httpx.Limits(max_connections=max(200, args.users + 20), max_keepalive_connections=max(200, args.users + 20))
    async with httpx.AsyncClient(base_url=args.base_url, timeout=timeout, limits=limits, trust_env=False) as client:
        try:
            _, status = await request_json(client, "GET", "/api/status")
            result["status_before"] = status
            if args.dataset and args.dataset.exists():
                dataset = json.loads(args.dataset.read_text(encoding="utf-8"))
                if dataset["users"] != args.users or dataset["groups"] != args.groups:
                    raise ValueError("O dataset existente usa outros números de usuários/grupos")
            else:
                dataset = {"dataset_id": uuid4().hex[:9], "users": args.users, "groups": args.groups,
                           "seed": args.seed, "created_at": now_iso()}
                dataset["usernames"] = [f"load_{dataset['dataset_id']}_{i:03d}" for i in range(args.users)]
                if args.dataset:
                    dump_json(args.dataset, dataset)
            result["dataset_id"] = dataset["dataset_id"]
            print(f"[{args.label}] Provisionando {args.users} contas sintéticas...", flush=True)
            provision_gate = asyncio.Semaphore(8)

            async def provision(index):
                async with provision_gate:
                    response = await client.post("/api/auth/register", json={
                        "username": dataset["usernames"][index], "display_name": f"Carga Usuário {index:03d}",
                        "password": PASSWORD,
                    })
                    if response.status_code not in (200, 201, 409):
                        raise AssertionError(f"Cadastro de carga recebeu HTTP {response.status_code}")

            provision_start = time.perf_counter()
            await asyncio.gather(*(provision(i) for i in range(args.users)))
            result["provisioning_seconds"] = time.perf_counter() - provision_start
            login_barrier = asyncio.Event()
            login_in_flight, maximum_login_in_flight = 0, 0

            async def login(index):
                nonlocal login_in_flight, maximum_login_in_flight
                await login_barrier.wait()
                start = time.perf_counter()
                login_in_flight += 1
                maximum_login_in_flight = max(maximum_login_in_flight, login_in_flight)
                try:
                    response, account = await request_json(client, "POST", "/api/auth/login", json={
                        "username": dataset["usernames"][index], "password": PASSWORD,
                    })
                finally:
                    login_in_flight -= 1
                elapsed = time.perf_counter() - start
                login_rows.append({"user_index": index, "latency_ms": elapsed * 1000,
                                   "instance_id": response.headers.get("x-instance-id", "unknown")})
                return account

            print(f"[{args.label}] Disparando {args.users} logins concorrentes...", flush=True)
            login_tasks = [asyncio.create_task(login(i)) for i in range(args.users)]
            login_start = time.perf_counter()
            login_barrier.set()
            accounts = await asyncio.gather(*login_tasks)
            result["login_duration_seconds"] = time.perf_counter() - login_start
            result["login_latency"] = latency_stats([row["latency_ms"] / 1000 for row in login_rows])
            result["login_instance_distribution"] = dict(Counter(row["instance_id"] for row in login_rows))
            result["login_successes"] = len(accounts)
            result["maximum_concurrent_login_requests"] = maximum_login_in_flight
            size = args.users // args.groups

            async def group_for(index):
                owner = accounts[index * size]
                name = f"Carga {dataset['dataset_id']} G{index:02d}"
                _, listed = await request_json(client, "GET", "/api/chat/conversations", token=owner["access_token"])
                candidates = [c for c in listed["conversations"] if c["kind"] == "group" and c["name"] == name]
                expected_members = {a["user"]["id"] for a in accounts[index * size:(index + 1) * size]}
                if candidates:
                    conversation = candidates[0]
                    if {m["id"] for m in conversation["members"]} != expected_members:
                        raise AssertionError("Membros do dataset existente não coincidem")
                else:
                    _, created = await request_json(client, "POST", "/api/chat/conversations/group",
                        token=owner["access_token"], expected=(200, 201), json={"name": name,
                        "member_ids": [a["user"]["id"] for a in accounts[index * size + 1:(index + 1) * size]]})
                    conversation = created["conversation"]
                previous = await all_messages(client, owner["access_token"], conversation["id"])
                return conversation, max((m["id"] for m in previous), default=0)

            groups_with_cursor = await asyncio.gather(*(group_for(i) for i in range(args.groups)))
            groups = [g[0] for g in groups_with_cursor]
            before_cursor = [g[1] for g in groups_with_cursor]
            rng = random.Random(args.seed)
            # IDs novos por execução impedem que o teste seguinte apenas repita operações idempotentes.
            sends = {}
            per_user = []
            for user_index in range(args.users):
                user_sends = []
                for sequence in range(args.messages_per_user):
                    key = str(uuid4())
                    item = {"key": key, "user_index": user_index, "group_index": user_index // size,
                            "sequence": sequence,
                            "content": f"Carga s{args.seed} usuário {user_index:03d} mensagem {sequence:03d} valor {rng.randrange(1000000):06d}",
                            "start": None}
                    sends[key] = item
                    user_sends.append(item)
                per_user.append(user_sends)
            observed_pairs = set()
            unauthorized = []
            invalid_payload_frames = []
            first_send = None
            last_delivery = None
            deliveries_complete = asyncio.Event()
            expected_messages = args.users * args.messages_per_user
            expected_deliveries = expected_messages * size

            def on_message(user_index, frame, received_at):
                nonlocal last_delivery
                message = frame["message"]
                key = message.get("client_message_id")
                if key not in sends:
                    return
                item = sends[key]
                authorized = user_index // size == item["group_index"]
                if (message.get("conversation_id") != groups[item["group_index"]]["id"] or
                    message.get("sender_id") != accounts[item["user_index"]]["user"]["id"] or
                    message.get("content") != item["content"]):
                    invalid_payload_frames.append({"user_index": user_index, "client_message_id": key})
                pair = (user_index, key)
                duplicate = pair in observed_pairs
                if authorized:
                    observed_pairs.add(pair)
                else:
                    unauthorized.append({"user_index": user_index, "client_message_id": key})
                latency = received_at - item["start"] if item["start"] is not None else None
                delivery_rows.append({"user_index": user_index, "group_index": item["group_index"],
                    "client_message_id": key, "server_message_id": message["id"],
                    "latency_ms": latency * 1000 if latency is not None else None,
                    "received_at_relative_seconds": received_at - run_start,
                    "duplicate": duplicate, "authorized": authorized})
                last_delivery = received_at
                if len(observed_pairs) >= expected_deliveries:
                    deliveries_complete.set()

            async def connect(index):
                probe = await SocketProbe.connect(args.base_url, accounts[index]["access_token"],
                    on_message=lambda frame, received: on_message(index, frame, received), timeout=args.timeout)
                connections.append({"user_index": index, "group_index": index // size,
                                    "instance_id": probe.ready["instance_id"],
                                    "connected_at_relative_seconds": time.perf_counter() - run_start})
                return probe

            print(f"[{args.label}] Abrindo {args.users} WebSockets e aguardando a barreira...", flush=True)
            probes = await asyncio.gather(*(connect(i) for i in range(args.users)))
            distribution = dict(Counter(p.ready["instance_id"] for p in probes))
            result["websocket_instance_distribution"] = distribution
            result["concurrent_ready_websockets"] = sum(not p.closed.is_set() for p in probes)
            if result["concurrent_ready_websockets"] != args.users:
                raise AssertionError("Nem todos os WebSockets permaneceram abertos na barreira")
            if args.expected_chat_replicas is not None and len(distribution) != args.expected_chat_replicas:
                raise AssertionError(f"Réplicas observadas: {distribution}; esperado {args.expected_chat_replicas}")
            result["groups_spanning_multiple_chat_replicas"] = sum(
                len({probes[i].ready["instance_id"] for i in range(g * size, (g + 1) * size)}) > 1
                for g in range(args.groups))
            barrier = asyncio.Event()

            async def sender(index):
                nonlocal first_send
                await barrier.wait()
                for item in per_user[index]:
                    item["start"] = time.perf_counter()
                    if first_send is None:
                        first_send = item["start"]
                    try:
                        ack, _, completed = await probes[index].send_message(
                            groups[item["group_index"]]["id"], item["content"], item["key"], timeout=args.timeout)
                        message = ack["message"]
                        if ack.get("duplicate"):
                            raise AssertionError("Uma mensagem de carga nova retornou duplicate=true")
                        if (message["content"] != item["content"] or
                            message["sender_id"] != accounts[index]["user"]["id"] or
                            message["conversation_id"] != groups[item["group_index"]]["id"]):
                            raise AssertionError("ACK retornou conteúdo, remetente ou conversa incorretos")
                        ack_rows.append({"user_index": index, "group_index": item["group_index"],
                            "client_message_id": item["key"], "server_message_id": message["id"],
                            "latency_ms": (completed - item["start"]) * 1000,
                            "completed_at_relative_seconds": completed - run_start})
                    except Exception as exc:
                        result["errors"].append({"phase": "send", "user_index": index,
                                                 "sequence": item["sequence"], "type": type(exc).__name__,
                                                 "detail": str(exc)[:300]})
                    if args.interval_ms:
                        await asyncio.sleep(args.interval_ms / 1000)

            print(f"[{args.label}] Barreira pronta: {distribution}. Enviando {expected_messages} mensagens...", flush=True)
            send_tasks = [asyncio.create_task(sender(i)) for i in range(args.users)]
            barrier.set()
            await asyncio.gather(*send_tasks)
            send_completed = max((r["completed_at_relative_seconds"] + run_start for r in ack_rows), default=time.perf_counter())
            try:
                await asyncio.wait_for(deliveries_complete.wait(), args.timeout)
            except TimeoutError:
                result["errors"].append({"phase": "delivery", "detail": "Timeout aguardando todas as entregas"})
            # Pings/frames podem estar em trânsito; o histórico abaixo também permite processá-los.
            async def verify_group(index):
                history = await all_messages(client, accounts[index * size]["access_token"],
                                             groups[index]["id"], after=before_cursor[index], limit=17)
                relevant = [m for m in history if m["client_message_id"] in sends]
                expected = {key for key, item in sends.items() if item["group_index"] == index}
                actual = {m["client_message_id"] for m in relevant}
                payload_ok = all(m["content"] == sends[m["client_message_id"]]["content"] and
                                 m["sender_id"] == accounts[sends[m["client_message_id"]]["user_index"]]["user"]["id"] and
                                 m["conversation_id"] == groups[index]["id"] for m in relevant)
                return {"group_index": index, "expected": len(expected), "persisted": len(relevant),
                        "unique": len(actual), "missing": len(expected - actual),
                        "unexpected": len(actual - expected),
                        "payload_correct": payload_ok,
                        "ordered": [m["id"] for m in history] == sorted(m["id"] for m in history)}

            group_history = await asyncio.gather(*(verify_group(g) for g in range(args.groups)))
            result["history_by_group"] = group_history
            duration = max(send_completed - first_send, .000001)
            end_to_end_duration = max((last_delivery or send_completed) - first_send, .000001)
            acknowledged_ids = {row["client_message_id"]: row["server_message_id"] for row in ack_rows}
            delivery_id_mismatches = sum(row["server_message_id"] != acknowledged_ids.get(row["client_message_id"])
                                         for row in delivery_rows)
            result.update({"expected_messages": expected_messages, "acknowledged_messages": len(ack_rows),
                "unique_acknowledged_messages": len({row["server_message_id"] for row in ack_rows}),
                "expected_deliveries_including_sender": expected_deliveries,
                "raw_delivery_frames": len(delivery_rows), "unique_authorized_deliveries": len(observed_pairs),
                "duplicate_delivery_frames": sum(row["duplicate"] for row in delivery_rows),
                "unauthorized_delivery_frames": len(unauthorized),
                "invalid_delivery_payload_frames": len(invalid_payload_frames),
                "delivery_ack_id_mismatches": delivery_id_mismatches,
                "missing_deliveries": expected_deliveries - len(observed_pairs),
                "persisted_messages": sum(g["persisted"] for g in group_history),
                "send_phase_seconds": duration, "delivery_phase_seconds": end_to_end_duration,
                "throughput_committed_messages_per_second": len(ack_rows) / duration,
                "throughput_complete_delivery_messages_per_second": len(ack_rows) / end_to_end_duration,
                "ack_latency": latency_stats([row["latency_ms"] / 1000 for row in ack_rows]),
                "delivery_latency": latency_stats([row["latency_ms"] / 1000 for row in delivery_rows
                                                    if not row["duplicate"] and row["authorized"] and row["latency_ms"] is not None]),
                "unexpected_socket_closures": sum(p.closed.is_set() for p in probes),
                "socket_errors": [error for p in probes for error in p.errors],
            })
            _, result["status_after"] = await request_json(client, "GET", "/api/status")
            checks = {
                "all_logins_succeeded": len(accounts) == args.users,
                "all_login_requests_launched_concurrently": maximum_login_in_flight == args.users,
                "all_sockets_concurrent_at_barrier": result["concurrent_ready_websockets"] == args.users,
                "all_messages_acknowledged_once": len(ack_rows) == expected_messages == result["unique_acknowledged_messages"],
                "all_expected_fanout_delivered": len(observed_pairs) == expected_deliveries,
                "no_nonmember_delivery": not unauthorized,
                "delivery_payload_and_ids_correct": not invalid_payload_frames and delivery_id_mismatches == 0,
                "all_messages_persisted_once": all(g["persisted"] == g["unique"] == g["expected"] and not g["missing"] for g in group_history),
                "persisted_payload_correct": all(g["payload_correct"] for g in group_history),
                "history_in_order": all(g["ordered"] for g in group_history),
                "no_socket_failure": not result["unexpected_socket_closures"] and not result["socket_errors"],
                "no_request_error": not result["errors"],
            }
            result["checks"] = checks
            result["success"] = all(checks.values())
        except Exception as exc:
            result["errors"].append({"phase": "run", "type": type(exc).__name__, "detail": str(exc)[:500]})
        finally:
            await asyncio.gather(*(probe.close() for probe in probes), return_exceptions=True)
            result["finished_at"] = now_iso()
            result["total_seconds"] = time.perf_counter() - run_start
            dump_json(args.output_dir / "summary.json", result)
            write_csv(args.output_dir / "logins.csv", login_rows, ["user_index", "latency_ms", "instance_id"])
            write_csv(args.output_dir / "connections.csv", connections,
                      ["user_index", "group_index", "instance_id", "connected_at_relative_seconds"])
            write_csv(args.output_dir / "acknowledgements.csv", ack_rows,
                      ["user_index", "group_index", "client_message_id", "server_message_id", "latency_ms", "completed_at_relative_seconds"])
            write_csv(args.output_dir / "deliveries.csv", delivery_rows,
                      ["user_index", "group_index", "client_message_id", "server_message_id", "latency_ms", "received_at_relative_seconds", "duplicate", "authorized"])
            print(json.dumps({key: result.get(key) for key in (
                "label", "success", "concurrent_ready_websockets", "websocket_instance_distribution",
                "acknowledged_messages", "unique_authorized_deliveries", "persisted_messages", "missing_deliveries",
                "unauthorized_delivery_frames", "throughput_committed_messages_per_second", "ack_latency", "delivery_latency", "errors")},
                ensure_ascii=False, indent=2), flush=True)
            print(f"Resultados: {args.output_dir.resolve()}", flush=True)
    return 0 if result["success"] else 1


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(run(parse_args())))
    except KeyboardInterrupt:
        print("Teste interrompido pelo operador.", file=sys.stderr)
        sys.exit(130)
