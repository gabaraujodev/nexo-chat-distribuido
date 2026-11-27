"""Apoio aos ensaios. Não substitui nenhuma função da aplicação."""

import asyncio
from collections import Counter
from datetime import datetime, timezone
import importlib.metadata
import json
import math
import os
from pathlib import Path
import platform
import statistics
import time
from urllib.parse import urlsplit, urlunsplit

import httpx
import websockets


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def ws_url(base_url):
    parts = urlsplit(base_url)
    return urlunsplit(("wss" if parts.scheme == "https" else "ws", parts.netloc, "/ws", "", ""))


def latency_stats(values):
    """Percentis por interpolação linear; entrada em segundos, saída em ms."""
    vals = sorted(float(v) * 1000 for v in values)
    if not vals:
        return {"count": 0, "min_ms": None, "mean_ms": None,
                "p50_ms": None, "p95_ms": None, "p99_ms": None, "max_ms": None}

    def percentile(p):
        pos = (len(vals) - 1) * p
        lower, upper = math.floor(pos), math.ceil(pos)
        return vals[lower] + (vals[upper] - vals[lower]) * (pos - lower)

    return {"count": len(vals), "min_ms": min(vals), "mean_ms": statistics.fmean(vals),
            "p50_ms": percentile(.50), "p95_ms": percentile(.95),
            "p99_ms": percentile(.99), "max_ms": max(vals)}


def environment_info():
    versions = {}
    for name in ("fastapi", "httpx", "websockets", "uvicorn", "pydantic", "PyJWT"):
        try:
            versions[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            versions[name] = None
    out = {"python": platform.python_version(), "platform": platform.platform(),
           "logical_cpus_host": os.cpu_count(), "package_versions": versions,
           "generator_host": platform.node()}
    if hasattr(os, "sched_getaffinity"):
        out["available_cpus_affinity"] = len(os.sched_getaffinity(0))
    for name in ("cpu.max", "memory.max"):
        path = Path("/sys/fs/cgroup") / name
        if path.exists():
            out["cgroup_" + name.replace(".", "_")] = path.read_text().strip()
    return out


def dump_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


async def request_json(client, method, path, *, token=None, expected=(200,), **kwargs):
    headers = dict(kwargs.pop("headers", {}))
    if token:
        headers["Authorization"] = "Bearer " + token
    response = await client.request(method, path, headers=headers, **kwargs)
    if response.status_code not in expected:
        # Nunca escrever tokens, senhas ou headers de autenticação nos resultados.
        try:
            detail = response.json().get("detail", "Resposta inesperada")
        except (ValueError, AttributeError):
            detail = response.text[:180]
        raise AssertionError(f"{method} {path}: HTTP {response.status_code}; {detail}")
    return response, response.json()


async def all_messages(client, token, conversation_id, after=0, limit=100):
    result, cursor = [], after
    while True:
        _, page = await request_json(
            client, "GET", f"/api/chat/conversations/{conversation_id}/messages",
            token=token, params={"after": cursor, "limit": limit},
        )
        messages = page["messages"]
        result.extend(messages)
        if not page.get("has_more"):
            return result
        next_cursor = page.get("next_after")
        if not messages or not isinstance(next_cursor, int) or next_cursor <= cursor:
            raise AssertionError("Paginação não avançou o cursor do histórico")
        cursor = next_cursor


class SocketProbe:
    """Cliente real WebSocket; uma tarefa lê todos os frames continuamente."""

    def __init__(self, socket, ready, on_message=None):
        self.socket = socket
        self.ready = ready
        self.on_message = on_message
        self.frames = []
        self.messages = []
        self.errors = []
        self.pending = {}
        self.closed = asyncio.Event()
        self.reader = asyncio.create_task(self._read())

    @classmethod
    async def connect(cls, base_url, token, on_message=None, timeout=30):
        socket = await websockets.connect(ws_url(base_url), open_timeout=timeout,
                                          max_queue=2048, max_size=1024 * 1024,
                                          compression=None, ping_interval=20, ping_timeout=20)
        try:
            await socket.send(json.dumps({"type": "auth", "token": token}))
            ready = json.loads(await asyncio.wait_for(socket.recv(), timeout))
            if ready.get("type") != "ready":
                raise AssertionError(f"WebSocket não autenticado: {ready.get('type')} {ready.get('detail', '')}")
            return cls(socket, ready, on_message)
        except BaseException:
            await socket.close()
            raise

    async def _read(self):
        try:
            async for raw in self.socket:
                received_at = time.perf_counter()
                frame = json.loads(raw)
                self.frames.append(frame)
                kind = frame.get("type")
                if kind == "message":
                    self.messages.append(frame["message"])
                    if self.on_message:
                        self.on_message(frame, received_at)
                elif kind in ("ack", "error"):
                    if kind == "error":
                        self.errors.append(frame)
                    key = frame.get("client_message_id")
                    future = self.pending.pop(key, None)
                    if future is not None and not future.done():
                        future.set_result((frame, received_at))
        except websockets.ConnectionClosed:
            pass
        except BaseException as exc:
            if not isinstance(exc, asyncio.CancelledError):
                self.errors.append({"type": "reader_error", "detail": type(exc).__name__ + ": " + str(exc)})
            if isinstance(exc, asyncio.CancelledError):
                raise
        finally:
            self.closed.set()
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(ConnectionError("WebSocket encerrou antes do ACK"))
            self.pending.clear()

    async def send_message(self, conversation_id, content, client_message_id, timeout=60):
        future = asyncio.get_running_loop().create_future()
        self.pending[client_message_id] = future
        started = time.perf_counter()
        try:
            await self.socket.send(json.dumps({"type": "send", "conversation_id": conversation_id,
                                              "content": content, "client_message_id": client_message_id}))
            frame, received = await asyncio.wait_for(future, timeout)
        except BaseException:
            self.pending.pop(client_message_id, None)
            raise
        if frame.get("type") != "ack":
            raise AssertionError(f"Mensagem rejeitada: {frame.get('code')} {frame.get('detail')}")
        return frame, started, received

    async def wait_message(self, client_message_id, timeout=10):
        deadline = time.perf_counter() + timeout
        while time.perf_counter() < deadline:
            for message in self.messages:
                if message["client_message_id"] == client_message_id:
                    return message
            if self.closed.is_set():
                raise AssertionError("Conexão encerrou antes de receber a mensagem")
            await asyncio.sleep(.01)
        raise TimeoutError(f"Mensagem {client_message_id} não recebida em {timeout}s")

    async def close(self):
        await self.socket.close()
        if not self.reader.done():
            self.reader.cancel()
        await asyncio.gather(self.reader, return_exceptions=True)
