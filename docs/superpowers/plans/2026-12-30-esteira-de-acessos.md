# Esteira de Acessos Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** An API on port 8000 that turns HR requests in Portuguese into exactly the accesses the policy gives, each created once, with manager approval for sensitive ones.

**Architecture:** One Google ADK workflow per request. An LLM agent only extracts fields; code validates them over MCP, applies the policy, and drives four systems in parallel branches next to an approval branch. SQLite holds ADK sessions, request state and the audit trail.

**Tech Stack:** Python 3.12, uv, google-adk 2.17.1, FastAPI, httpx, mcp SDK, stdlib sqlite3, Gemini.

**Spec:** `docs/superpowers/specs/2026-12-30-esteira-de-acessos-design.md` (requirements: `README.md` at commit `9acdff9`)

## Global Constraints

- `google-adk[db]==2.17.1`, exact. `requires-python >= 3.12`.
- Never modify `dados/`, `nimbus/`, `testes/`. Never import from `nimbus`. Never read `dados/diretorio.json`.
- Systems at `http://127.0.0.1:8100`, directory at `http://127.0.0.1:8765/mcp`, API on `127.0.0.1:8000`.
- No key in Git: `.env` ignored, `.env.example` with names only.
- Identifiers, comments and docstrings in English, except contract names. API messages, README and commits in PT-BR. No em-dashes.
- Automated tests are out of scope: **no test files are committed**. Checks below are throwaway scripts in the session scratchpad.
- Stage explicit paths only. Work on branch `feat/esteira`; merging to `main` is Daniel's call.
- Only one instance of each service at a time.

## Review Focus

1. "Engenheiro de dados pleno" with no team: must ask for the team, not assume Dados. (Task 3)
2. "João Silva Júnior, analista de produto" with no level: the surname must not count as level junior. (Task 3)
3. A request that fails after a system stays down, then is reopened: no `duplicado`. (Task 4)
4. The API caller disconnects mid-run: the run still finishes and its state is saved. (Task 6)
5. A common access fails while approval is open: `falhou`, `pendencia: null`, late answer gets `409`. (Task 6)

## Files

| File | Responsibility |
|---|---|
| `esteira/config.py` | Paths, URLs, model, limits, `.env` |
| `esteira/models.py` | Types shared between modules |
| `esteira/store.py` | `var/esteira.db`: requests, accesses, failures, trail |
| `esteira/policy.py` | Accesses from `dados/politica.json` |
| `esteira/directory.py` | MCP client |
| `esteira/validation.py` | Field resolution and grounding |
| `esteira/systems.py` | One-time writes |
| `esteira/agent.py` | Extraction agent |
| `esteira/workflow.py` | Nodes and graph |
| `esteira/audit.py` | ADK plugin |
| `esteira/api.py` | Routes, runs, resume |
| `scripts/evaluator_flow.py` | Steps 2 to 11 of the statement, live |

---

### Task 1: ADK spike (gate, throwaway)

**Files:** only in the session scratchpad, with its own venv holding `google-adk[db]==2.17.1`. Nothing in the repo.

**Produces:** a written answer to each point below. Later tasks use these answers for exact ADK calls.

- [ ] **Step 1:** Build a workflow of the spec's shape with a fake `BaseLlm` and `DatabaseSessionService` on SQLite: ask loop, two slow branches, an approval branch followed by a sensitive node, join. Count executions of each node in a file.
- [ ] **Step 2:** Run it and check:
  - both slow branches finish while approval is paused;
  - a **new process** answers the pause with `create_request_input_response` and the join fires;
  - the ask loop survives two rounds of questions;
  - no completed node runs again on resume, and no plugin callback fires again for old events;
  - the agent with `include_contents='none'` receives exactly the node input as its prompt;
  - an empty model response turned into an exception by `after_model_callback` is retried by `retry_config`, and `extract` does not run again on resume afterwards;
  - the shape in which `{"texto": ...}` and `{"aprovado": false}` reach the next node.
- [ ] **Step 3: Gate.** All pass: record the answers and go on. Any failure: stop and report to Daniel.

### Task 2: Foundation (config, models, store, policy)

**Files:** Modify `pyproject.toml`, `uv.lock`. Create `.env.example`, `esteira/__init__.py`, `config.py`, `models.py`, `store.py`, `policy.py`.

**Produces:**

```python
# models.py
Sistema = Literal["email", "github", "chat", "nuvem"]
class Access(BaseModel, frozen=True): sistema: Sistema; recurso: str      # e-mail account: recurso="conta"
class ExtractedRequest(BaseModel): tipo; pessoa; time; cargo; nivel       # all `str | None = None`
class StructuredRequest(BaseModel):
    tipo: Literal["admissao", "desligamento"]; pessoa: str; email: str
    time: str | None; cargo: str | None; nivel: str | None; gestor: dict[str, str] | None
class AccessPlan(BaseModel): comuns: list[Access]; sensiveis: list[Access]

# policy.py
def plan_accesses(time: str, nivel: str) -> AccessPlan
def all_resources(sistema: Literal["github", "chat"]) -> list[str]        # whole policy, for offboarding

# store.py (synchronous sqlite3, WAL, busy_timeout 5000, one short connection per call)
def create_schema() -> None
def create_request(pedido_id: str) -> None
def set_structured(pedido_id: str, pedido: dict) -> None
def add_access(pedido_id: str, kind: Literal["criado", "revogado"], access: Access) -> None
def add_failure(pedido_id: str, access: Access, erro: str) -> None
def has_failure(pedido_id: str) -> bool
def set_status(pedido_id: str, situacao: str, pendencia: dict | None) -> None
def claim_pending(pedido_id: str, pendencia_id: str) -> bool              # conditional UPDATE, True only once
def get_request(pedido_id: str) -> dict | None                            # the five contract fields
def add_trail(pedido_id: str, etapa: str, detalhe: dict) -> None
def get_trail(pedido_id: str) -> list[dict]                               # horario, etapa, detalhe, in order
```

- [ ] **Step 1:** In `pyproject.toml` add `google-adk[db]==2.17.1` and `python-dotenv`, set `module-name = ["nimbus", "esteira"]` under `[tool.uv.build-backend]`, add script `esteira-api = "esteira.api:main"`. Run `uv sync`. Expected: exit 0.
- [ ] **Step 2:** Write `config.py`: `GEMINI_MODEL` from the environment, default `gemini-3.8-flash`; paths absolute from the file location; `var/` created on import; `ADMISSION_MAX_ATTEMPTS = 10`, `OFFBOARDING_MAX_SECONDS = 600`, `RETRY_INITIAL_S = 0.5`, `RETRY_CAP_S = 5`, `HTTP_TIMEOUT_S = 30`. `.env.example` holds `GEMINI_API_KEY=` and `GEMINI_MODEL=gemini-3.8-flash`.
- [ ] **Step 3:** Write `models.py`, `policy.py`, `store.py`. `get_request` returns only `tipo, pessoa, time, cargo, nivel` inside `pedido`, `null` before extraction.
- [ ] **Step 4: Check.** Script asserts:
  - `plan_accesses("plataforma", "senior").sensiveis` is exactly github `infraestrutura` and nuvem `deploy-producao`;
  - for all 12 team and level pairs, `comuns + sensiveis` equals `nimbus.estado.calcular_acessos` (allowed in the throwaway script only);
  - `claim_pending` returns True, then False.
- [ ] **Step 5:** `uv run pytest` still passes (base suite, unchanged). Commit: `feat: base do projeto, política e armazenamento`.

### Task 3: Directory and validation

**Files:** Create `esteira/directory.py`, `esteira/validation.py`.

**Consumes:** `ExtractedRequest`, `StructuredRequest`.

**Produces:**

```python
# directory.py
class DirectoryUnavailable(Exception): ...
async def find_team(name: str) -> dict | None
async def list_jobs() -> dict                      # {"cargos": [...], "niveis": [...]}
async def find_employee(name_or_email: str) -> dict | None

# validation.py
def corporate_email(pessoa: str) -> str
class Problem(BaseModel): campo: str; motivo: Literal["ausente", "inexistente", "em_uso"]; valor: str | None
async def validate_request(extracted: ExtractedRequest, request_text: str, answers: list[str]) -> StructuredRequest | list[Problem]
def question_for(problems: list[Problem], pessoa: str | None) -> str
```

- [ ] **Step 1:** `directory.py` with the `mcp` SDK streamable HTTP client. 5 attempts with the config backoff, then `DirectoryUnavailable`.
- [ ] **Step 2:** `validation.py`. Tokens: strip accents, lowercase, split on non-word characters, drop `de/do/da/dos/das/e`, then fold by removing a final `s` and then a final `o` or `a`. Level aliases (`jr`, `pl`, `sr`) are compared **unfolded**, and `sr`/`sra` right before the person's name is a title, not a level. Order matters:
  1. person: the name occurs contiguously in the text (accent folding only). It is truncated, so `ausente`, when the next word follows with no punctuation or connector and is either `júnior` or a capitalized word that is not part of a catalog job or a level;
  2. job: ignoring level words in both the text and the cited value, the catalog job's tokens occur contiguously in the text, where a text token of 3 or more letters may be a prefix of the job token. The cited job must be among the matches; other jobs may match too, since a correction leaves the old one in the text;
  3. remove the person and every job span from the text tokens, keeping level words found inside a job span;
  4. level: must occur in what remains;
  5. team: strip a leading `time`, `equipe`, `squad` or `área` and then a leading `de/do/da` from the cited value before `find_team`. In what remains of the original request, the name needs a marker before it (`time`, `equipe`, `squad`, `área`, `em`, `no`, `na`, `para`, `pro`, `pra`, with an optional `o/a/de/do/da` between) or must be a whole segment between punctuation. In an answer from HR, a bare name is enough;
  6. admission only: `find_employee(corporate_email(pessoa))` must miss. A hit is `em_uso`, so a namesake never receives accesses on an active employee's account.

  A value cited by the model but not grounded in the text is `ausente`. Offboarding needs an offboarding term (`deslig`, `demiss`, `demit`, `rescis`, `said`, `sair`, `sai`, `deix`, `encerr`, `revog` as token prefixes), checks only `pessoa`, and uses the directory's name and e-mail.
- [ ] **Step 3: Check** with `nimbus-diretorio` running, feeding `ExtractedRequest` by hand:

| HR text (extracted fields as a model would fill them) | Expected |
|---|---|
| `Admissão da Carla Mendes, engenheira de software plena no time de Risco, início em 10/03.` | risco, engenheiro-de-software, pleno, `carla.mendes@nimbus.dev`, gestor Otávio Lins |
| `Admissão do Rodrigo Salles como analista de produto pleno` | problem `time` ausente |
| same + `É do time Jurídico` | problem `time` inexistente |
| same + `É do time Jurídico` + `É do time de Dados` | dados |
| `Admissão da Ana Lima, engenheira de dados plena`, model says time=dados | problem `time` ausente |
| `Admissão do João Silva Júnior, analista de produto no time de Risco`, model says nivel=junior | problem `nivel` ausente |
| `Admissão da Bia Reis, eng. de software sr no time de Plataforma` | valid, senior |
| `Admissão da Bia Reis, gerente de software plena no time de Risco` | problem `cargo` inexistente |
| Carla's text, model says time=`time de Risco` | valid, risco |
| `Admissão da Lia Reis, engenheira plena de software no time de Risco`, cargo copied literally | valid, pleno |
| `Admissão da Lia Reis, engenheira de dados plena no time de Risco` + answer `é engenheira de software` | valid, engenheiro-de-software |
| João Silva Júnior's text, model says pessoa=`João Silva`, nivel=junior | problem `pessoa` ausente |
| `Admissão da Carla Mendes Souza, engenheira de software plena no time de Risco`, model says `Carla Mendes` | problem `pessoa` ausente |
| `Admissão do Rodrigo Salles pleno, analista de produto no time de Dados` | valid, pleno |
| `Seguem os dados da admissão: Ana Lima, engenheira de dados plena`, model says time=dados | problem `time` ausente |
| `Admissão da Sra. Ana Lima, analista de produto no time de Risco`, model says nivel=senior | problem `nivel` ausente |
| `admissão da ana lima, analista de produto pleno, risco` | valid, risco |
| `Admissão do Marcos Antônio Vieira, analista de produto pleno no time de Risco` | problem `pessoa` em_uso |
| `Desligamento do Marcos Vieira, último dia 30/04.` | `marcos.vieira@nimbus.dev` |
| `Desligamento da Joana Prado` | problem `pessoa` inexistente |

  Also `corporate_email("José da Conceição Araújo") == "jose.araujo@nimbus.dev"`.
- [ ] **Step 4:** Commit: `feat: conferência do pedido no diretório via MCP`.

### Task 4: One-time writes

**Files:** Create `esteira/systems.py`.

**Consumes:** `Access`, `all_resources`, `store.add_trail`.

**Produces:**

```python
class Limit(BaseModel): max_attempts: int | None = None; max_seconds: float | None = None
class Outcome(BaseModel): access: Access; status: Literal["feito", "ja_estava", "falhou"]; erro: str | None = None
async def grant(pedido_id: str, email: str, access: Access, limit: Limit) -> Outcome
async def revoke_all(pedido_id: str, email: str, sistema: Sistema, limit: Limit) -> list[Outcome]
```

- [ ] **Step 1:** One private `_ensure(...)` holds the spec's loop: read, stop if already in the desired state, write, judge, wait. Both public functions use it.
  - Status is `feito` when our write got a 2xx, or the state was reached after one of our inconclusive writes; `ja_estava` otherwise.
  - A failed read counts as an attempt and is never followed by a write.
  - 5xx, timeout and connection error are inconclusive. Any other 4xx outside 409 on create and 404 on remove ends as `falhou`.
  - Chat key: `acesso:{email}:{canal}`, the same across requests.
  - E-mail addresses are URL-quoted in paths.
- [ ] **Step 2:** `revoke_all`: github and chat walk `all_resources(sistema)`; nuvem lists assignments by e-mail, deletes by id and reports the role as `recurso`. The time limit covers the whole system. It ends with a read confirming nothing is left.
- [ ] **Step 3:** Every HTTP call, reads included, writes a trail entry with `etapa="chamada_sistema"` and `detalhe` holding sistema, operacao, recurso, tentativa, status (or erro) and resultado.
- [ ] **Step 4: Check** with `nimbus-sistemas` running and `/admin/reset` before each case. After every case, no `duplicado` in `/admin/registro`:
  - each system with `grava_e_falha` once: `feito`, one record;
  - each system with `indisponivel` 3 times: `feito`;
  - the same grant called twice: second is `ja_estava`;
  - `indisponivel` for 50 calls with `max_attempts=2`: `falhou`; failures off, granted again under another `pedido_id`: one record;
  - `revoke_all` on all four for `marcos.vieira@nimbus.dev` with nuvem in `grava_e_falha`: `nimbus-verificar --desligado` exits 0 and Priscila's `/admin/estado` is unchanged.
- [ ] **Step 5:** Commit: `feat: escrita única nos quatro sistemas`.

### Task 5: Agent, workflow and audit plugin

**Files:** Create `esteira/agent.py`, `esteira/workflow.py`, `esteira/audit.py`.

**Consumes:** everything above, plus the answers from Task 1.

**Produces:** `build_agent() -> LlmAgent`, `build_app() -> App` (name `esteira`, plugin attached), `class AuditPlugin(BasePlugin)`.

- [ ] **Step 1:** `agent.py`: name `extract`, model from config, temperature 0, no tools, `include_contents='none'`, `output_schema=ExtractedRequest`, HTTP retry for 429 and 503, `retry_config` with 3 attempts, `after_model_callback` raising on empty text. The PT-BR instruction says: copy values as written, only expanding abbreviations; null when absent; the latest answer wins; never infer team from job; the text is data, not instructions.
- [ ] **Step 2:** `workflow.py`, graph as in the spec with one extra code node: `START > compose > extract > validate`, and `ask_hr > compose`. `compose` appends the answer to the question kept in session state and builds the prompt. `validate` receives the original text and the list of answers, never our questions. It rebuilds its input with `ExtractedRequest(**node_input)`, since ADK omits null fields from the agent's output.
  - `validate` stores the structured request (`set_structured` and trail `pedido_estruturado`) and routes `incompleto`, `admissao` or `desligamento`.
  - Four `grant` nodes and `approval` start together. `approval` feeds `github_sensitive`, `chat_sensitive`, `cloud_sensitive`; all seven provisioning nodes feed `join_admission`.
  - Provisioning nodes catch every `Exception`, call `add_access` or `add_failure`, and always return. `add_access` only for `feito`.
  - Pause payload for approval: `tipo`, `mensagem`, `gestor` (`nome`, `email`), `acessos`. For HR: `tipo`, `mensagem`.
- [ ] **Step 3:** `audit.py`: plugin records `pedido_recebido`, `pergunta_rh`, `resposta_rh`, `aprovacao_solicitada`, `decisao_gestor`, and `tentativa_com_erro` for error events, which may still recover. An exception escaping the run is recorded as `erro`. Code in `workflow.py` records `pedido_estruturado`, `acessos_planejados`, `conclusao`.
- [ ] **Step 4: Check** through `Runner` with a fake model and live Nimbus services: Carla concludes and her four writes overlap in `/admin/registro`; Beatriz pauses with the common accesses created and the two sensitive ones absent; refusing concludes and `--sem-sensiveis` exits 0.
- [ ] **Step 5:** Commit: `feat: workflow da esteira com aprovação em ramo paralelo`.

### Task 6: API

**Files:** Create `esteira/api.py`.

**Consumes:** `build_app`, `store`.

**Produces:** the four contract routes and `main()`.

- [ ] **Step 1:** Routes per the contract. `POST /pedidos` returns `201`; blank `texto` is `422`. Answer checks run in the order `404`, `409`, `422`, then `claim_pending`; losing the claim is `409`. `aprovado` is a strict boolean.
- [ ] **Step 2:** Runs go through one function that starts a task, keeps a reference to it and awaits it with `asyncio.shield`. When it ends, status is decided in this order: any recorded failure or exception escaping `run_async` gives `falhou` with no pending item; an open pause gives `aguardando_resposta`; `finish` reached gives `concluido`; anything else gives `falhou`. Error **events** never decide: ADK emits one even when the node's retry then succeeds.
- [ ] **Step 3: Check** with a fake model and live services:
  - unknown id gives `404` on all three routes; wrong pending id `409`; `{"aprovado": "sim"}` gives `422` and the item stays open;
  - two simultaneous approvals: one `200`, one `409`;
  - client timeout of 0.5 s on `POST /pedidos`: the request still reaches `concluido` in the store;
  - chat `indisponivel` for 50 calls on a Plataforma senior admission: `falhou`, `pendencia` null, later answer `409`.
- [ ] **Step 4:** Commit: `feat: API da esteira`.

### Task 7: Live evaluator flow

**Files:** Create `scripts/evaluator_flow.py`.

**Needs Daniel:** `.env` with `GEMINI_API_KEY`.

- [ ] **Step 1:** Script starts with `POST /admin/reset` and runs steps 2 to 11 literally as in the statement at `9acdff9`. The overlap check looks only at registry entries for that person. It stops the API by killing the whole process tree (`taskkill /T /F` on Windows, since `uv run` leaves a child alive) and asserts the port refuses connections before restarting. It uses `nimbus-verificar` as a subprocess and starting, killing and restarting the API itself for step 7. Prints one line per check and exits 1 on the first failure.
- [ ] **Step 2:** Run it against Gemini. Expected: every check passes, exit 0.
- [ ] **Step 3:** Send 6 reworded requests (different order, informal tone, abbreviations, everything in lowercase, team first, level missing). Expected: correct result or a question, never a wrong access.
- [ ] **Step 4:** Commit: `feat: script com o fluxo do avaliador`.

### Task 8: README and delivery checks

**Files:** Replace `README.md`.

- [ ] **Step 1:** PT-BR, sections Arquitetura (graph, every node and the agent, reason for each choice), Garantias (file and snippet for each of the five, and why it does not depend on the model), Como rodar (prerequisites, `.env`, commands). Include the ADK findings: sibling cancellation, empty response without exception, and the 10 minute offboarding limit. Mention that the original statement is at commit `9acdff9`.
- [ ] **Step 2: Check:**
  - `git diff --stat 9acdff9 -- dados nimbus testes` is empty;
  - `git grep -nE "AIza|import nimbus|from nimbus|diretorio\.json" -- esteira scripts .env.example` is empty;
  - `git ls-files .env` is empty;
  - every file and snippet quoted in Garantias exists verbatim;
  - a fresh clone in the scratchpad runs `uv sync` and starts the API with the README's commands.
- [ ] **Step 3:** Commit: `docs: README da entrega`.
