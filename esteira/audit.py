"""Audit trail entries that can be seen from outside the workflow nodes."""

import logging

from google.adk.agents.invocation_context import InvocationContext
from google.adk.events.event import Event
from google.adk.plugins.base_plugin import BasePlugin
from google.genai import types

from esteira import store

logger = logging.getLogger(__name__)

# Name of the function call ADK emits for a RequestInput pause.
_PAUSE_CALL = "adk_request_input"


def pause_of(event: Event) -> tuple[str, dict] | None:
    """Return (id, payload) when the event opens a pause."""
    for call in event.get_function_calls():
        if call.name == _PAUSE_CALL:
            return call.id, call.args["payload"]
    return None


class AuditPlugin(BasePlugin):
    """Records HR's text, questions, answers, the manager's decision and errors.

    It never raises into the run.
    """

    def __init__(self) -> None:
        super().__init__(name="audit")

    async def on_user_message_callback(
        self, *, invocation_context: InvocationContext, user_message: types.Content
    ) -> None:
        try:
            session = invocation_context.session
            pauses = dict(filter(None, map(pause_of, session.events)))
            for part in user_message.parts or []:
                answer = part.function_response
                if answer is None:
                    if part.text:
                        store.add_trail(session.id, "pedido_recebido", {"texto": part.text})
                    continue
                payload, response = pauses.get(answer.id), answer.response or {}
                if payload is None:
                    continue
                if payload["tipo"] == "aprovacao":
                    decision = {
                        "aprovado": response.get("aprovado") is True,
                        "gestor": payload["gestor"],
                        "acessos": payload["acessos"],
                    }
                    store.add_trail(session.id, "decisao_gestor", decision)
                else:
                    reply = {"pergunta": payload["mensagem"], "texto": response.get("texto")}
                    store.add_trail(session.id, "resposta_rh", reply)
        except Exception:
            logger.exception("Falha ao registrar a mensagem na trilha")

    async def on_event_callback(
        self, *, invocation_context: InvocationContext, event: Event
    ) -> None:
        try:
            pedido_id = invocation_context.session.id
            if pause := pause_of(event):
                payload = dict(pause[1])
                approval = payload.pop("tipo") == "aprovacao"
                etapa = "aprovacao_solicitada" if approval else "pergunta_rh"
                store.add_trail(pedido_id, etapa, payload)
            if event.error_code:
                # The node may still be retried and recover.
                failure = {
                    "no": event.node_info.path,
                    "codigo": event.error_code,
                    "erro": event.error_message,
                }
                store.add_trail(pedido_id, "tentativa_com_erro", failure)
        except Exception:
            logger.exception("Falha ao registrar o evento na trilha")

    async def on_run_error_callback(
        self, *, invocation_context: InvocationContext, error: Exception
    ) -> None:
        try:
            detail = {"erro": f"{type(error).__name__}: {error}"}
            store.add_trail(invocation_context.session.id, "erro", detail)
        except Exception:
            logger.exception("Falha ao registrar o erro na trilha")
