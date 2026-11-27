"""Configuração explícita: nenhum segredo de produção fica no código."""

from dataclasses import dataclass
import os


@dataclass(frozen=True)
class Settings:
    store_url: str
    internal_token: str
    jwt_secret: str
    instance_id: str
    db_path: str
    token_ttl: int = 3600
    poll_interval: float = 0.05
    socket_queue_size: int = 512

    @classmethod
    def from_env(cls, service: str) -> "Settings":
        internal = os.environ.get("INTERNAL_TOKEN", "")
        secret = os.environ.get("JWT_SECRET", "")
        if len(internal) < 32 or len(secret) < 32:
            raise RuntimeError("Defina INTERNAL_TOKEN e JWT_SECRET com pelo menos 32 caracteres. Use scripts/run_local.py.")
        ttl = int(os.environ.get("TOKEN_TTL_SECONDS", "3600"))
        if not 10 <= ttl <= 86400:
            raise RuntimeError("TOKEN_TTL_SECONDS deve ficar entre 10 e 86400.")
        return cls(
            store_url=os.environ.get("STORE_URL", "http://127.0.0.1:8090").rstrip("/"),
            internal_token=internal,
            jwt_secret=secret,
            instance_id=os.environ.get("INSTANCE_ID", service),
            db_path=os.environ.get("DB_PATH", "data/chat.sqlite3"),
            token_ttl=ttl,
            poll_interval=max(0.01, float(os.environ.get("EVENT_POLL_INTERVAL", "0.05"))),
            socket_queue_size=max(16, int(os.environ.get("SOCKET_QUEUE_SIZE", "512"))),
        )
