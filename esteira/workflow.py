"""The access pipeline as an ADK workflow graph.

The request id (pedido_id) is the ADK session id.
"""

import logging
from typing import Any

from google.adk.agents.context import Context
from google.adk.apps import App
from google.adk.events import RequestInput
from google.adk.events.event import Event
from google.adk.workflow import START, JoinNode, Workflow, node
from google.genai import types

from esteira import config, store
from esteira.agent import build_agent
from esteira.audit import AuditPlugin
from esteira.models import Access, ExtractedRequest, Sistema
from esteira.policy import plan_accesses
from esteira.systems import Limit, Outcome, grant, revoke_all
from esteira.validation import question_for, validate_request

logger = logging.getLogger(__name__)

APP_NAME = "esteira"
# Output of the finish node: only a run in which every branch ended yields it.
FINISHED = {"concluido": True}

# Node name suffix of each system.
_SYSTEMS: dict[str, Sistema] = {"email": "email", "github": "github", "chat": "chat", "cloud": "nuvem"}


def is_finished(event: Event) -> bool:
    return event.output == FINISHED


@node
async def compose(ctx: Context, node_input: Any) -> str:
    """Keep HR's text and answers in the state and build the agent's input."""
    rounds = ctx.state.get("rodadas", [])
    if isinstance(node_input, types.Content):
        ctx.state["texto"] = "".join(part.text or "" for part in node_input.parts)
    else:
        answer = {"pergunta": ctx.state["pergunta"], "resposta": node_input["texto"]}
        rounds = [*rounds, answer]
        ctx.state["rodadas"] = rounds
    lines = [ctx.state["texto"]]
    for item in rounds:
        lines += [f"Pergunta: {item['pergunta']}", f"Resposta: {item['resposta']}"]
    return "\n".join(lines)


@node
async def validate(ctx: Context, node_input: Any) -> Event:
    extracted = ExtractedRequest(**node_input)
    answers = [item["resposta"] for item in ctx.state.get("rodadas", [])]
    result = await validate_request(extracted, ctx.state["texto"], answers)
    if isinstance(result, list):
        misread = {
            "extraido": extracted.model_dump(),
            "problemas": [problem.model_dump() for problem in result],
        }
        store.add_trail(ctx.session.id, "extracao_incompleta", misread)
        question = question_for(result, extracted.pessoa)
        ctx.state["pergunta"] = question
        return Event(output=question, route="incompleto")
    pedido = result.model_dump()
    store.set_structured(ctx.session.id, pedido)
    store.add_trail(ctx.session.id, "pedido_estruturado", pedido)
    ctx.state["pedido"] = pedido
    return Event(output=pedido, route=result.tipo)


@node
async def ask_hr(node_input: str):
    yield RequestInput(message=node_input, payload={"tipo": "dado_faltante", "mensagem": node_input})


@node
async def plan(ctx: Context) -> dict:
    pedido = ctx.state["pedido"]
    accesses = plan_accesses(pedido["time"], pedido["nivel"]).model_dump()
    store.add_trail(ctx.session.id, "acessos_planejados", accesses)
    ctx.state["plano"] = accesses
    return accesses


@node
async def approval(ctx: Context):
    sensitive = ctx.state["plano"]["sensiveis"]
    if not sensitive:
        yield Event(output={"aprovado": False})
        return
    pedido = ctx.state["pedido"]
    listed = ", ".join(f"{a['recurso']} ({a['sistema']})" for a in sensitive)
    message = f"{pedido['gestor']['nome']}, aprova os acessos sensíveis de {pedido['pessoa']}: {listed}?"
    yield RequestInput(
        message=message,
        payload={
            "tipo": "aprovacao",
            "mensagem": message,
            "gestor": pedido["gestor"],
            "acessos": sensitive,
        },
    )


def _fail(pedido_id: str, access: Access, erro: str, failures: list[dict]) -> None:
    failures.append(access.model_dump() | {"erro": erro})
    try:
        store.add_failure(pedido_id, access, erro)
    except Exception:
        logger.exception("Falha ao registrar a falha de %s", access)


def _record(pedido_id: str, kind: str, outcome: Outcome, failures: list[dict]) -> None:
    try:
        if outcome.status == "feito":
            store.add_access(pedido_id, kind, outcome.access)
        elif outcome.status == "falhou":
            _fail(pedido_id, outcome.access, outcome.erro, failures)
    except Exception as exc:
        _fail(pedido_id, outcome.access, f"erro ao registrar: {exc}", failures)


# Provisioning nodes never raise: an exception would cancel the sibling branches,
# possibly in the middle of a write.


def _grant_node(name: str, sistema: Sistema, sensitive: bool):
    async def provision(ctx: Context, node_input: Any) -> dict:
        pedido_id, failures = ctx.session.id, []
        try:
            accesses = ctx.state["plano"]["sensiveis" if sensitive else "comuns"]
            # A sensitive node receives the manager's response: only an exact True approves.
            if sensitive and node_input.get("aprovado") is not True:
                accesses = []
            email = ctx.state["pedido"]["email"]
            limit = Limit(max_attempts=config.ADMISSION_MAX_ATTEMPTS)
            for access in (Access(**a) for a in accesses if a["sistema"] == sistema):
                try:
                    outcome = await grant(pedido_id, email, access, limit)
                except Exception as exc:
                    _fail(pedido_id, access, f"{type(exc).__name__}: {exc}", failures)
                else:
                    _record(pedido_id, "criado", outcome, failures)
        except Exception as exc:
            access = Access(sistema=sistema, recurso="*")
            _fail(pedido_id, access, f"{type(exc).__name__}: {exc}", failures)
        return {"falhas": failures}

    return node(provision, name=name)


def _revoke_node(name: str, sistema: Sistema):
    async def revoke(ctx: Context) -> dict:
        pedido_id, failures = ctx.session.id, []
        try:
            # No limit: a leftover is a former employee with access, so it insists until done.
            for outcome in await revoke_all(pedido_id, ctx.state["pedido"]["email"], sistema, Limit()):
                _record(pedido_id, "revogado", outcome, failures)
        except Exception as exc:
            access = Access(sistema=sistema, recurso="*")
            _fail(pedido_id, access, f"{type(exc).__name__}: {exc}", failures)
        return {"falhas": failures}

    return node(revoke, name=name)


@node
async def finish(ctx: Context, node_input: dict) -> dict:
    pedido_id = ctx.session.id
    failures = [failure for branch in node_input.values() for failure in branch["falhas"]]
    if failures and not store.has_failure(pedido_id):
        # No branch managed to store its failure: try again, so it cannot pass as concluded.
        for failure in failures:
            store.add_failure(pedido_id, Access(**failure), failure["erro"])
    summary = {
        "com_falhas": store.has_failure(pedido_id),
        "falhas": failures,
        "acessos": store.get_request(pedido_id)["acessos"],
    }
    store.add_trail(pedido_id, "conclusao", summary)
    return FINISHED


def _build_workflow() -> Workflow:
    common = tuple(_grant_node(name, sistema, False) for name, sistema in _SYSTEMS.items())
    # E-mail has no sensitive access.
    sensitive = tuple(
        _grant_node(f"{name}_sensitive", sistema, True)
        for name, sistema in _SYSTEMS.items()
        if sistema != "email"
    )
    revocations = tuple(_revoke_node(f"revoke_{name}", sistema) for name, sistema in _SYSTEMS.items())
    join_admission = JoinNode(name="join_admission")
    join_offboarding = JoinNode(name="join_offboarding")
    routes = {"incompleto": ask_hr, "admissao": plan, "desligamento": revocations}
    return Workflow(
        name=APP_NAME,
        edges=[
            (START, compose, build_agent(), validate),
            (validate, routes),
            (ask_hr, compose),
            (plan, (*common, approval)),
            (approval, sensitive),
            ((*common, *sensitive), join_admission, finish),
            (revocations, join_offboarding, finish),
        ],
    )


def build_app() -> App:
    return App(name=APP_NAME, root_agent=_build_workflow(), plugins=[AuditPlugin()])
