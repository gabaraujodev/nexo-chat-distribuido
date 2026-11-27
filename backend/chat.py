"""REST, WebSocket e distribuição de eventos entre réplicas independentes."""

import asyncio
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
import json
import logging
import time
from uuid import UUID

from fastapi import Depends, FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
import jwt
from pydantic import ValidationError

from backend.common import StoreClient, add_instance_header, bearer_claims, service_health
from backend.models import DirectInput, GroupInput, MessageInput
from backend.security import decode_token
from backend.settings import Settings

log = logging.getLogger("nexo.chat")


class UnsupportedFrame(Exception):
    """O protocolo aceita JSON em frames de texto, não conteúdo binário."""


async def receive_text_frame(socket: WebSocket) -> str:
    frame = await socket.receive()
    if frame["type"] == "websocket.disconnect":
        raise WebSocketDisconnect(frame.get("code", 1000))
    if frame.get("text") is None:
        with suppress(Exception):
            await socket.close(code=1003, reason="Use frames de texto JSON.")
        raise UnsupportedFrame()
    return frame["text"]


@dataclass(eq=False)
class Session:
    socket: WebSocket
    user_id: str
    queue: asyncio.Queue
    closing: bool = False


class Distributor:
    """Cada réplica lê todos os eventos, com seu próprio cursor de entrega."""

    def __init__(self, store: StoreClient, settings: Settings, cursor=0):
        self.store, self.settings = store, settings
        self.cursor = cursor
        self.sessions: dict[str, set[Session]] = {}
        self.last_success = time.monotonic()
        self.events_processed = 0
        self.frames_enqueued = 0
        self.slow_connections_closed = 0
        self.poll_failures = 0

    def add(self, session):
        self.sessions.setdefault(session.user_id, set()).add(session)

    def remove(self, session):
        sessions = self.sessions.get(session.user_id)
        if sessions:
            sessions.discard(session)
            if not sessions:
                self.sessions.pop(session.user_id, None)

    def enqueue(self, session, payload):
        if session.closing:
            return
        try:
            session.queue.put_nowait(payload)
            self.frames_enqueued += 1
        except asyncio.QueueFull:
            session.closing = True
            self.remove(session)
            self.slow_connections_closed += 1
            asyncio.create_task(self.close_slow(session))

    @staticmethod
    async def close_slow(session):
        with suppress(Exception):
            await session.socket.close(code=1013, reason="Cliente lento. Reconecte e recupere o histórico.")

    async def run(self):
        while True:
            try:
                batch = await self.store.request("GET", "/internal/events", params={"after": self.cursor, "limit": 1000})
                for event in batch["events"]:
                    payload = {"type": event["kind"], **event["payload"], "event_id": event["id"]}
                    # put_nowait impede que um navegador lento bloqueie outros.
                    for recipient in event["recipients"]:
                        for session in tuple(self.sessions.get(recipient, ())):
                            self.enqueue(session, payload)
                    self.cursor = event["id"]
                    self.events_processed += 1
                self.last_success = time.monotonic()
                self.poll_failures = 0
                if len(batch["events"]) < 1000:
                    await asyncio.sleep(self.settings.poll_interval)
            except asyncio.CancelledError:
                raise
            except (HTTPException, KeyError, ValueError) as exc:
                self.poll_failures += 1
                log.warning("Leitura de eventos indisponível; cursor=%s falha=%s", self.cursor, type(exc).__name__)
                await asyncio.sleep(min(1.0, self.settings.poll_interval * 2 ** min(self.poll_failures, 5)))

    async def close(self):
        sessions = [s for group in self.sessions.values() for s in group]
        for session in sessions:
            session.closing = True
            with suppress(Exception):
                await session.socket.close(code=1012, reason="Réplica reiniciando.")


def create_app(settings: Settings | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.settings = settings or Settings.from_env("chat")
        app.state.store = StoreClient(app.state.settings)
        status = await app.state.store.request("GET", "/health")
        distributor = Distributor(app.state.store, app.state.settings, status["latest_event_id"])
        app.state.distributor = distributor
        task = asyncio.create_task(distributor.run(), name="durable-event-reader")
        app.state.event_task = task
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
            await distributor.close()
            await app.state.store.close()

    app = FastAPI(title="Nexo Chat", version="1.0.0", lifespan=lifespan)
    add_instance_header(app)

    @app.get("/health")
    async def health(request: Request):
        result = await service_health(request)
        distributor = request.app.state.distributor
        if request.app.state.event_task.done() or (distributor.poll_failures and time.monotonic() - distributor.last_success > 3):
            raise HTTPException(503, {**result, "status": "degraded", "events": "unavailable"})
        result.update({"event_cursor": distributor.cursor,
                       "active_connections": sum(len(s) for s in distributor.sessions.values()),
                       "events_processed": distributor.events_processed,
                       "slow_connections_closed": distributor.slow_connections_closed})
        return result

    @app.get("/api/chat/conversations")
    async def conversations(request: Request, claims: dict = Depends(bearer_claims)):
        return await request.app.state.store.request("GET", "/internal/conversations", params={"user_id": claims["sub"]})

    @app.post("/api/chat/conversations/direct")
    async def direct(body: DirectInput, request: Request, claims: dict = Depends(bearer_claims)):
        return await request.app.state.store.request("POST", "/internal/conversations/direct", json={
            "user_id": claims["sub"], "peer_id": str(body.peer_id),
        })

    @app.post("/api/chat/conversations/group", status_code=201)
    async def group(body: GroupInput, request: Request, claims: dict = Depends(bearer_claims)):
        return await request.app.state.store.request("POST", "/internal/conversations/group", json={
            "user_id": claims["sub"], "name": body.name, "member_ids": [str(x) for x in body.member_ids],
        })

    @app.get("/api/chat/conversations/{conversation_id}/messages")
    async def history(conversation_id: UUID, request: Request, after: int | None = Query(None, ge=0),
                      before: int | None = Query(None, ge=1), limit: int = Query(100, ge=1, le=200),
                      claims: dict = Depends(bearer_claims)):
        if after is not None and before is not None:
            raise HTTPException(422, "Use after ou before, nunca os dois ao mesmo tempo.")
        params = {"user_id": claims["sub"], "limit": limit}
        if after is not None:
            params["after"] = after
        if before is not None:
            params["before"] = before
        return await request.app.state.store.request("GET", f"/internal/conversations/{conversation_id}/messages", params=params)

    @app.post("/api/chat/conversations/{conversation_id}/messages")
    async def send(conversation_id: UUID, body: MessageInput, request: Request, claims: dict = Depends(bearer_claims)):
        return await request.app.state.store.request("POST", f"/internal/conversations/{conversation_id}/messages", json={
            "user_id": claims["sub"], "content": body.content, "client_message_id": str(body.client_message_id),
        })

    @app.websocket("/ws")
    async def websocket_endpoint(socket: WebSocket):
        await socket.accept()
        session, writer, expiry = None, None, None
        store = socket.app.state.store
        settings = socket.app.state.settings
        distributor = socket.app.state.distributor

        async def write_frames(current):
            while True:
                payload = await current.queue.get()
                try:
                    await asyncio.wait_for(socket.send_json(payload), timeout=5.0)
                finally:
                    current.queue.task_done()

        async def expire_session(expiration):
            await asyncio.sleep(max(0, expiration - time.time()))
            with suppress(Exception):
                await socket.close(code=4401, reason="Sessão expirada. Entre novamente.")

        try:
            raw = await asyncio.wait_for(receive_text_frame(socket), timeout=5.0)
            if len(raw) > 8192:
                await socket.close(code=1009)
                return
            authentication = json.loads(raw)
            if not isinstance(authentication, dict) or authentication.get("type") != "auth" or not isinstance(authentication.get("token"), str):
                await socket.close(code=4401, reason="Autenticação necessária.")
                return
            try:
                claims = decode_token(authentication["token"], settings.jwt_secret)
            except jwt.InvalidTokenError:
                await socket.close(code=4401, reason="Sessão inválida ou expirada.")
                return
            await store.request("GET", f"/internal/users/{claims['sub']}")
            session = Session(socket, claims["sub"], asyncio.Queue(maxsize=settings.socket_queue_size))
            # Não há await entre a inscrição e o ready: o primeiro frame é sempre ready.
            distributor.add(session)
            distributor.enqueue(session, {"type": "ready", "instance_id": settings.instance_id,
                                          "user_id": session.user_id, "latest_event_id": distributor.cursor})
            writer = asyncio.create_task(write_frames(session))
            expiry = asyncio.create_task(expire_session(claims["exp"]))
            while True:
                receive = asyncio.create_task(receive_text_frame(socket))
                done, pending = await asyncio.wait([receive, writer, expiry], return_when=asyncio.FIRST_COMPLETED)
                if receive not in done:
                    receive.cancel()
                    with suppress(asyncio.CancelledError, WebSocketDisconnect, UnsupportedFrame):
                        await receive
                    break
                raw = receive.result()
                if time.time() >= claims["exp"]:
                    await socket.close(code=4401, reason="Sessão expirada.")
                    break
                if len(raw) > 20000:
                    await socket.close(code=1009, reason="Mensagem muito grande.")
                    break
                client_id = None
                try:
                    payload = json.loads(raw)
                    if not isinstance(payload, dict):
                        raise ValueError("Envie um objeto JSON.")
                    client_id = payload.get("client_message_id")
                    if payload.get("type") == "ping":
                        distributor.enqueue(session, {"type": "pong"})
                        continue
                    if payload.get("type") != "send":
                        raise ValueError("Tipo de evento desconhecido.")
                    cid = str(UUID(str(payload.get("conversation_id", ""))))
                    body = MessageInput.model_validate({"content": payload.get("content"), "client_message_id": client_id})
                    result = await store.request("POST", f"/internal/conversations/{cid}/messages", json={
                        "user_id": session.user_id, "content": body.content,
                        "client_message_id": str(body.client_message_id),
                    })
                    distributor.enqueue(session, {"type": "ack", "client_message_id": str(body.client_message_id), **result})
                except HTTPException as exc:
                    distributor.enqueue(session, {"type": "error", "code": exc.status_code,
                                                  "detail": exc.detail, "client_message_id": client_id})
                except (ValueError, ValidationError, TypeError):
                    distributor.enqueue(session, {"type": "error", "code": 422,
                                                  "detail": "Mensagem inválida. Verifique conteúdo, conversa e UUID.",
                                                  "client_message_id": client_id})
        except (asyncio.TimeoutError, json.JSONDecodeError):
            with suppress(Exception):
                await socket.close(code=4401, reason="Autentique a conexão em até 5 segundos.")
        except HTTPException:
            with suppress(Exception):
                await socket.close(code=1013, reason="Serviço temporariamente indisponível.")
        except (WebSocketDisconnect, RuntimeError, UnsupportedFrame):
            pass
        finally:
            if session:
                distributor.remove(session)
            for task in (writer, expiry):
                if task:
                    task.cancel()
            for task in (writer, expiry):
                if task:
                    with suppress(asyncio.CancelledError, WebSocketDisconnect, RuntimeError, asyncio.TimeoutError):
                        await task
            with suppress(Exception):
                await socket.close()

    return app


app = create_app()
