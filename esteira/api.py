"""HTTP API of the access pipeline."""

import asyncio
import logging
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from google.adk.runners import Runner
from google.adk.sessions import DatabaseSessionService
from google.adk.workflow.utils._workflow_hitl_utils import create_request_input_response
from google.genai import types
from starlette.exceptions import HTTPException as StarletteHTTPException

from esteira import config, store
from esteira.audit import pause_of
from esteira.workflow import APP_NAME, build_app, is_finished

logger = logging.getLogger(__name__)

_USER_ID = "rh"
# Messages of the errors raised by the router itself.
_ROUTER_ERRORS = {
    "Not Found": "Rota não encontrada.",
    "Method Not Allowed": "Método não permitido.",
}
# Runs in progress: keeps a reference to each task until it ends.
_runs: set[asyncio.Task] = set()


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    store.create_schema()
    sessions = DatabaseSessionService(config.SESSIONS_DB_URL)
    runner = Runner(app=build_app(), session_service=sessions)
    app.state.runner = runner
    yield
    # An offboarding may insist forever, so a shutdown only waits a while for the runs.
    if _runs:
        _, stuck = await asyncio.wait(_runs, timeout=config.SHUTDOWN_GRACE_S)
        for task in stuck:
            task.cancel()
        await asyncio.gather(*stuck, return_exceptions=True)
    await runner.close()
    await sessions.db_engine.dispose()


app = FastAPI(lifespan=_lifespan, openapi_url=None)


@app.exception_handler(StarletteHTTPException)
async def _http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    detail = _ROUTER_ERRORS.get(exc.detail, exc.detail)
    return JSONResponse({"detail": detail}, exc.status_code, exc.headers)


@app.exception_handler(Exception)
async def _unhandled_error(request: Request, exc: Exception) -> JSONResponse:
    return JSONResponse({"detail": "Erro interno da API."}, 500)


def _fail(pedido_id: str, motivo: str) -> None:
    try:
        detail = {"motivo": motivo, "falhas": store.get_failures(pedido_id)}
        store.add_trail(pedido_id, "pedido_falhou", detail)
    except Exception:
        logger.exception("Falha ao registrar o motivo na trilha")
    store.set_status(pedido_id, "falhou", None)


async def _execute(runner: Runner, pedido_id: str, part: types.Part, new: bool) -> None:
    """Run the workflow until it stops and store the resulting status."""
    try:
        if new:
            await runner.session_service.create_session(
                app_name=APP_NAME, user_id=_USER_ID, session_id=pedido_id
            )
        pause, finished = None, False
        # The whole stream is consumed: sibling branches still write after a pause opens.
        async for event in runner.run_async(
            user_id=_USER_ID,
            session_id=pedido_id,
            new_message=types.Content(role="user", parts=[part]),
        ):
            pause = pause_of(event) or pause
            finished = finished or is_finished(event)
        if store.has_failure(pedido_id):
            motivo = "Um ou mais acessos falharam."
        elif pause:
            interrupt_id, payload = pause
            store.set_status(pedido_id, "aguardando_resposta", {"id": interrupt_id, **payload})
            return
        elif finished:
            store.set_status(pedido_id, "concluido", None)
            return
        else:
            motivo = "O fluxo parou antes da conclusão."
    except BaseException as exc:
        logger.exception("Falha na execução do pedido %s", pedido_id)
        _fail(pedido_id, f"A execução foi interrompida: {type(exc).__name__}: {exc}")
        if not isinstance(exc, Exception):
            raise
        return
    _fail(pedido_id, motivo)


async def _run(request: Request, pedido_id: str, part: types.Part, new: bool = False) -> dict:
    task = asyncio.create_task(_execute(request.app.state.runner, pedido_id, part, new))
    _runs.add(task)
    task.add_done_callback(_runs.discard)
    # A client that disconnects must not cancel writes in progress.
    await asyncio.shield(task)
    return store.get_request(pedido_id)


async def _body(request: Request) -> dict:
    """The JSON object of the body, or an empty one when there is none."""
    try:
        body = await request.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _existing(pedido_id: str) -> dict:
    found = store.get_request(pedido_id)
    if found is None:
        raise HTTPException(404, "Pedido não encontrado.")
    return found


def _filled(value: object) -> bool:
    """A non-blank string that can be stored: a lone surrogate cannot."""
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        value.encode()
    except UnicodeEncodeError:
        return False
    return True


@app.post("/pedidos", status_code=201)
async def open_request(request: Request) -> dict:
    texto = (await _body(request)).get("texto")
    if not _filled(texto):
        raise HTTPException(422, 'Envie um JSON com o campo "texto" preenchido.')
    pedido_id = str(uuid.uuid4())
    store.create_request(pedido_id)
    return await _run(request, pedido_id, types.Part(text=texto), new=True)


@app.post("/pedidos/{pedido_id}/respostas")
async def answer_pending(pedido_id: str, request: Request) -> dict:
    body = await _body(request)
    pending = _existing(pedido_id)["pendencia"]
    pendencia_id, resposta = body.get("pendencia_id"), body.get("resposta")
    if not isinstance(pendencia_id, str):
        raise HTTPException(422, 'Envie um JSON com os campos "pendencia_id" e "resposta".')
    conflict = HTTPException(409, "Não existe pendência com esse id neste pedido.")
    if pending is None or pending["id"] != pendencia_id:
        raise conflict
    resposta = resposta if isinstance(resposta, dict) else {}
    if pending["tipo"] == "aprovacao":
        if not isinstance(resposta.get("aprovado"), bool):
            raise HTTPException(
                422, 'A resposta deve ser {"aprovado": true} ou {"aprovado": false}.'
            )
        answer = {"aprovado": resposta["aprovado"]}
    else:
        if not _filled(resposta.get("texto")):
            raise HTTPException(422, 'A resposta deve trazer o campo "texto" preenchido.')
        answer = {"texto": resposta["texto"]}
    if not store.claim_pending(pedido_id, pendencia_id):
        raise conflict
    return await _run(request, pedido_id, create_request_input_response(pendencia_id, answer))


@app.get("/pedidos/{pedido_id}")
async def read_request(pedido_id: str) -> dict:
    return _existing(pedido_id)


@app.get("/pedidos/{pedido_id}/trilha")
async def read_trail(pedido_id: str) -> list[dict]:
    _existing(pedido_id)
    return store.get_trail(pedido_id)


def main() -> None:
    uvicorn.run(
        app,
        host=config.API_HOST,
        port=config.API_PORT,
        timeout_graceful_shutdown=config.SHUTDOWN_GRACE_S,
    )
