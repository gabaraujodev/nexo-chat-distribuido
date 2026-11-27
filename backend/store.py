"""Store: dono exclusivo do SQLite e do log durável de distribuição.

Cada mensagem e seu evento são confirmados na mesma transação. As réplicas de
Chat acessam este processo por HTTP e nunca montam o arquivo SQLite pela rede.
"""

from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timezone
import hmac
import json
from pathlib import Path
import sqlite3
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import Field

from backend.common import add_instance_header
from backend.models import GroupInput, MessageInput, StrictModel, Username
from backend.settings import Settings


class RepositoryError(Exception):
    def __init__(self, status: int, detail: str):
        self.status, self.detail = status, detail
        super().__init__(detail)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    username TEXT NOT NULL UNIQUE,
    display_name TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK(kind IN ('direct', 'group')),
    name TEXT,
    direct_key TEXT UNIQUE,
    created_by TEXT NOT NULL REFERENCES users(id),
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS memberships (
    conversation_id TEXT NOT NULL REFERENCES conversations(id),
    user_id TEXT NOT NULL REFERENCES users(id),
    PRIMARY KEY(conversation_id, user_id)
);
CREATE INDEX IF NOT EXISTS memberships_user ON memberships(user_id, conversation_id);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL REFERENCES conversations(id),
    sender_id TEXT NOT NULL REFERENCES users(id),
    content TEXT NOT NULL CHECK(length(content) BETWEEN 1 AND 4000),
    client_message_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(sender_id, client_message_id)
);
CREATE INDEX IF NOT EXISTS messages_conversation ON messages(conversation_id, id);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL CHECK(kind IN ('message', 'conversation')),
    payload TEXT NOT NULL,
    recipients TEXT NOT NULL,
    created_at TEXT NOT NULL
);
PRAGMA user_version = 1;
"""


class Repository:
    """API síncrona testável. O FastAPI executa seus handlers em threads."""

    def __init__(self, path: str):
        self.path = str(path)

    def initialize(self):
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)

    @contextmanager
    def connection(self):
        conn = sqlite3.connect(self.path, timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=15000")
        conn.execute("PRAGMA synchronous=FULL")
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def transaction(self, write=False):
        with self.connection() as conn:
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                yield conn
                conn.commit()
            except BaseException:
                conn.rollback()
                raise

    @staticmethod
    def public_user(row):
        return {key: row[key] for key in ("id", "username", "display_name", "created_at")}

    @staticmethod
    def require_user(conn, user_id):
        row = conn.execute("SELECT * FROM users WHERE id=?", (str(user_id),)).fetchone()
        if row is None:
            raise RepositoryError(404, "Usuário não encontrado.")
        return row

    @staticmethod
    def require_member(conn, conversation_id, user_id):
        row = conn.execute(
            "SELECT 1 FROM memberships WHERE conversation_id=? AND user_id=?",
            (str(conversation_id), str(user_id)),
        ).fetchone()
        if row is None:
            raise RepositoryError(403, "Você não participa desta conversa.")

    @staticmethod
    def append_event(conn, kind, payload, recipients):
        cursor = conn.execute(
            "INSERT INTO events(kind,payload,recipients,created_at) VALUES(?,?,?,?)",
            (kind, json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
             json.dumps(sorted(set(recipients)), separators=(",", ":")), utc_now()),
        )
        return cursor.lastrowid

    def create_user(self, username, display_name, password_hash):
        user = {"id": str(uuid4()), "username": username,
                "display_name": display_name, "created_at": utc_now()}
        try:
            with self.transaction(write=True) as conn:
                conn.execute(
                    "INSERT INTO users(id,username,display_name,password_hash,created_at) VALUES(?,?,?,?,?)",
                    (user["id"], username, display_name, password_hash, user["created_at"]),
                )
        except sqlite3.IntegrityError as exc:
            raise RepositoryError(409, "Este nome de usuário já está em uso.") from exc
        return user

    def get_user(self, user_id):
        with self.transaction() as conn:
            return self.public_user(self.require_user(conn, user_id))

    def auth_user(self, username):
        with self.transaction() as conn:
            row = conn.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
            if row is None:
                raise RepositoryError(404, "Usuário não encontrado.")
            return dict(row)

    def search_users(self, exclude_id, query=""):
        pattern = "%" + query.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        with self.transaction() as conn:
            self.require_user(conn, exclude_id)
            rows = conn.execute(
                "SELECT * FROM users WHERE id != ? AND "
                "(lower(username) LIKE ? ESCAPE '\\' OR lower(display_name) LIKE ? ESCAPE '\\') "
                "ORDER BY username LIMIT 200", (str(exclude_id), pattern, pattern),
            ).fetchall()
            return [self.public_user(row) for row in rows]

    def message_dict(self, conn, row):
        message = dict(row)
        message["sender"] = self.public_user(self.require_user(conn, row["sender_id"]))
        return message

    def conversation_dict(self, conn, conversation_id):
        row = conn.execute("SELECT * FROM conversations WHERE id=?", (str(conversation_id),)).fetchone()
        if row is None:
            raise RepositoryError(404, "Conversa não encontrada.")
        value = {key: row[key] for key in ("id", "kind", "name", "created_at", "created_by")}
        members = conn.execute(
            "SELECT u.* FROM memberships m JOIN users u ON u.id=m.user_id "
            "WHERE m.conversation_id=? ORDER BY u.username", (str(conversation_id),),
        ).fetchall()
        value["members"] = [self.public_user(user) for user in members]
        last = conn.execute(
            "SELECT * FROM messages WHERE conversation_id=? ORDER BY id DESC LIMIT 1",
            (str(conversation_id),),
        ).fetchone()
        value["last_message"] = self.message_dict(conn, last) if last else None
        return value

    def list_conversations(self, user_id):
        with self.transaction() as conn:
            self.require_user(conn, user_id)
            rows = conn.execute(
                "SELECT c.id FROM conversations c JOIN memberships m ON m.conversation_id=c.id "
                "WHERE m.user_id=? ORDER BY c.created_at DESC,c.id", (str(user_id),),
            ).fetchall()
            conversations = [self.conversation_dict(conn, row["id"]) for row in rows]
            conversations.sort(
                key=lambda c: (c["last_message"]["created_at"] if c["last_message"] else c["created_at"],
                               c["last_message"]["id"] if c["last_message"] else 0), reverse=True,
            )
            return conversations

    def create_direct(self, user_id, peer_id):
        user_id, peer_id = str(user_id), str(peer_id)
        if user_id == peer_id:
            raise RepositoryError(422, "Escolha outro usuário para a conversa privada.")
        key = ":".join(sorted((user_id, peer_id)))
        with self.transaction(write=True) as conn:
            self.require_user(conn, user_id)
            self.require_user(conn, peer_id)
            existing = conn.execute("SELECT id FROM conversations WHERE direct_key=?", (key,)).fetchone()
            if existing:
                return self.conversation_dict(conn, existing["id"])
            cid = str(uuid4())
            conn.execute(
                "INSERT INTO conversations(id,kind,name,direct_key,created_by,created_at) VALUES(?,'direct',NULL,?,?,?)",
                (cid, key, user_id, utc_now()),
            )
            conn.executemany("INSERT INTO memberships(conversation_id,user_id) VALUES(?,?)", [(cid, user_id), (cid, peer_id)])
            self.append_event(conn, "conversation", {"conversation_id": cid}, [user_id, peer_id])
            return self.conversation_dict(conn, cid)

    def create_group(self, user_id, name, member_ids):
        user_id = str(user_id)
        members = sorted(set([user_id] + [str(x) for x in member_ids]))
        if not 2 <= len(members) <= 100:
            raise RepositoryError(422, "O grupo deve ter entre 2 e 100 pessoas.")
        if not 2 <= len(name.strip()) <= 80:
            raise RepositoryError(422, "O nome do grupo deve ter entre 2 e 80 caracteres.")
        with self.transaction(write=True) as conn:
            for member in members:
                self.require_user(conn, member)
            cid = str(uuid4())
            conn.execute(
                "INSERT INTO conversations(id,kind,name,direct_key,created_by,created_at) VALUES(?,'group',?,NULL,?,?)",
                (cid, name.strip(), user_id, utc_now()),
            )
            conn.executemany("INSERT INTO memberships(conversation_id,user_id) VALUES(?,?)", [(cid, member) for member in members])
            self.append_event(conn, "conversation", {"conversation_id": cid}, members)
            return self.conversation_dict(conn, cid)

    def send_message(self, user_id, conversation_id, content, client_message_id):
        user_id, conversation_id, client_message_id = str(user_id), str(conversation_id), str(client_message_id)
        if not isinstance(content, str) or not content.strip() or len(content) > 4000:
            raise RepositoryError(422, "A mensagem deve ter entre 1 e 4000 caracteres e não pode ser vazia.")
        try:
            client_message_id = str(UUID(client_message_id))
        except ValueError as exc:
            raise RepositoryError(422, "client_message_id deve ser um UUID.") from exc
        with self.transaction(write=True) as conn:
            self.require_member(conn, conversation_id, user_id)
            existing = conn.execute(
                "SELECT * FROM messages WHERE sender_id=? AND client_message_id=?", (user_id, client_message_id),
            ).fetchone()
            if existing:
                if existing["conversation_id"] != conversation_id or existing["content"] != content:
                    raise RepositoryError(409, "Identificador já utilizado para outra mensagem.")
                return {"message": self.message_dict(conn, existing), "duplicate": True}
            cursor = conn.execute(
                "INSERT INTO messages(conversation_id,sender_id,content,client_message_id,created_at) VALUES(?,?,?,?,?)",
                (conversation_id, user_id, content, client_message_id, utc_now()),
            )
            row = conn.execute("SELECT * FROM messages WHERE id=?", (cursor.lastrowid,)).fetchone()
            message = self.message_dict(conn, row)
            recipients = [r["user_id"] for r in conn.execute(
                "SELECT user_id FROM memberships WHERE conversation_id=?", (conversation_id,),
            ).fetchall()]
            self.append_event(conn, "message", {"message": message}, recipients)
            return {"message": message, "duplicate": False}

    def history(self, user_id, conversation_id, after=None, before=None, limit=100):
        if after is not None and before is not None:
            raise RepositoryError(422, "Use after ou before, nunca os dois ao mesmo tempo.")
        if not 1 <= limit <= 200:
            raise RepositoryError(422, "limit deve estar entre 1 e 200.")
        with self.transaction() as conn:
            self.require_member(conn, conversation_id, user_id)
            if after is not None:
                rows = conn.execute(
                    "SELECT * FROM messages WHERE conversation_id=? AND id>? ORDER BY id LIMIT ?",
                    (str(conversation_id), after, limit + 1),
                ).fetchall()
                selected = rows[:limit]
            else:
                condition, parameters = (" AND id<?", [before]) if before is not None else ("", [])
                rows = conn.execute(
                    "SELECT * FROM messages WHERE conversation_id=?" + condition + " ORDER BY id DESC LIMIT ?",
                    [str(conversation_id), *parameters, limit + 1],
                ).fetchall()
                selected = list(reversed(rows[:limit]))
            messages = [self.message_dict(conn, row) for row in selected]
            return {"messages": messages, "has_more": len(rows) > limit,
                    "next_after": messages[-1]["id"] if messages else (after or 0),
                    "next_before": messages[0]["id"] if messages else None}

    def events(self, after=0, limit=1000):
        with self.transaction() as conn:
            rows = conn.execute("SELECT * FROM events WHERE id>? ORDER BY id LIMIT ?", (after, limit)).fetchall()
            latest = conn.execute("SELECT COALESCE(MAX(id),0) AS n FROM events").fetchone()["n"]
            events = [{"id": r["id"], "kind": r["kind"], "payload": json.loads(r["payload"]),
                       "recipients": json.loads(r["recipients"]), "created_at": r["created_at"]} for r in rows]
            return {"events": events, "latest_event_id": latest,
                    "next_after": events[-1]["id"] if events else after}

    def health(self):
        with self.connection() as conn:
            latest = conn.execute("SELECT COALESCE(MAX(id),0) FROM events").fetchone()[0]
            return {"status": "ok", "latest_event_id": latest, "schema_version": conn.execute("PRAGMA user_version").fetchone()[0]}


class StoredUser(StrictModel):
    username: Username
    display_name: str = Field(min_length=2, max_length=80)
    password_hash: str = Field(min_length=30, max_length=256)


class StoredDirect(StrictModel):
    user_id: UUID
    peer_id: UUID


class StoredGroup(GroupInput):
    user_id: UUID


class StoredMessage(MessageInput):
    user_id: UUID


def repository(request: Request) -> Repository:
    return request.app.state.repository


def internal_auth(request: Request, x_internal_token: Annotated[str | None, Header()] = None):
    if not x_internal_token or not hmac.compare_digest(x_internal_token, request.app.state.settings.internal_token):
        raise HTTPException(401, "Acesso interno não autorizado.")


def create_app(settings: Settings | None = None, repo: Repository | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        import asyncio
        app.state.settings = settings or Settings.from_env("store")
        app.state.repository = repo or Repository(app.state.settings.db_path)
        await asyncio.to_thread(app.state.repository.initialize)
        yield

    app = FastAPI(title="Nexo Store", version="1.0.0", lifespan=lifespan)
    add_instance_header(app)

    @app.exception_handler(RepositoryError)
    async def domain_error(request, exc):
        return JSONResponse(status_code=exc.status, content={"detail": exc.detail})

    @app.exception_handler(sqlite3.OperationalError)
    async def unavailable_database(request, exc):
        return JSONResponse(status_code=503, content={"detail": "Banco temporariamente indisponível."})

    @app.get("/health")
    def health(request: Request, db: Repository = Depends(repository)):
        return {**db.health(), "instance_id": request.app.state.settings.instance_id}

    router = APIRouter(prefix="/internal", dependencies=[Depends(internal_auth)])

    @router.post("/users", status_code=201)
    def create_user(body: StoredUser, db: Repository = Depends(repository)):
        return {"user": db.create_user(body.username, body.display_name.strip(), body.password_hash)}

    @router.get("/users/auth")
    def get_auth_user(username: str, db: Repository = Depends(repository)):
        return {"user": db.auth_user(username)}

    @router.get("/users")
    def get_users(exclude_id: UUID, q: str = Query("", max_length=80), db: Repository = Depends(repository)):
        return {"users": db.search_users(exclude_id, q)}

    @router.get("/users/{user_id}")
    def get_user(user_id: UUID, db: Repository = Depends(repository)):
        return {"user": db.get_user(user_id)}

    @router.get("/conversations")
    def conversations(user_id: UUID, db: Repository = Depends(repository)):
        return {"conversations": db.list_conversations(user_id)}

    @router.post("/conversations/direct")
    def direct(body: StoredDirect, db: Repository = Depends(repository)):
        return {"conversation": db.create_direct(body.user_id, body.peer_id)}

    @router.post("/conversations/group", status_code=201)
    def group(body: StoredGroup, db: Repository = Depends(repository)):
        return {"conversation": db.create_group(body.user_id, body.name, body.member_ids)}

    @router.get("/conversations/{conversation_id}/messages")
    def history(conversation_id: UUID, user_id: UUID,
                after: int | None = Query(None, ge=0), before: int | None = Query(None, ge=1),
                limit: int = Query(100, ge=1, le=200), db: Repository = Depends(repository)):
        return db.history(user_id, conversation_id, after, before, limit)

    @router.post("/conversations/{conversation_id}/messages")
    def message(conversation_id: UUID, body: StoredMessage, db: Repository = Depends(repository)):
        return db.send_message(body.user_id, conversation_id, body.content, body.client_message_id)

    @router.get("/events")
    def events(after: int = Query(0, ge=0), limit: int = Query(1000, ge=1, le=2000), db: Repository = Depends(repository)):
        return db.events(after, limit)

    app.include_router(router)
    return app


app = create_app()
