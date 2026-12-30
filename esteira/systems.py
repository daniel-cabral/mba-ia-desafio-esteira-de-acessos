"""One-time writes to the four simulated systems.

Every write follows a read that shows it is still needed. This is what keeps each
access unique when a system saves and still answers an error.
"""

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Literal
from urllib.parse import quote

import httpx
from pydantic import BaseModel

from esteira import config, store
from esteira.models import Access, Sistema
from esteira.policy import all_resources

# Trail result of a conclusive write, by operation: (our write did it, it was already so).
_WRITE_RESULTS = {"criar": ("criado", "ja_existia", 409), "remover": ("removido", "nao_encontrado", 404)}


class Limit(BaseModel):
    max_attempts: int | None = None
    max_seconds: float | None = None


class Outcome(BaseModel):
    access: Access
    status: Literal["feito", "ja_estava", "falhou"]
    erro: str | None = None


class _Inconclusive(Exception):
    """5xx, timeout or connection error: worth another attempt."""


class _Failed(Exception):
    """No further attempt: unexpected answer or limit reached."""


@dataclass
class _Run:
    client: httpx.AsyncClient
    pedido_id: str
    sistema: Sistema
    limit: Limit
    started: float = field(default_factory=time.monotonic)


@dataclass
class _Target:
    """How to read one access and how to write it to the desired state."""

    recurso: str
    read_path: str
    read_params: dict | None
    found: Callable[[dict], bool]
    method: str
    write_path: str
    write_args: dict = field(default_factory=dict)


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url=config.SYSTEMS_URL, timeout=config.HTTP_TIMEOUT_S)


def _target(email: str, access: Access, present: bool) -> _Target:
    recurso, person = access.recurso, quote(email, safe="")
    method = "POST" if present else "DELETE"
    if access.sistema == "email":
        path = "/email/contas"
        return _Target(
            recurso, path, None, lambda body: email in body["contas"],
            method, path if present else f"{path}/{person}",
            {"json": {"email": email}} if present else {},
        )
    if access.sistema == "github":
        path = f"/github/times/{quote(recurso, safe='')}/membros"
        return _Target(
            recurso, path, None, lambda body: email in body["membros"],
            "PUT" if present else "DELETE", f"{path}/{person}",
        )
    if access.sistema == "chat":
        path = f"/chat/canais/{quote(recurso, safe='')}/membros"
        args = {"json": {"email": email}, "headers": {"Idempotency-Key": f"acesso:{email}:{recurso}"}}
        return _Target(
            recurso, path, None, lambda body: any(r["email"] == email for r in body["registros"]),
            method, path if present else f"{path}/{person}",
            args if present else {},
        )
    # nuvem: only granted here, removal goes by assignment id (see _revoke_cloud).
    return _Target(
        recurso, "/nuvem/papeis", {"email": email},
        lambda body: any(a["papel"] == recurso for a in body["atribuicoes"]),
        "POST", "/nuvem/papeis", {"json": {"email": email, "papel": recurso}},
    )


async def _call(
    run: _Run,
    operacao: Literal["ler", "criar", "remover"],
    recurso: str,
    tentativa: int,
    method: str,
    path: str,
    found: Callable[[dict], bool] | None = None,
    **kwargs,
) -> str:
    """Make one HTTP call, record it in the trail and return its conclusive result."""
    entry = {"sistema": run.sistema, "operacao": operacao, "recurso": recurso, "tentativa": tentativa}

    def record(**outcome) -> None:
        store.add_trail(run.pedido_id, "chamada_sistema", entry | outcome)

    try:
        response = await run.client.request(method, path, **kwargs)
    except httpx.TransportError as exc:
        erro = type(exc).__name__
        record(erro=erro, resultado="erro")
        raise _Inconclusive(erro) from exc

    status = response.status_code
    resultado = None
    if operacao == "ler":
        if response.is_success:
            try:
                resultado = "presente" if found(response.json()) else "ausente"
            except (ValueError, KeyError, TypeError, AttributeError) as exc:
                erro = "corpo inválido"
                record(status=status, erro=erro, resultado="erro")
                raise _Inconclusive(erro) from exc
    else:
        done, already, already_status = _WRITE_RESULTS[operacao]
        if response.is_success:
            resultado = done
        elif status == already_status:
            resultado = already
    record(status=status, resultado=resultado or "erro")
    if resultado is None:
        raise (_Inconclusive if status >= 500 else _Failed)(f"HTTP {status}")
    return resultado


async def _retry[T](run: _Run, attempt: Callable[[int], Awaitable[T]]) -> T:
    """Repeat an attempt while it is inconclusive and the limit allows."""
    limit = run.limit
    deadline = None if limit.max_seconds is None else run.started + limit.max_seconds
    wait, last = config.RETRY_INITIAL_S, "nenhuma tentativa feita"
    number = 0
    while True:
        if deadline is not None and time.monotonic() >= deadline:
            raise _Failed(f"prazo esgotado ({last})")
        number += 1
        try:
            return await attempt(number)
        except _Inconclusive as exc:
            last = str(exc)
        if limit.max_attempts is not None and number >= limit.max_attempts:
            raise _Failed(f"tentativas esgotadas ({last})")
        await asyncio.sleep(wait)
        wait = min(wait * 2, config.RETRY_CAP_S)


async def _ensure(run: _Run, access: Access, target: _Target, present: bool) -> Outcome:
    """Bring one access to the desired state, writing only after reading that it is needed."""
    desired = "presente" if present else "ausente"
    operacao = "criar" if present else "remover"
    ours = False  # our write succeeded, or may have
    last_number = 0

    async def read(number: int) -> str:
        return await _call(
            run, "ler", target.recurso, number, "GET", target.read_path,
            target.found, params=target.read_params,
        )

    async def attempt(number: int) -> None:
        nonlocal ours, last_number
        last_number = number
        if await read(number) == desired:
            return
        try:
            result = await _call(
                run, operacao, target.recurso, number, target.method, target.write_path, **target.write_args
            )
        except _Inconclusive:
            ours = True
            raise
        ours = ours or result == _WRITE_RESULTS[operacao][0]
        # A removal is only done once a read confirms nothing is left.
        if not present and await read(number) != desired:
            raise _Inconclusive("acesso ainda presente")

    try:
        await _retry(run, attempt)
    except _Failed as exc:
        # Our last write may have been saved: one more read closes that attempt, even past the deadline.
        confirmed = False
        if ours:
            try:
                confirmed = await read(last_number) == desired
            except (_Inconclusive, _Failed):
                pass
        if not confirmed:
            return Outcome(access=access, status="falhou", erro=str(exc))
    return Outcome(access=access, status="feito" if ours else "ja_estava")


async def grant(pedido_id: str, email: str, access: Access, limit: Limit) -> Outcome:
    async with _client() as client:
        run = _Run(client, pedido_id, access.sistema, limit)
        return await _ensure(run, access, _target(email, access, present=True), present=True)


def _unexpected(access: Access, exc: Exception) -> Outcome:
    erro = str(exc) if isinstance(exc, _Failed) else f"erro inesperado: {type(exc).__name__}: {exc}"
    return Outcome(access=access, status="falhou", erro=erro)


async def _remove(run: _Run, access: Access, target: _Target) -> Outcome:
    """Remove one access. An exception must not lose the outcomes of the others."""
    try:
        return await _ensure(run, access, target, present=False)
    except Exception as exc:
        return _unexpected(access, exc)


async def _revoke_cloud(run: _Run, email: str) -> list[Outcome]:
    """Remove every assignment listed for the e-mail, then list again."""

    async def listing() -> list[dict]:
        async def attempt(number: int) -> list[dict]:
            found: list[dict] = []

            def collect(body: dict) -> bool:
                found.extend({"id": a["id"], "papel": a["papel"]} for a in body["atribuicoes"])
                return bool(found)

            await _call(run, "ler", "*", number, "GET", "/nuvem/papeis", collect, params={"email": email})
            return found

        return await _retry(run, attempt)

    outcomes, tried = [], set()
    try:
        for item in await listing():
            ident = item["id"]
            tried.add(ident)
            target = _Target(
                item["papel"], "/nuvem/papeis", {"email": email},
                lambda body, ident=ident: any(a["id"] == ident for a in body["atribuicoes"]),
                "DELETE", f"/nuvem/papeis/{quote(ident, safe='')}",
            )
            access = Access(sistema="nuvem", recurso=item["papel"])
            outcomes.append(await _remove(run, access, target))
        if tried:
            outcomes += [
                Outcome(
                    access=Access(sistema="nuvem", recurso=item["papel"]),
                    status="falhou",
                    erro="atribuição ainda presente",
                )
                for item in await listing()
                if item["id"] not in tried
            ]
    except Exception as exc:
        outcomes.append(_unexpected(Access(sistema="nuvem", recurso="*"), exc))
    return outcomes


async def revoke_all(pedido_id: str, email: str, sistema: Sistema, limit: Limit) -> list[Outcome]:
    """Remove every access of the person in one system. The limit covers the whole system."""
    async with _client() as client:
        run = _Run(client, pedido_id, sistema, limit)
        if sistema == "nuvem":
            outcomes = await _revoke_cloud(run, email)
        else:
            recursos = ["conta"] if sistema == "email" else all_resources(sistema)
            outcomes = []
            for recurso in recursos:
                access = Access(sistema=sistema, recurso=recurso)
                target = _target(email, access, present=False)
                outcomes.append(await _remove(run, access, target))
    return [outcome for outcome in outcomes if outcome.status != "ja_estava"]
