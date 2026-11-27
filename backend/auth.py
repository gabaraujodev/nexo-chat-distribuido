"""Cadastro, credenciais e emissão de JWT em réplicas sem sessão local."""

import asyncio
from contextlib import asynccontextmanager
import secrets

from fastapi import Depends, FastAPI, HTTPException, Query, Request

from backend.common import StoreClient, add_instance_header, bearer_claims, service_health
from backend.models import LoginInput, RegisterInput
from backend.security import hash_password, issue_token, verify_password
from backend.settings import Settings


def create_app(settings: Settings | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.settings = settings or Settings.from_env("auth")
        app.state.store = StoreClient(app.state.settings)
        app.state.hash_slots = asyncio.Semaphore(8)
        app.state.dummy_hash = await asyncio.to_thread(hash_password, secrets.token_urlsafe(32))
        yield
        await app.state.store.close()

    app = FastAPI(title="Nexo Auth", version="1.0.0", lifespan=lifespan)
    add_instance_header(app)
    app.get("/health")(service_health)

    def token_response(request, user):
        settings = request.app.state.settings
        return {"access_token": issue_token(user["id"], settings.jwt_secret, settings.token_ttl),
                "token_type": "bearer", "expires_in": settings.token_ttl, "user": user}

    @app.post("/api/auth/register", status_code=201)
    async def register(body: RegisterInput, request: Request):
        async with request.app.state.hash_slots:
            password_hash = await asyncio.to_thread(hash_password, body.password)
        result = await request.app.state.store.request("POST", "/internal/users", json={
            "username": body.username, "display_name": body.display_name, "password_hash": password_hash,
        })
        return token_response(request, result["user"])

    @app.post("/api/auth/login")
    async def login(body: LoginInput, request: Request):
        stored = None
        try:
            response = await request.app.state.store.request("GET", "/internal/users/auth", params={"username": body.username})
            stored = response["user"]
        except HTTPException as exc:
            if exc.status_code != 404:
                raise
        candidate = stored["password_hash"] if stored else request.app.state.dummy_hash
        async with request.app.state.hash_slots:
            valid = await asyncio.to_thread(verify_password, body.password, candidate)
        if stored is None or not valid:
            raise HTTPException(401, "Usuário ou senha inválidos.", headers={"WWW-Authenticate": "Bearer"})
        user = {k: stored[k] for k in ("id", "username", "display_name", "created_at")}
        return token_response(request, user)

    @app.get("/api/auth/me")
    async def me(request: Request, claims: dict = Depends(bearer_claims)):
        return await request.app.state.store.request("GET", f"/internal/users/{claims['sub']}")

    @app.get("/api/auth/users")
    async def users(request: Request, q: str = Query("", max_length=80), claims: dict = Depends(bearer_claims)):
        return await request.app.state.store.request("GET", "/internal/users", params={"exclude_id": claims["sub"], "q": q})

    return app


app = create_app()
