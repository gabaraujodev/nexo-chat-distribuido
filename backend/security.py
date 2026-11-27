"""Senhas com PBKDF2 e tokens assinados compartilhados entre as réplicas."""

import base64
import hashlib
import hmac
import secrets
import time
from typing import Any

import jwt

PBKDF2_ITERATIONS = 600_000
JWT_ISSUER = "nexo-auth"
JWT_AUDIENCE = "nexo-chat"


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return "pbkdf2_sha256${}${}${}".format(
        PBKDF2_ITERATIONS,
        base64.b64encode(salt).decode("ascii"),
        base64.b64encode(digest).decode("ascii"),
    )


def verify_password(password: str, encoded: str) -> bool:
    try:
        algorithm, iterations, salt64, digest64 = encoded.split("$")
        if algorithm != "pbkdf2_sha256" or not 100_000 <= int(iterations) <= 2_000_000:
            return False
        salt = base64.b64decode(salt64, validate=True)
        expected = base64.b64decode(digest64, validate=True)
        actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, int(iterations))
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError):
        return False


def issue_token(user_id: str, secret: str, ttl: int = 3600) -> str:
    now = int(time.time())
    return jwt.encode(
        {"sub": user_id, "iat": now, "nbf": now, "exp": now + ttl,
         "iss": JWT_ISSUER, "aud": JWT_AUDIENCE, "jti": secrets.token_hex(16)},
        secret, algorithm="HS256",
    )


def decode_token(token: str, secret: str) -> dict[str, Any]:
    claims = jwt.decode(
        token, secret, algorithms=["HS256"], issuer=JWT_ISSUER,
        audience=JWT_AUDIENCE,
        options={"require": ["sub", "exp", "iat", "nbf", "iss", "aud", "jti"]},
    )
    if not isinstance(claims.get("sub"), str) or not claims["sub"]:
        raise jwt.InvalidTokenError("Token sem usuário.")
    return claims
