"""Read-only client of the Nimbus directory MCP server."""

import asyncio
from datetime import timedelta

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from esteira.config import DIRECTORY_URL, HTTP_TIMEOUT_S, RETRY_CAP_S, RETRY_INITIAL_S

_ATTEMPTS = 5


class DirectoryUnavailable(Exception):
    """The directory did not answer after every attempt."""


async def _call_once(tool: str, arguments: dict) -> dict:
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_S) as http:
        async with streamable_http_client(DIRECTORY_URL, http_client=http) as (read, write, _):
            timeout = timedelta(seconds=HTTP_TIMEOUT_S)
            async with ClientSession(read, write, read_timeout_seconds=timeout) as session:
                await session.initialize()
                result = await session.call_tool(tool, arguments)
    if result.isError:
        raise RuntimeError(result.content[0].text)
    return result.structuredContent


async def _call(tool: str, arguments: dict) -> dict:
    delay = RETRY_INITIAL_S
    for attempt in range(1, _ATTEMPTS + 1):
        try:
            return await _call_once(tool, arguments)
        except Exception as error:
            if attempt == _ATTEMPTS:
                raise DirectoryUnavailable(f"{tool}: diretório indisponível") from error
            await asyncio.sleep(delay)
            delay = min(delay * 2, RETRY_CAP_S)


def _found(result: dict) -> dict | None:
    return result if result.pop("encontrado") else None


async def find_team(name: str) -> dict | None:
    return _found(await _call("consultar_time", {"nome_ou_id": name}))


async def list_teams() -> list[dict]:
    return (await _call("listar_times", {}))["times"]


async def list_jobs() -> dict:
    return await _call("listar_cargos", {})


async def find_employee(name_or_email: str) -> dict | None:
    return _found(await _call("consultar_colaborador", {"nome_ou_email": name_or_email}))
