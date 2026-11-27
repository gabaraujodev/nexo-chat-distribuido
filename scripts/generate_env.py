#!/usr/bin/env python3
"""Gera segredos locais para Docker Compose; nunca sobrescreve um arquivo existente."""
import os
from pathlib import Path
import secrets

target = Path(__file__).resolve().parents[1] / ".env"
try:
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
except FileExistsError:
    print("O arquivo .env já existe e foi preservado.")
else:
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write("JWT_SECRET=" + secrets.token_urlsafe(48) + "\n")
        stream.write("INTERNAL_TOKEN=" + secrets.token_urlsafe(48) + "\n")
    print("Segredos gerados em .env. Não envie esse arquivo ao repositório.")
