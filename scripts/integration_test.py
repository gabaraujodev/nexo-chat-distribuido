#!/usr/bin/env python3
"""Ensaios de integração HTTP, WebSocket e falhas reais, com evidências JSON.

Os testes de falha só ocorrem com --failover e usam PIDs verificados do runner.
Exemplo: python scripts/integration_test.py --runtime-file data/runtime.json \
  --jwt-secret-file data/secrets.json --failover
"""

import argparse
import asyncio
from collections import Counter
import csv
import json
import os
from pathlib import Path
import signal
import sys
import time
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx
import websockets

from backend.security import issue_token
from tests.support import SocketProbe, all_messages, dump_json, environment_info, now_iso, request_json, ws_url

PASSWORD = "Integracao2026!"


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8080")
    parser.add_argument("--output-dir", type=Path, default=Path("evidence/integration"))
    parser.add_argument("--expected-chat-replicas", type=int, default=2)
    parser.add_argument("--runtime-file", type=Path)
    parser.add_argument("--jwt-secret-file", type=Path,
                        help="JSON local {JWT_SECRET:...}; segredo não é incluído em nenhuma evidência")
    parser.add_argument("--failover", action="store_true",
                        help="Encerra uma réplica Chat e uma Auth do runner com SIGKILL")
    parser.add_argument("--store-outage", action="store_true",
                        help="Ao final, encerra Store e verifica que envio não recebe ACK falso")
    args = parser.parse_args()
    if (args.failover or args.store_outage) and not args.runtime_file:
        parser.error("Testes de interrupção exigem --runtime-file")
    return args


async def assert_ws_rejected(base_url, first_frame):
    socket = await websockets.connect(ws_url(base_url), open_timeout=10, compression=None)
    try:
        await socket.send(json.dumps(first_frame))
        try:
            frame = json.loads(await asyncio.wait_for(socket.recv(), 8))
            if frame.get("type") == "ready":
                raise AssertionError("WebSocket aceitou credencial inválida")
            if frame.get("type") != "error":
                raise AssertionError("Frame inesperado na rejeição WebSocket")
        except websockets.ConnectionClosed:
            pass
    finally:
        await socket.close()


async def expect_ws_error(probe, conversation_id, content, key, code):
    await probe.socket.send(json.dumps({"type": "send", "conversation_id": conversation_id,
                                       "content": content, "client_message_id": key}))
    deadline = time.perf_counter() + 10
    while time.perf_counter() < deadline:
        matching = [f for f in probe.frames if f.get("client_message_id") == key and f.get("type") in ("ack", "error")]
        if matching:
            frame = matching[-1]
            assert frame["type"] == "error", "Requisição inválida recebeu ACK"
            assert str(frame.get("code")) == str(code), f"Código WebSocket {frame.get('code')} != {code}"
            return {"error_code": frame["code"]}
        await asyncio.sleep(.01)
    raise AssertionError("Erro esperado não chegou pelo WebSocket")


def stop_verified_process(runtime, name):
    candidates = [p for p in runtime["processes"] if p["name"] == name]
    if len(candidates) != 1:
        raise AssertionError(f"Processo {name} ausente ou ambíguo no runtime.json")
    proc = candidates[0]
    pid = int(proc["pid"])
    if pid <= 1 or pid == os.getpid():
        raise AssertionError("PID inseguro no runtime.json")
    command_path = Path(f"/proc/{pid}/cmdline")
    if not command_path.exists():
        raise AssertionError(f"Não foi possível validar o processo {name}; não será interrompido")
    command = command_path.read_bytes().replace(b"\x00", b" ").decode(errors="replace")
    if proc["module"] not in command or str(proc["port"]) not in command:
        raise AssertionError("PID não corresponde ao módulo/porta do runner; interrupção recusada")
    os.kill(pid, signal.SIGKILL)
    return {"name": name, "pid": pid, "signal": "SIGKILL", "module": proc["module"]}


async def run(args):
    started = time.perf_counter()
    output = {"schema_version": 1, "started_at": now_iso(), "base_url": args.base_url,
              "generator_environment": environment_info(), "cases": [], "success": False,
              "parameters": {"expected_chat_replicas": args.expected_chat_replicas,
                             "failover": args.failover, "store_outage": args.store_outage}}
    sockets = []
    all_opened = []
    state = {}
    runtime = json.loads(args.runtime_file.read_text()) if args.runtime_file else None
    secret = os.environ.get("JWT_SECRET")
    if args.jwt_secret_file:
        secret = json.loads(args.jwt_secret_file.read_text())["JWT_SECRET"]
    args.output_dir.mkdir(parents=True, exist_ok=True)

    async def case(name, function, skip=None):
        if skip:
            output["cases"].append({"name": name, "status": "skipped", "reason": skip})
            print(f"SKIP {name}: {skip}", flush=True)
            return True
        start = time.perf_counter()
        try:
            details = await function()
            output["cases"].append({"name": name, "status": "passed", "seconds": time.perf_counter() - start,
                                    "details": details or {}})
            print(f"PASS {name}", flush=True)
            return True
        except Exception as exc:
            output["cases"].append({"name": name, "status": "failed", "seconds": time.perf_counter() - start,
                                    "error_type": type(exc).__name__, "error": str(exc)[:500]})
            print(f"FAIL {name}: {type(exc).__name__}: {str(exc)[:240]}", flush=True)
            return False

    async with httpx.AsyncClient(base_url=args.base_url, timeout=60,
                                limits=httpx.Limits(max_connections=100, max_keepalive_connections=30),
                                trust_env=False) as client:
        try:
            prefix = "it_" + uuid4().hex[:8]

            async def bootstrap():
                accounts = []
                for index in range(4):
                    _, account = await request_json(client, "POST", "/api/auth/register", expected=(201,), json={
                        "username": f"{prefix}_{index}", "display_name": f"Integração {index}", "password": PASSWORD})
                    accounts.append(account)
                    assert "password" not in account["user"] and "password_hash" not in account["user"]
                state["accounts"] = accounts
                return {"accounts_created": 4}

            if not await case("cadastro_e_contrato_publico", bootstrap):
                raise AssertionError("Pré-condição de cadastro falhou; demais cenários não executados")
            accounts = state["accounts"]
            tokens = [a["access_token"] for a in accounts]
            users = [a["user"]["id"] for a in accounts]

            async def login_credentials():
                _, login = await request_json(client, "POST", "/api/auth/login", json={"username": f"{prefix}_0", "password": PASSWORD})
                assert login["user"]["id"] == users[0]
                for username, password in ((f"{prefix}_0", "errada123"), (f"{prefix}_x", PASSWORD)):
                    await request_json(client, "POST", "/api/auth/login", expected=(401,), json={"username": username, "password": password})
                await request_json(client, "POST", "/api/auth/register", expected=(409,), json={
                    "username": f"{prefix}_0", "display_name": "Outro nome", "password": PASSWORD})
                _, me = await request_json(client, "GET", "/api/auth/me", token=tokens[0])
                assert me["user"]["id"] == users[0]
                return {"valid_login": True, "invalid_password_and_unknown_user": 401, "duplicate_username": 409}

            await case("login_senha_invalida_e_usuario_duplicado", login_credentials)

            async def anonymous_and_internal():
                for path in ("/api/auth/me", "/api/auth/users", "/api/chat/conversations"):
                    await request_json(client, "GET", path, expected=(401,))
                await request_json(client, "GET", "/api/chat/conversations", token=tokens[0][:-2] + "xx", expected=(401,))
                response = await client.get("/internal/events")
                assert response.status_code in (403, 404), "Gateway expôs rota interna"
                _, found = await request_json(client, "GET", "/api/auth/users", token=tokens[0], params={"q": prefix})
                assert {u["id"] for u in found["users"]} == set(users[1:])
                assert all("password_hash" not in u for u in found["users"])

            await case("autenticacao_obrigatoria_busca_e_store_privado", anonymous_and_internal)
            await case("websocket_rejeita_token_adulterado", lambda: assert_ws_rejected(args.base_url, {"type": "auth", "token": "invalid.jwt.token"}))
            await case("websocket_exige_auth_no_primeiro_frame", lambda: assert_ws_rejected(args.base_url, {"type": "send", "content": "sem autenticação"}))

            async def expired_tokens():
                valid = issue_token(users[0], secret, ttl=60)
                await request_json(client, "GET", "/api/auth/me", token=valid)  # Prova que o segredo de teste corresponde ao servidor.
                expired = issue_token(users[0], secret, ttl=-1)
                await request_json(client, "GET", "/api/auth/me", token=expired, expected=(401,))
                await assert_ws_rejected(args.base_url, {"type": "auth", "token": expired})
                short = issue_token(users[0], secret, ttl=2)
                probe = await SocketProbe.connect(args.base_url, short)
                all_opened.append(probe)
                start = time.perf_counter()
                await asyncio.wait_for(probe.closed.wait(), 5)
                return {"expired_http": 401, "expired_websocket": "rejected", "live_session_closed_seconds": time.perf_counter() - start}

            await case("token_expirado_e_encerramento_da_sessao_ativa", expired_tokens,
                       skip=None if secret else "Fornecer --jwt-secret-file ou JWT_SECRET para emitir token de teste com assinatura válida")

            async def direct_race():
                async def create(index):
                    sender, peer = (0, 1) if index % 2 else (1, 0)
                    _, value = await request_json(client, "POST", "/api/chat/conversations/direct", token=tokens[sender], expected=(200, 201), json={"peer_id": users[peer]})
                    return value["conversation"]
                values = await asyncio.gather(*(create(i) for i in range(10)))
                assert len({c["id"] for c in values}) == 1
                state["direct"] = values[0]["id"]
                assert {m["id"] for m in values[0]["members"]} == {users[0], users[1]}
                await request_json(client, "POST", "/api/chat/conversations/direct", token=tokens[0], expected=(422,), json={"peer_id": users[0]})
                return {"concurrent_requests": 10, "distinct_private_conversations": 1}

            await case("conversa_privada_unica_em_criacao_concorrente", direct_race)

            async def group_validation():
                _, created = await request_json(client, "POST", "/api/chat/conversations/group", token=tokens[0], expected=(200, 201),
                    json={"name": "Grupo de integração", "member_ids": [users[1], users[2], users[1]]})
                state["group"] = created["conversation"]["id"]
                assert {m["id"] for m in created["conversation"]["members"]} == set(users[:3])
                for body, expected in (({"name": "  ", "member_ids": [users[1]]}, 422),
                                       ({"name": "Sozinho", "member_ids": [users[0]]}, 422),
                                       ({"name": "Inválido", "member_ids": [str(uuid4())]}, 404)):
                    await request_json(client, "POST", "/api/chat/conversations/group", token=tokens[0], expected=(expected,), json=body)
                return {"members": 3, "invalid_group_rejected": True}

            await case("grupo_participantes_persistidos_e_validacao", group_validation)
            if not all(k in state for k in ("direct", "group")):
                raise AssertionError("Criação de conversas falhou; demais testes dependem dela")

            async def connect_all():
                for token in tokens:
                    probe = await SocketProbe.connect(args.base_url, token)
                    sockets.append(probe)
                    all_opened.append(probe)
                distribution = dict(Counter(p.ready["instance_id"] for p in sockets))
                assert len(distribution) == args.expected_chat_replicas, f"Distribuição observada {distribution}"
                if args.expected_chat_replicas >= 2:
                    assert sockets[0].ready["instance_id"] != sockets[1].ready["instance_id"], "Par privado não caiu em réplicas diferentes"
                return {"ready_sockets": 4, "distribution": distribution}

            if not await case("websockets_distribuidos_entre_replicas", connect_all):
                raise AssertionError("Conexão/balanceamento falhou; cenários realtime dependem dela")

            async def private_realtime():
                key = str(uuid4())
                ack, _, _ = await sockets[0].send_message(state["direct"], "Mensagem privada entre réplicas", key)
                received = await asyncio.gather(*(sockets[i].wait_message(key) for i in (0, 1)))
                assert all(m["id"] == ack["message"]["id"] for m in received)
                await asyncio.sleep(.15)
                assert not any(m["client_message_id"] == key for i in (2, 3) for m in sockets[i].messages)
                state["private_key"], state["private_id"] = key, ack["message"]["id"]
                return {"recipient_count_including_sender": 2, "same_persistent_id": ack["message"]["id"]}

            await case("mensagem_privada_entre_replicas_com_privacidade", private_realtime)

            async def group_realtime():
                key = str(uuid4())
                ack, _, _ = await sockets[2].send_message(state["group"], "Mensagem ao grupo inteiro", key)
                messages = await asyncio.gather(*(sockets[i].wait_message(key) for i in range(3)))
                assert all(m["id"] == ack["message"]["id"] for m in messages)
                await asyncio.sleep(.15)
                assert not any(m["client_message_id"] == key for m in sockets[3].messages)
                history = await all_messages(client, tokens[1], state["group"])
                assert any(m["id"] == ack["message"]["id"] for m in history)
                return {"recipient_count_including_sender": 3, "nonmembers_received": 0}

            await case("grupo_fanout_entre_replicas_e_historico", group_realtime)

            async def unauthorized_membership():
                path = f"/api/chat/conversations/{state['group']}/messages"
                await request_json(client, "GET", path, token=tokens[3], expected=(403,))
                await request_json(client, "POST", path, token=tokens[3], expected=(403,),
                                   json={"content": "intrusão", "client_message_id": str(uuid4())})
                _, listed = await request_json(client, "GET", "/api/chat/conversations", token=tokens[3])
                assert not listed["conversations"]
                return await expect_ws_error(sockets[3], state["group"], "intrusão", str(uuid4()), 403)

            await case("nao_membro_nao_le_nem_envia_por_rest_ou_ws", unauthorized_membership)

            async def content_validation():
                path = f"/api/chat/conversations/{state['direct']}/messages"
                for body in ({"content": " \n\t", "client_message_id": str(uuid4())},
                             {"content": "x" * 4001, "client_message_id": str(uuid4())},
                             {"content": "válida", "client_message_id": "uuid-invalido"},
                             {"content": "válida", "client_message_id": str(uuid4()), "sender_id": users[3]}):
                    await request_json(client, "POST", path, token=tokens[0], expected=(422,), json=body)
                return await expect_ws_error(sockets[0], state["direct"], " \n", str(uuid4()), 422)

            await case("conteudo_invalido_e_remetente_forjado_rejeitados", content_validation)

            async def idempotency_and_conflict():
                cid, key = state["direct"], str(uuid4())
                content = "ACK pode se perder; a mensagem não duplica"
                path = f"/api/chat/conversations/{cid}/messages"
                _, first = await request_json(client, "POST", path, token=tokens[0], json={"content": content, "client_message_id": key})
                ack, _, _ = await sockets[0].send_message(cid, content, key)
                assert ack["duplicate"] is True and first["duplicate"] is False
                assert ack["message"]["id"] == first["message"]["id"]
                await request_json(client, "POST", path, token=tokens[0], expected=(409,), json={"content": "mudou", "client_message_id": key})
                await request_json(client, "POST", f"/api/chat/conversations/{state['group']}/messages", token=tokens[0], expected=(409,),
                                   json={"content": content, "client_message_id": key})
                history = await all_messages(client, tokens[1], cid)
                assert sum(m["client_message_id"] == key for m in history) == 1
                return {"same_id_after_rest_then_ws": first["message"]["id"], "persisted_copies": 1}

            await case("reenvio_idempotente_e_conflito_de_payload", idempotency_and_conflict)

            async def reconnect_large_history():
                cid = state["direct"]
                existing = await all_messages(client, tokens[1], cid)
                cursor = max((m["id"] for m in existing), default=0)
                await sockets[1].close()
                keys = [str(uuid4()) for _ in range(107)]
                for index, key in enumerate(keys):
                    await request_json(client, "POST", f"/api/chat/conversations/{cid}/messages", token=tokens[0],
                                       json={"content": f"Enquanto destinatário estava offline: {index:03d}", "client_message_id": key})
                sockets[1] = await SocketProbe.connect(args.base_url, tokens[1])
                all_opened.append(sockets[1])
                recovered = await all_messages(client, tokens[1], cid, after=cursor, limit=17)
                assert [m["client_message_id"] for m in recovered] == keys
                assert len({m["id"] for m in recovered}) == 107
                _, latest = await request_json(client, "GET", f"/api/chat/conversations/{cid}/messages", token=tokens[1], params={"limit": 10})
                assert [m["client_message_id"] for m in latest["messages"]] == keys[-10:]
                _, older = await request_json(client, "GET", f"/api/chat/conversations/{cid}/messages", token=tokens[1],
                                             params={"before": latest["messages"][0]["id"], "limit": 10})
                assert [m["client_message_id"] for m in older["messages"]] == keys[-20:-10]
                return {"messages_while_offline": 107, "recovered_unique": len(recovered), "page_size": 17}

            await case("reconexao_recupera_mais_de_100_mensagens_sem_lacunas", reconnect_large_history)

            async def chat_failover():
                candidates = [p for p in runtime["processes"] if p["name"].startswith("chat-")]
                assert len(candidates) >= 2, "São necessárias duas réplicas para teste de falha"
                # O teste anterior reconectou um usuário e pode ter colocado os três
                # membros na mesma réplica. Preparar novamente um par distribuído é
                # pré-condição do ensaio, antes de iniciar o relógio da interrupção.
                victim_name = sockets[0].ready["instance_id"]
                if all(sockets[i].ready["instance_id"] == victim_name for i in range(3)):
                    await sockets[2].close()
                    for _ in range(len(candidates) + 1):
                        replacement = await SocketProbe.connect(args.base_url, tokens[2])
                        all_opened.append(replacement)
                        if replacement.ready["instance_id"] != victim_name:
                            sockets[2] = replacement
                            break
                        await replacement.close()
                    else:
                        raise AssertionError("Não foi possível preparar membros em duas réplicas antes da falha")
                affected = [i for i, p in enumerate(sockets) if p.ready["instance_id"] == victim_name]
                survivors = [i for i in range(3) if sockets[i].ready["instance_id"] != victim_name]
                assert survivors, "Nenhum membro do grupo ficou numa réplica sobrevivente"
                kill_start = time.perf_counter()
                stopped = stop_verified_process(runtime, victim_name)
                await asyncio.gather(*(asyncio.wait_for(sockets[i].closed.wait(), 10) for i in affected))
                key, content = str(uuid4()), "Persistida durante a queda de uma réplica"
                ack, _, _ = await sockets[survivors[0]].send_message(state["group"], content, key)
                await asyncio.gather(*(sockets[i].wait_message(key) for i in survivors))
                reconnect_attempts = 0
                for index in affected:
                    last_error = None
                    for attempt in range(15):
                        reconnect_attempts += 1
                        try:
                            replacement = await SocketProbe.connect(args.base_url, tokens[index], timeout=3)
                            assert replacement.ready["instance_id"] != victim_name
                            sockets[index] = replacement
                            all_opened.append(replacement)
                            last_error = None
                            break
                        except Exception as exc:
                            last_error = exc
                            await asyncio.sleep(.15)
                    if last_error:
                        raise last_error
                reconnect_seconds = time.perf_counter() - kill_start
                for index in range(3):
                    history = await all_messages(client, tokens[index], state["group"])
                    assert sum(m["id"] == ack["message"]["id"] for m in history) == 1
                replay, _, _ = await sockets[survivors[0]].send_message(state["group"], content, key)
                assert replay["duplicate"] and replay["message"]["id"] == ack["message"]["id"]
                final_key = str(uuid4())
                await sockets[0].send_message(state["group"], "Grupo voltou a receber após reconexão", final_key)
                await asyncio.gather(*(sockets[i].wait_message(final_key) for i in range(3)))
                return {"stopped_process": stopped, "affected_connections": len(affected),
                        "surviving_group_connections": len(survivors), "reconnect_attempts": reconnect_attempts,
                        "all_reconnected_seconds": reconnect_seconds, "committed_during_failure_id": ack["message"]["id"],
                        "same_id_after_retry": True, "all_group_members_receive_after_reconnect": True}

            await case("falha_abrupta_chat_reconexao_historico_e_reenvio", chat_failover,
                       skip=None if args.failover else "Ativar --failover para interromper processos reais")

            async def auth_failover():
                replicas = [p for p in runtime["processes"] if p["name"].startswith("auth-")]
                assert len(replicas) >= 2, "São necessárias duas réplicas Auth"
                victim = replicas[0]["name"]
                stopped = stop_verified_process(runtime, victim)
                start = time.perf_counter()
                # Uma janela pequena acomoda detecção de queda e não é usada como resultado de latência.
                distribution, transient_errors = Counter(), 0
                for index in range(12):
                    for attempt in range(10):
                        response = await client.post("/api/auth/login", json={"username": f"{prefix}_{index % 4}", "password": PASSWORD})
                        if response.status_code == 200:
                            distribution[response.headers.get("x-instance-id", "unknown")] += 1
                            break
                        assert response.status_code in (502, 503, 504), f"Resposta inesperada na falha Auth: {response.status_code}"
                        transient_errors += 1
                        await asyncio.sleep(.1)
                    else:
                        raise AssertionError("Login não recuperou após falha Auth")
                assert victim not in distribution
                assert sum(distribution.values()) == 12
                return {"stopped_process": stopped, "successful_logins": 12,
                        "instance_distribution": dict(distribution), "transient_requests_retried": transient_errors,
                        "duration_seconds": time.perf_counter() - start}

            await case("falha_auth_login_continua_na_replica_sobrevivente", auth_failover,
                       skip=None if args.failover else "Ativar --failover para interromper processos reais")

            async def store_outage():
                stopped = stop_verified_process(runtime, "store")
                key = str(uuid4())
                response = await client.post(f"/api/chat/conversations/{state['group']}/messages",
                    headers={"Authorization": "Bearer " + tokens[0]}, json={"content": "Não pode receber confirmação", "client_message_id": key})
                assert response.status_code == 503, f"Envio com Store morto retornou {response.status_code}"
                await expect_ws_error(sockets[0], state["group"], "Não pode receber ACK", str(uuid4()), 503)
                return {"stopped_process": stopped, "rest_status": 503, "false_ack": False,
                        "limitation_demonstrated": "Store único impede novos envios durante sua indisponibilidade"}

            await case("store_indisponivel_nao_produz_ack_falso", store_outage,
                       skip=None if args.store_outage else "Ativar --store-outage para interromper Store ao final")
        except Exception as exc:
            output["fatal_error"] = {"type": type(exc).__name__, "detail": str(exc)[:500]}
        finally:
            await asyncio.gather(*(s.close() for s in all_opened), return_exceptions=True)
            counts = Counter(c["status"] for c in output["cases"])
            output["counts"] = dict(counts)
            output["success"] = counts["failed"] == 0 and not output.get("fatal_error") and counts["passed"] > 0
            output["finished_at"] = now_iso()
            output["total_seconds"] = time.perf_counter() - started
            dump_json(args.output_dir / "summary.json", output)
            with (args.output_dir / "cases.csv").open("w", encoding="utf-8", newline="") as stream:
                writer = csv.DictWriter(stream, fieldnames=["name", "status", "seconds", "reason", "error"])
                writer.writeheader()
                for c in output["cases"]:
                    writer.writerow({key: c.get(key, "") for key in writer.fieldnames})
            print(json.dumps({"success": output["success"], "counts": output["counts"], "fatal_error": output.get("fatal_error")}, ensure_ascii=False), flush=True)
            print(f"Resultados: {args.output_dir.resolve()}", flush=True)
    return 0 if output["success"] else 1


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(run(parse_args())))
    except KeyboardInterrupt:
        sys.exit(130)
