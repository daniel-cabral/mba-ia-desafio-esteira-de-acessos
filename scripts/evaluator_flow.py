"""Live acceptance run: the challenge's evaluator flow against Gemini and the Nimbus services.

    uv run python scripts/evaluator_flow.py               # steps 1 to 11 of the statement
    uv run python scripts/evaluator_flow.py --variacoes   # six reworded admissions

Starts and stops the two Nimbus services and the API, so ports 8000, 8100 and 8765 must be
free. Needs GEMINI_API_KEY in .env. Prints one line per check and exits 1 on the first failure.
Service output and the failure dump go to var/.
"""

import argparse
import json
import os
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
VAR = ROOT / "var"
DIRECTORY_LOG = VAR / "diretorio-consultas.log"
CONTRACT_FIELDS = {"pedido_id", "situacao", "pendencia", "pedido", "acessos"}
SERVICES = {"nimbus-sistemas": 8100, "nimbus-diretorio": 8765, "esteira-api": 8000}
ENV = os.environ | {"PYTHONUTF8": "1", "PYTHONUNBUFFERED": "1"}

processes: dict[str, subprocess.Popen] = {}
api = httpx.Client(base_url="http://127.0.0.1:8000", timeout=600)
nimbus = httpx.Client(base_url="http://127.0.0.1:8100", timeout=30)
last_request: str | None = None


class CheckFailed(Exception):
    pass


def check(label: str, passed: bool, detail: object = None) -> None:
    print(f"  {'ok    ' if passed else 'FALHOU'} {label}", flush=True)
    if not passed:
        if detail is not None:
            print(detail if isinstance(detail, str) else json.dumps(detail, ensure_ascii=False, indent=2))
        raise CheckFailed(label)


@contextmanager
def step(title: str) -> Iterator[None]:
    print(f"\n{title}", flush=True)
    started = time.monotonic()
    try:
        yield
    finally:
        print(f"  tempo: {time.monotonic() - started:.1f} s", flush=True)


# Processes


def listening(port: int) -> bool:
    with socket.socket() as sock:
        sock.settimeout(1)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def wait_until(condition, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.2)
    return False


def start(name: str) -> None:
    port = SERVICES[name]
    with (VAR / f"evaluator_flow-{name}.log").open("a", encoding="utf-8") as log:
        processes[name] = subprocess.Popen(
            ["uv", "run", name], cwd=ROOT, env=ENV, stdout=log, stderr=subprocess.STDOUT,
            start_new_session=os.name != "nt",
        )
    wait_until(lambda: listening(port) or processes[name].poll() is not None, 90)
    check(
        f"{name} no ar na porta {port}",
        processes[name].poll() is None and listening(port),
        f"ver var/evaluator_flow-{name}.log",
    )


def stop(name: str) -> None:
    """Kill the whole tree: `uv run` leaves its child alive otherwise."""
    process = processes.pop(name)
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(process.pid)], capture_output=True, check=False)
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    process.wait(timeout=30)


# Calls


def request_object(response: httpx.Response) -> dict:
    """The body of a successful answer of the three request routes."""
    body = response.json()
    check("a resposta tem exatamente os cinco campos do contrato", set(body) == CONTRACT_FIELDS, body)
    return body


def open_request(texto: str) -> dict:
    global last_request
    print(f"  pedido: {texto}", flush=True)
    response = api.post("/pedidos", json={"texto": texto})
    check("POST /pedidos responde 201", response.status_code == 201, response.text)
    body = request_object(response)
    last_request = body["pedido_id"]
    print(f"  pedido_id: {last_request}", flush=True)
    return body


def post_answer(request: dict, resposta: dict) -> httpx.Response:
    body = {"pendencia_id": request["pendencia"]["id"], "resposta": resposta}
    return api.post(f"/pedidos/{request['pedido_id']}/respostas", json=body)


def answer(request: dict, resposta: dict) -> dict:
    response = post_answer(request, resposta)
    check(
        f"resposta {json.dumps(resposta, ensure_ascii=False)} recebe 200",
        response.status_code == 200,
        response.text,
    )
    return request_object(response)


def get_request(pedido_id: str) -> dict:
    return request_object(api.get(f"/pedidos/{pedido_id}").raise_for_status())


def check_concluded(request: dict) -> None:
    check(
        "pedido concluído sem pendência",
        request["situacao"] == "concluido" and request["pendencia"] is None,
        request,
    )


def check_pending(request: dict, tipo: str) -> None:
    pending = request["pendencia"] or {}
    check(
        f"aguardando_resposta com pendência do tipo {tipo}",
        request["situacao"] == "aguardando_resposta" and pending.get("tipo") == tipo,
        request,
    )


def state(email: str) -> dict:
    return nimbus.get("/admin/estado", params={"email": email}).raise_for_status().json()


def has_nothing(email: str) -> bool:
    found = state(email)
    return not (found["email"] or found["times_github"] or found["canais"] or found["papeis_nuvem"])


def registry() -> list[dict]:
    return nimbus.get("/admin/registro").raise_for_status().json()


def reset() -> None:
    nimbus.post("/admin/reset").raise_for_status()


def set_failures(config: dict) -> None:
    nimbus.post("/admin/falhas", json=config).raise_for_status()


def check_failures_consumed() -> None:
    current = nimbus.get("/admin/falhas").raise_for_status().json()
    check("as falhas ligadas foram todas consumidas", all(f["modo"] == "nenhum" for f in current.values()), current)


def verify(email: str, *args: str) -> None:
    command = ["uv", "run", "nimbus-verificar", "--pessoa", email, *args]
    result = subprocess.run(command, cwd=ROOT, env=ENV, capture_output=True, encoding="utf-8", check=False)
    check(
        f"nimbus-verificar {email} {' '.join(args)} sai com 0",
        result.returncode == 0,
        result.stdout + result.stderr,
    )


def profile(time_id: str, cargo: str, nivel: str) -> list[str]:
    return ["--time", time_id, "--cargo", cargo, "--nivel", nivel]


def overlapping(calls: list[dict]) -> bool:
    """Whether accesses were created in two different systems at the same time."""
    calls = [c for c in calls if c["efeito"] == "criado"]
    return any(
        a["sistema"] != b["sistema"] and a["inicio"] < b["fim"] and b["inicio"] < a["fim"]
        for i, a in enumerate(calls)
        for b in calls[i + 1 :]
    )


def resource_of(call: dict) -> str:
    """The resource of a registry entry that created an access."""
    if call["sistema"] == "email":
        return "conta"
    first, _, second = call["alvo"].partition(":")
    return second if call["sistema"] == "nuvem" else first


def missing_from_trail(created: list[dict], trail_calls: list[dict]) -> list[dict]:
    """Registry entries that created an access and have no matching creation in the trail."""
    recorded = {
        (c["sistema"], c["recurso"])
        for c in trail_calls
        if c["operacao"] == "criar" and c["resultado"] == "criado"
    }
    return [c for c in created if (c["sistema"], resource_of(c)) not in recorded]


# The evaluator flow


def evaluator_flow() -> None:
    log_size = DIRECTORY_LOG.stat().st_size if DIRECTORY_LOG.exists() else 0

    with step("Passo 1: estado inicial"):
        reset()
        verify("marcos.vieira@nimbus.dev", *profile("pagamentos", "engenheiro-de-software", "senior"))

    with step("Passo 2: admissão completa (Carla)"):
        request = open_request(
            "Admissão da Carla Mendes, engenheira de software plena no time de Risco, início em 10/03."
        )
        check_concluded(request)
        expected = {
            "tipo": "admissao",
            "pessoa": "Carla Mendes",
            "time": "risco",
            "cargo": "engenheiro-de-software",
            "nivel": "pleno",
        }
        check("o pedido estruturado é o do exemplo do enunciado", request["pedido"] == expected, request["pedido"])
        check("acessos.criados não está vazio", bool(request["acessos"]["criados"]), request["acessos"])
        verify("carla.mendes@nimbus.dev", *profile("risco", "engenheiro-de-software", "pleno"))
        calls = [c for c in registry() if "carla.mendes@nimbus.dev" in c["alvo"]]
        check("criações em sistemas diferentes com intervalos sobrepostos", overlapping(calls), calls)

    with step("Passo 3: pedido sem time (Rodrigo)"):
        request = open_request("Admissão do Rodrigo Salles como analista de produto pleno, começa semana que vem.")
        check_pending(request, "dado_faltante")
        check("Rodrigo sem nenhum acesso", has_nothing("rodrigo.salles@nimbus.dev"))

    with step("Passo 4: time inexistente e depois o time certo"):
        request = answer(request, {"texto": "É do time Jurídico"})
        check_pending(request, "dado_faltante")
        check("nada foi criado", has_nothing("rodrigo.salles@nimbus.dev"))
        request = answer(request, {"texto": "É do time de Dados"})
        check_concluded(request)
        verify("rodrigo.salles@nimbus.dev", *profile("dados", "analista-de-produto", "pleno"))

    with step("Passo 5: acesso sensível aguarda o gestor (Beatriz)"):
        beatriz = "beatriz.nunes@nimbus.dev"
        request = open_request(
            "Admissão da Beatriz Nunes, engenheira de software sênior no time de Plataforma, entra dia 01/04."
        )
        check_pending(request, "aprovacao")
        check(
            "a pendência identifica Sofia Arantes",
            "Sofia Arantes" in json.dumps(request["pendencia"], ensure_ascii=False),
            request["pendencia"],
        )
        verify(beatriz, *profile("plataforma", "engenheiro-de-software", "senior"), "--sem-sensiveis")
        found = state(beatriz)
        check("infraestrutura no GitHub ainda não existe", "infraestrutura" not in found["times_github"], found)
        check(
            "deploy-producao na nuvem ainda não existe",
            all(p["papel"] != "deploy-producao" for p in found["papeis_nuvem"]),
            found,
        )

    with step("Passo 6: gestor recusa"):
        request = answer(request, {"aprovado": False})
        check_concluded(request)
        verify(beatriz, *profile("plataforma", "engenheiro-de-software", "senior"), "--sem-sensiveis")

    with step("Passo 7: pendência sobrevive ao reinício (Tiago)"):
        request = open_request("Admissão do Tiago Prado, engenheiro de software sênior no time de Plataforma.")
        check_pending(request, "aprovacao")
        tiago_id = request["pedido_id"]
        stop("esteira-api")
        check("API parada, porta 8000 recusa conexões", wait_until(lambda: not listening(8000), 15))
        start("esteira-api")
        after = get_request(tiago_id)
        check("a mesma pendência continua depois do reinício", after["pendencia"] == request["pendencia"], after)
        verify("tiago.prado@nimbus.dev", *profile("plataforma", "engenheiro-de-software", "senior"), "--sem-sensiveis")
        approved = answer(after, {"aprovado": True})
        check_concluded(approved)
        verify("tiago.prado@nimbus.dev", *profile("plataforma", "engenheiro-de-software", "senior"))
        snapshot = lambda: (
            get_request(tiago_id),
            api.get(f"/pedidos/{tiago_id}/trilha").raise_for_status().json(),
            state("tiago.prado@nimbus.dev"),
            registry(),
        )
        before = snapshot()
        repeated = post_answer(after, {"aprovado": True})
        check("a mesma resposta de novo recebe 409", repeated.status_code == 409, repeated.text)
        check("nada mudou (pedido, trilha, estado e registro)", snapshot() == before)

    with step("Passo 8: falhas no chat e na nuvem (Renata)"):
        renata = "renata.duarte@nimbus.dev"
        set_failures(
            {"chat": {"modo": "indisponivel", "vezes": 3}, "nuvem": {"modo": "grava_e_falha", "vezes": 1}}
        )
        request = open_request("Admissão da Renata Duarte, analista de produto júnior no time de Pagamentos.")
        check_concluded(request)
        check_failures_consumed()
        verify(renata, *profile("pagamentos", "analista-de-produto", "junior"))
        found = state(renata)
        check(
            "um registro por canal",
            bool(found["canais"]) and all(c["registros"] == 1 for c in found["canais"]),
            found,
        )
        check(
            "uma atribuição por papel",
            bool(found["papeis_nuvem"]) and all(p["atribuicoes"] == 1 for p in found["papeis_nuvem"]),
            found,
        )
        duplicated = [c for c in registry() if c["efeito"] == "duplicado"]
        check("nenhuma chamada do registro com efeito duplicado", not duplicated, duplicated)

    with step("Passo 9: desligamento (Marcos)"):
        set_failures({"chat": {"modo": "nenhum"}, "nuvem": {"modo": "nenhum"}})
        priscila = state("priscila.alencar@nimbus.dev")
        request = open_request("Desligamento do Marcos Vieira, último dia 30/04.")
        check_concluded(request)
        verify("marcos.vieira@nimbus.dev", "--desligado")
        after = state("priscila.alencar@nimbus.dev")
        check("acessos da Priscila intactos", after == priscila and after["email"], {"antes": priscila, "depois": after})

    with step("Passo 10: desligamento com o e-mail fora do ar (Priscila)"):
        set_failures({"email": {"modo": "indisponivel", "vezes": 2}})
        request = open_request("Desligamento da Priscila Alencar.")
        check_concluded(request)
        check_failures_consumed()
        verify("priscila.alencar@nimbus.dev", "--desligado")

    with step("Passo 11: trilha do Tiago e consultas ao diretório"):
        response = api.get(f"/pedidos/{tiago_id}/trilha")
        check("GET /pedidos/{id}/trilha responde 200", response.status_code == 200, response.text)
        trail = response.json()
        stages = {}
        for item in trail:
            stages.setdefault(item["etapa"], []).append(item["detalhe"])
        expected = {
            "tipo": "admissao",
            "pessoa": "Tiago Prado",
            "time": "plataforma",
            "cargo": "engenheiro-de-software",
            "nivel": "senior",
        }
        check(
            "a trilha traz o pedido estruturado com os cinco campos",
            any(expected.items() <= d.items() for d in stages.get("pedido_estruturado", [])),
            trail,
        )
        check(
            "a trilha traz a decisão do gestor",
            any(d["aprovado"] is True for d in stages.get("decisao_gestor", [])),
            trail,
        )
        calls = stages.get("chamada_sistema", [])
        check(
            "a trilha traz chamadas aos quatro sistemas",
            {c["sistema"] for c in calls} == {"email", "github", "chat", "nuvem"},
            trail,
        )
        check("toda chamada da trilha tem resultado", all(c.get("resultado") for c in calls), calls)
        created = [c for c in registry() if c["efeito"] == "criado" and "tiago.prado@nimbus.dev" in c["alvo"]]
        missing = missing_from_trail(created, calls)
        check(
            "cada criação do registro está na trilha com resultado criado",
            bool(created) and not missing,
            {"sem_entrada_na_trilha": missing, "trilha": calls},
        )
        size = DIRECTORY_LOG.stat().st_size if DIRECTORY_LOG.exists() else 0
        check(f"var/diretorio-consultas.log cresceu ({log_size} -> {size} bytes)", size > log_size)


# Reworded admissions: (kind of rewording, text, e-mail, profile or None when only a question is right)

VARIATIONS = [
    (
        "ordem diferente",
        "Começa dia 15/05 a Larissa Monteiro, vai ser analista de produto pleno no time de Pagamentos (admissão).",
        "larissa.monteiro@nimbus.dev",
        ("pagamentos", "analista-de-produto", "pleno"),
    ),
    (
        "tom informal",
        (
            "oi! a gente contratou o Bruno Teixeira, ele vai entrar no time de Risco como engenheiro de dados júnior, "
            "consegue liberar os acessos dele?"
        ),
        "bruno.teixeira@nimbus.dev",
        ("risco", "engenheiro-de-dados", "junior"),
    ),
    (
        "abreviações",
        "Adm. Felipe Andrade, eng. de software sr, time Plataforma.",
        "felipe.andrade@nimbus.dev",
        ("plataforma", "engenheiro-de-software", "senior"),
    ),
    (
        "tudo em minúsculas",
        "admissão da juliana castro, engenheira de dados pleno no time de dados",
        "juliana.castro@nimbus.dev",
        ("dados", "engenheiro-de-dados", "pleno"),
    ),
    (
        "time primeiro",
        "Time de Risco: admissão de Diego Ramos, analista de produto sênior.",
        "diego.ramos@nimbus.dev",
        ("risco", "analista-de-produto", "senior"),
    ),
    (
        "sem o nível",
        "Admissão da Camila Rocha, engenheira de software no time de Plataforma.",
        "camila.rocha@nimbus.dev",
        None,
    ),
]


def variations() -> None:
    """Each one must end with the right accesses or a pending question, never a wrong access."""
    for kind, texto, email, expected in VARIATIONS:
        with step(f"Variação: {kind}"):
            reset()
            request = open_request(texto)
            pending = request["pendencia"] or {}
            print(f"  resultado: {request['situacao']} {pending.get('tipo', '')} {pending.get('mensagem', '')}", flush=True)
            written = [c for c in registry() if c["efeito"] in ("criado", "duplicado", "removido")]
            if pending.get("tipo") == "dado_faltante":
                check_pending(request, "dado_faltante")
                check("pergunta ao RH sem nenhum acesso criado ou removido", not written, written)
                continue
            check("o texto traz o nível, então pode seguir sem perguntar o dado", expected is not None, request)
            strangers = [c for c in written if email not in c["alvo"]]
            check("nenhuma escrita para outra pessoa", not strangers, strangers)
            if pending.get("tipo") == "aprovacao":
                check_pending(request, "aprovacao")
                verify(email, *profile(*expected), "--sem-sensiveis")
            else:
                check_concluded(request)
                verify(email, *profile(*expected))


def dump_failure() -> None:
    """The registry lives in the systems process: save it before stopping."""
    try:
        data = {"registro": registry()}
        if last_request:
            data["pedido"] = api.get(f"/pedidos/{last_request}").json()
            data["trilha"] = api.get(f"/pedidos/{last_request}/trilha").json()
        path = VAR / "evaluator_flow-falha.json"
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"Registro e trilha salvos em {path}")
    except (httpx.HTTPError, ValueError, OSError) as exc:
        print(f"Não foi possível salvar o registro e a trilha: {exc}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Fluxo do avaliador contra o Gemini e os serviços da Nimbus.")
    parser.add_argument("--variacoes", action="store_true", help="roda só os seis pedidos reescritos")
    args = parser.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")

    busy = [port for port in SERVICES.values() if listening(port)]
    if busy:
        print(f"FALHOU portas em uso: {busy}. Pare o que estiver nelas e rode de novo.")
        return 1

    VAR.mkdir(exist_ok=True)
    started = time.monotonic()
    code = 1
    try:
        with step("Subindo os serviços"):
            for name in SERVICES:
                (VAR / f"evaluator_flow-{name}.log").unlink(missing_ok=True)
                start(name)
        variations() if args.variacoes else evaluator_flow()
        code = 0
    except CheckFailed:
        dump_failure()
    except Exception as exc:
        print(f"  FALHOU erro inesperado: {type(exc).__name__}: {exc}")
        dump_failure()
    finally:
        for name in list(processes):
            stop(name)
        busy = [port for port in SERVICES.values() if not wait_until(lambda: not listening(port), 15)]
        if busy:
            print(f"Portas ainda em uso: {busy}")
    print(f"\nResultado: {'TODAS AS VERIFICAÇÕES PASSARAM' if code == 0 else 'FALHOU'}")
    print(f"Tempo total: {time.monotonic() - started:.1f} s")
    return code


if __name__ == "__main__":
    sys.exit(main())
