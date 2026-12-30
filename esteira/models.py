"""Types shared between modules."""

from typing import Literal

from pydantic import BaseModel

Sistema = Literal["email", "github", "chat", "nuvem"]


class Access(BaseModel, frozen=True):
    sistema: Sistema
    recurso: str  # e-mail account: "conta"


class ExtractedRequest(BaseModel):
    tipo: str | None = None
    pessoa: str | None = None
    time: str | None = None
    cargo: str | None = None
    nivel: str | None = None


class StructuredRequest(BaseModel):
    tipo: Literal["admissao", "desligamento"]
    pessoa: str
    email: str
    time: str | None
    cargo: str | None
    nivel: str | None
    gestor: dict[str, str] | None


class AccessPlan(BaseModel):
    comuns: list[Access]
    sensiveis: list[Access]
