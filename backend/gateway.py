"""Gateway HTTP/WebSocket com round robin e sondagens ativas de saúde.

Uma conexão WebSocket permanece na réplica escolhida até desconectar.
O cliente se reconecta pelo gateway quando a réplica falha.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
import logging
import os
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

LOG = logging.getLogger("nexo.gateway")
ROOT = Path(__file__).resolve().parents[1]
MAX_BODY = 64 * 1024
HOP_HEADERS = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
               "te", "trailer", "transfer-encoding", "upgrade", "host", "content-length"}


@dataclass
class Backend:
    url: str
    instance_id: str
    healthy: bool = False
    requests: int = 0
    failures: int = 0
    ws_total: int = 0
    ws_active: int = 0


class Pool:
    def __init__(self, urls, prefix):
        self.members = [Backend(url.strip().rstrip("/"), f"{prefix}-{i+1}")
                        for i, url in enumerate(urls) if url.strip()]
        if not self.members:
            raise ValueError(f"Nenhum backend configurado para {prefix}")
        self.cursor = 0

    def candidates(self):
        # Sem await: seleção e cursor são atômicos no event loop.
        available = [member for member in self.members if member.healthy] or self.members[:]
        index = self.cursor % len(available)
        self.cursor += 1
        return available[index:] + available[:index]

    def snapshot(self):
        return [{"instance_id": b.instance_id, "healthy": b.healthy,
                 "http_requests": b.requests, "connection_failures": b.failures,
                 "websocket_connections_total": b.ws_total,
                 "websocket_connections_active": b.ws_active} for b in self.members]


def create_app():
    auth_pool = Pool(os.getenv("AUTH_BACKENDS", "http://127.0.0.1:8101,http://127.0.0.1:8102").split(","), "auth")
    chat_pool = Pool(os.getenv("CHAT_BACKENDS", "http://127.0.0.1:8201,http://127.0.0.1:8202").split(","), "chat")

    @asynccontextmanager
    async def lifespan(app):
        app.state.client = httpx.AsyncClient(
            timeout=httpx.Timeout(30, connect=2),
            limits=httpx.Limits(max_connections=400, max_keepalive_connections=200), trust_env=False)

        async def probe(backend):
            try:
                reply = await app.state.client.get(backend.url + "/health", timeout=2)
                backend.healthy = reply.status_code == 200
                if backend.healthy:
                    payload = reply.json()
                    backend.healthy = isinstance(payload, dict) and payload.get("status") == "ok"
                    if backend.healthy:
                        backend.instance_id = payload.get("instance_id", backend.instance_id)
            except (httpx.HTTPError, ValueError):
                backend.healthy = False

        async def poll():
            while True:
                await asyncio.gather(*(probe(b) for p in (auth_pool, chat_pool) for b in p.members))
                await asyncio.sleep(1)

        await asyncio.gather(*(probe(b) for p in (auth_pool, chat_pool) for b in p.members))
        task = asyncio.create_task(poll(), name="gateway-health")
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
            await app.state.client.aclose()

    app = FastAPI(title="Nexo Chat - Gateway", lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)
    app.state.auth_pool, app.state.chat_pool = auth_pool, chat_pool

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; "
            "img-src 'self' data:; connect-src 'self' ws: wss:; "
            "font-src 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'none'")
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/health")
    async def health():
        healthy = any(b.healthy for b in auth_pool.members) and any(b.healthy for b in chat_pool.members)
        return JSONResponse({"status": "ok" if healthy else "degraded", "instance_id": "gateway"},
                            status_code=200 if healthy else 503)

    @app.get("/api/status")
    async def status():
        return {"service": "Nexo Chat", "strategy": "round_robin_per_connection",
                "auth": auth_pool.snapshot(), "chat": chat_pool.snapshot(),
                "note": "Sondagens a cada 1 s. Conexões existentes permanecem na réplica escolhida."}

    async def proxy(request: Request, pool: Pool):
        chunks, size = [], 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > MAX_BODY:
                raise HTTPException(413, "Requisição excede 64 KiB.")
            chunks.append(chunk)
        headers = {key: val for key, val in request.headers.items()
                   if key.lower() not in HOP_HEADERS and not key.lower().startswith("x-internal")}
        for backend in pool.candidates():
            backend.requests += 1
            try:
                upstream = await app.state.client.request(
                    request.method, backend.url + request.url.path,
                    params=request.query_params, content=b"".join(chunks), headers=headers)
            except (httpx.ConnectError, httpx.ConnectTimeout):
                backend.failures += 1
                backend.healthy = False
                continue
            except httpx.HTTPError:
                backend.failures += 1
                # A resposta pode sumir após COMMIT; não repetir um POST às cegas.
                return JSONResponse({"detail": "Serviço demorou a responder. Tente novamente."}, status_code=504)
            forwarded = {key: value for key, value in upstream.headers.items()
                         if key.lower() not in HOP_HEADERS | {"content-encoding"}}
            forwarded["X-Backend-Instance"] = backend.instance_id
            return Response(upstream.content, status_code=upstream.status_code, headers=forwarded)
        return JSONResponse({"detail": "Serviço temporariamente indisponível."}, status_code=503)

    @app.api_route("/api/auth/{path:path}", methods=["GET", "POST", "PATCH", "DELETE", "PUT"])
    async def proxy_auth(request: Request, path: str):
        return await proxy(request, auth_pool)

    @app.api_route("/api/chat/{path:path}", methods=["GET", "POST", "PATCH", "DELETE", "PUT"])
    async def proxy_chat(request: Request, path: str):
        return await proxy(request, chat_pool)

    @app.websocket("/ws")
    async def websocket_proxy(client_ws: WebSocket):
        origin = client_ws.headers.get("origin")
        allowed = {v.strip() for v in os.getenv("ALLOWED_ORIGINS", "").split(",") if v.strip()}
        if not allowed:
            allowed = {f"http://{client_ws.headers.get('host')}", f"https://{client_ws.headers.get('host')}"}
        if origin and origin not in allowed:
            await client_ws.close(code=1008, reason="Origem não autorizada.")
            return
        upstream = None
        selected = None
        for backend in chat_pool.candidates():
            try:
                ws_url = backend.url.replace("https://", "wss://", 1).replace("http://", "ws://", 1) + "/ws"
                upstream = await connect(ws_url, open_timeout=2, close_timeout=1,
                                         max_size=MAX_BODY, ping_interval=20, ping_timeout=20, proxy=None)
                selected = backend
                break
            except Exception as exc:
                backend.failures += 1
                backend.healthy = False
                LOG.warning("Falha na abertura de WebSocket (%s)", type(exc).__name__)
        if upstream is None:
            await client_ws.accept()
            await client_ws.close(code=1013, reason="Chat indisponível. Reconecte em instantes.")
            return
        async def to_backend():
            while True:
                message = await client_ws.receive()
                if message["type"] == "websocket.disconnect":
                    return
                if message.get("text") is not None:
                    if len(message["text"].encode("utf-8")) > MAX_BODY:
                        await client_ws.close(code=1009)
                        return
                    await upstream.send(message["text"])
                elif message.get("bytes") is not None:
                    await client_ws.close(code=1003, reason="Use mensagens JSON de texto.")
                    return

        async def to_browser():
            async for message in upstream:
                if isinstance(message, str):
                    await client_ws.send_text(message)

        tasks = []
        counted = False
        try:
            # O navegador pode desistir enquanto o handshake interno termina.
            # Este finally também cobre falha/cancelamento do accept externo.
            await client_ws.accept()
            selected.ws_total += 1
            selected.ws_active += 1
            counted = True
            tasks = [asyncio.create_task(to_backend()), asyncio.create_task(to_browser())]
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                with suppress(ConnectionClosed, WebSocketDisconnect, RuntimeError):
                    task.result()
        except (ConnectionClosed, WebSocketDisconnect, RuntimeError):
            pass
        finally:
            if counted:
                selected.ws_active -= 1
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            code = upstream.close_code
            with suppress(ConnectionClosed, OSError):
                await upstream.close()
            if code not in {1000, 1001, 1003, 1008, 1009, 1012, 1013, 4401, 4403}:
                code = 1012
            with suppress(RuntimeError, WebSocketDisconnect):
                await client_ws.close(code=code or 1012, reason="Sessão encerrada." if code in {1008, 4401, 4403} else "Reconecte para continuar.")

    app.mount("/", StaticFiles(directory=str(ROOT / "frontend"), html=True), name="frontend")
    return app


app = create_app()
