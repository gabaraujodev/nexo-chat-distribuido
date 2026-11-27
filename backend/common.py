"""Infraestrutura HTTP compartilhada, sem estado de sessão local."""

import logging

import httpx
import jwt
from fastapi import HTTPException, Request

from backend.security import decode_token
from backend.settings import Settings

log = logging.getLogger("nexo")


class StoreClient:
    def __init__(self, settings: Settings):
        self.client = httpx.AsyncClient(
            base_url=settings.store_url,
            headers={"X-Internal-Token": settings.internal_token},
            timeout=httpx.Timeout(15.0, connect=2.0),
            limits=httpx.Limits(max_connections=150, max_keepalive_connections=50),
            trust_env=False,
        )

    async def request(self, method: str, path: str, **kwargs):
        try:
            response = await self.client.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            log.warning("Store indisponível: %s", type(exc).__name__)
            raise HTTPException(503, "Persistência temporariamente indisponível. Tente novamente.") from exc
        if response.status_code >= 400:
            try:
                detail = response.json().get("detail", "Falha de persistência.")
            except ValueError:
                detail = "Falha de persistência."
            raise HTTPException(response.status_code, detail)
        return response.json()

    async def close(self):
        await self.client.aclose()


def bearer_claims(request: Request) -> dict:
    authorization = request.headers.get("authorization", "")
    prefix, _, token = authorization.partition(" ")
    if prefix.lower() != "bearer" or not token:
        raise HTTPException(401, "Autenticação necessária.", headers={"WWW-Authenticate": "Bearer"})
    try:
        return decode_token(token, request.app.state.settings.jwt_secret)
    except jwt.InvalidTokenError as exc:
        raise HTTPException(401, "Sessão inválida ou expirada.", headers={"WWW-Authenticate": "Bearer"}) from exc


async def service_health(request: Request) -> dict:
    settings = request.app.state.settings
    try:
        result = await request.app.state.store.request("GET", "/health")
    except HTTPException as exc:
        raise HTTPException(503, {"status": "degraded", "instance_id": settings.instance_id, "store": "unavailable"}) from exc
    return {"status": "ok", "instance_id": settings.instance_id, "store": result["status"]}


def add_instance_header(app):
    @app.middleware("http")
    async def identify(request, call_next):
        response = await call_next(request)
        if hasattr(request.app.state, "settings"):
            response.headers["X-Instance-Id"] = request.app.state.settings.instance_id
        response.headers["Cache-Control"] = "no-store"
        return response
