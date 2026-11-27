"""O mesmo contrato de validação é usado em REST, WebSocket e Store."""

from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

Username = Annotated[str, StringConstraints(pattern=r"^[a-z0-9_]{3,24}$")]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)


class RegisterInput(StrictModel):
    username: Username
    display_name: str = Field(min_length=2, max_length=80)
    password: str = Field(min_length=8, max_length=128)

    @field_validator("display_name")
    @classmethod
    def clean_name(cls, value: str) -> str:
        value = value.strip()
        if len(value) < 2:
            raise ValueError("O nome precisa ter pelo menos 2 caracteres.")
        return value


class LoginInput(StrictModel):
    username: Username
    password: str = Field(min_length=1, max_length=128)


class DirectInput(StrictModel):
    peer_id: UUID


class GroupInput(StrictModel):
    name: str = Field(min_length=2, max_length=80)
    member_ids: list[UUID] = Field(min_length=1, max_length=99)

    @field_validator("name")
    @classmethod
    def clean_name(cls, value: str) -> str:
        value = value.strip()
        if len(value) < 2:
            raise ValueError("O grupo precisa de um nome com pelo menos 2 caracteres.")
        return value


class MessageInput(StrictModel):
    content: str = Field(min_length=1, max_length=4000)
    client_message_id: UUID

    @field_validator("content")
    @classmethod
    def nonblank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("A mensagem não pode conter apenas espaços.")
        return value
