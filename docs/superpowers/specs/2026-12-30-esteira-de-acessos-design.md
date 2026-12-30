# Nimbus access pipeline: design

Status: approved by Daniel on 2026-12-30. Source of requirements: `README.md` at commit `9acdff9` (the challenge statement).

## Intent

HR writes an admission or offboarding request in Portuguese. The person ends up with exactly the accesses the policy gives, each created once, with manager approval for sensitive ones. Delivered as an MBA challenge: the evaluator runs the 12-step flow in the statement, and any failed step means an incomplete delivery.

**Goals**: the 8 requirements, the 5 guarantees and the API contract of the statement.

**Non-goals**: everything in "Fora de escopo" of the statement (UI, auth, role changes, readmission, restart during provisioning, concurrent requests, committed automated tests, deploy).

**Failure even if it works**: the model influencing which access is granted; a guarantee that holds only because the model behaved; creating duplicates and cleaning up later.

## Constraints

- Python 3.12, uv, `google-adk[db]==2.17.1`, Gemini with an AI Studio key.
- `dados/`, `nimbus/`, `testes/` untouched. No import from `nimbus`.
- Directory reached only through MCP at `http://127.0.0.1:8765/mcp`; systems at `http://127.0.0.1:8100`; our API on port 8000.
- Use `127.0.0.1` in code, since the servers bind IPv4 only and `localhost` can try IPv6 first on Windows.
- Identifiers, comments and docs in English, except names fixed by the contract. API messages and README in PT-BR. No em-dashes.

## Approaches

| Approach | Trade-off |
|---|---|
| **Approval in a parallel branch (picked by Daniel)** | Follows the statement's hint and shows guarantee 2 in the graph itself. Needs an explicit rule for a request that fails with approval open, and relies on ADK replay. |
| Two stages: provision, join, approve, provision sensitive | Simplest resume, no orphan approval. Does not use the per-branch pause. |
| Approval inside each system's branch | Fewer nodes, but two pending approvals for one manager while the contract returns one. |

## Workflow graph

```
START > extract (LLM) > validate (code + MCP) --incomplete--> ask_hr (RequestInput) --> extract
                             |
                             +--admission--> plan (code, policy)
                             |                 |--> email ---------------------------+
                             |                 |--> github --------------------------|
                             |                 |--> chat ----------------------------|
                             |                 |--> cloud ---------------------------|--> join_admission > finish
                             |                 +--> approval --> github_sensitive ---|
                             |                              |--> chat_sensitive -----|
                             |                              +--> cloud_sensitive ----+
                             |
                             +--offboarding--> revoke_email / revoke_github / revoke_chat / revoke_cloud
                                                   > join_offboarding > finish
```

- **extract**: the only agent. No tools. Output schema: `tipo`, `pessoa`, `time`, `cargo`, `nivel`, all nullable. It receives the original text plus every question and answer so far, and re-extracts everything, so a later answer can correct an earlier field. It is told to copy what the text says and never to infer a team from a job title. An empty or invalid model response must raise inside the node, so that its retry applies: ADK turns an empty response into a `None` output without raising. It does not see the directory catalog, so it cannot steer an unknown value towards a valid one.
- **validate**: resolves every field against the directory (rules below). Outputs the structured request with directory ids, or the list of problems.
- **ask_hr**: one question covering all problems found. Its answer goes back to `extract`. No limit on rounds.
- **plan**: applies `dados/politica.json`: union of `todos`, `por_time[time]`, `por_nivel[nivel]`, without repetition, then splits by `sensiveis`.
- **approval**: with no sensitive access, completes at once without pausing. Otherwise pauses with the manager (from the directory) and the accesses in question. Other branches run to the end during the pause.
- **\*_sensitive**: always run, with an empty list when refused or not needed. This is required because the join waits for all predecessors; a skipped branch would block it forever.
- **finish**: consolidates created and revoked accesses and any branch failure.

## Resolving fields against the directory

All comparisons ignore case and accents.

| Field | Rule |
|---|---|
| `tipo` | `admissao` or `desligamento`; otherwise ask. Offboarding also requires an offboarding term in the HR text (deslig-, demiss-, demit-, rescis-, saída and similar), because it revokes access. |
| `pessoa` (admission) | At least first name and surname, and each word must occur in the HR text. |
| `pessoa` (offboarding) | `consultar_colaborador` must find it. The directory's e-mail is used. A miss is asked, never guessed from a similar name. |
| `time` | `consultar_time` must find it, and the name must occur in the HR text outside the job title. "Engenheiro de dados" does not mean team Dados. |
| `cargo` | Must match an entry of `listar_cargos` after folding gender and plural ("engenheira" = "engenheiro"), and occur in the HR text under the same folding. An abbreviation of three or more letters counts ("eng." = "engenheiro"). |
| `nivel` | Same folding ("plena" = "pleno"), plus the aliases jr, pl, sr, and must occur in the HR text. Level decides access, so an invented level must become a question. |

Offboarding ignores team, job and level. E-mail on admission: first name + "." + last surname + `@nimbus.dev`, lowercase, no accents.

"HR text" means the original request plus HR's answers, never our own questions.

If the directory is unreachable, the call is retried like any other; when attempts run out the request ends as `falhou`.

## One-time writes

Every system has the same three operations: read whether the access exists, create, remove. One function drives them all:

```
repeat up to the attempt limit:
    if the current state (GET) is already the desired one: done
    write
    if the answer is conclusive (2xx, 409 on create, 404 on remove): done
    otherwise (5xx, timeout, connection error): wait and repeat
```

- The read before **every** write is what makes the cloud safe: after "saved and answered 504", the next round finds the role and does not post again.
- Chat also sends a deterministic `Idempotency-Key` built from e-mail and channel.
- Another 4xx is not retried: it is a bug, and the branch fails.
- Waits 0.5 s doubling to a 5 s cap. HTTP timeout 30 s, well above the 800 ms per write.
- Limit on admission: 10 attempts per access. Limit on offboarding: 10 minutes per system, because the statement says the flow insists until done and a leftover means a former employee with access. When it runs out, the request ends as `falhou` and the trail lists what is left. The run continues even if the HTTP client disconnects.
- Inside a system, accesses are handled one after another; the systems run in parallel with each other.
- An access found after our own failed write counts as created by this request. One found on the first read is recorded in the trail as already existing and is not listed in `criados`.

Offboarding covers every GitHub team and channel in the whole policy, not only the person's team, and every cloud assignment returned for the e-mail. Each branch only acts on the exact e-mail.

**A provisioning node never raises.** Reading the ADK 2.17.1 source showed that an exception in one branch makes the workflow cancel its siblings, possibly in the middle of a write. Each node therefore returns its result, including failures, and `finish` decides. For the same reason ADK's node-level `RetryConfig` is used only on `extract`.

## Request status

| Situation | When |
|---|---|
| `aguardando_resposta` | A pause is open. |
| `concluido` | All branches finished without failure, approval granted, refused or not needed. |
| `falhou` | A branch exhausted its attempts, or the model or directory stayed unavailable. |

If a common access fails while approval is open, the request is `falhou` with `pendencia: null`, and answering returns `409`. Accesses already created stay and are listed in `criados`. `falhou` is final: HR opens a new request, and the read-before-write rule makes that safe.

## Persistence

Two SQLite files under `var/` (already ignored by Git), so parallel branches writing the trail never compete with ADK's write lock.

`var/sessoes.db`:

- ADK sessions through `DatabaseSessionService`, one session per request, `session_id = pedido_id`. This is what the workflow resumes from.

`var/esteira.db`:

- `pedidos`: the object the API returns, updated when a run stops.
- `trilha`: append-only, one row per entry, written as things happen.

## API

FastAPI, following the statement's contract. All three request routes return the same five fields.

- Answering first claims the pending item with a conditional update; only the call that wins resumes the workflow. A repeated or concurrent answer gets `409`.
- Order of checks: `404` unknown request, `409` no such pending item, `422` wrong answer shape for its type. A `422` does not consume the pending item.
- The answer goes to ADK as a function response carrying the pause's id. Approval is a strict boolean from this route, so no text from HR can approve anything.
- Approval item: `id`, `tipo`, `mensagem`, `gestor` (`nome`, `email`), `acessos` (list of `sistema`, `recurso`). `criados` and `revogados` use the same `sistema`/`recurso` shape.

## Audit trail

Entries have `horario`, `etapa`, `detalhe`. Two writers:

- An ADK plugin records HR's text, questions, answers, the manager's decision and run errors.
- Code records what a plugin cannot see: the structured request (in `validate`, since agent output does not reach the plugin as node output), the computed plan, and each HTTP call to the systems with attempt, status and result.

Replay on resume must not write entries twice. An error writing the trail must not escape a provisioning node as an exception; it makes that branch report failure.

## Code layout

New package `esteira/` at the root, added to the `uv_build` modules, started with `uv run esteira-api`:

`config.py`, `agent.py`, `directory.py` (MCP client), `validation.py`, `policy.py`, `systems.py` (one-time writes), `workflow.py`, `store.py`, `audit.py`, `api.py`.

`.env`: `GEMINI_API_KEY` (required) and `GEMINI_MODEL` (default `gemini-3.8-flash`, so development and validation can use different quotas).

## Verification

- **First step, before product code**: a throwaway spike on ADK 2.17.1 with a fake model. It must show that siblings finish while approval is paused, that a new process resumes it from SQLite, that the ask loop survives two rounds, that an empty model response is retried and does not make `extract` run again on resume, and that completed nodes do not run again. If any fails, stop and revisit the approach.
- **`scripts/evaluator_flow.py`**: runs steps 2 to 11 of the statement against the live services, including the API restart. It is the acceptance check, run on the final model.
- Step 12 is checked by hand, with `git diff 9acdff9 -- dados nimbus testes` empty.
- The statement puts automated tests out of scope, so none are added.

## README

Replaces the statement, in PT-BR, with Arquitetura, Garantias and Como rodar. Garantias points to file and snippet for each of the five and says why it does not depend on the model. It also documents the sibling cancellation finding.

## Left to the builder

Exact prompt wording, message texts, table columns, internal function names.

## Differences in the final build

- A `compose` code node runs before `extract`: it keeps HR's text and answers in the session state and builds the agent's input. `ask_hr` goes back to `compose`.
- A removal only counts once a read confirms nothing is left. When the limit runs out after a write of ours that may have been saved, one last read closes that attempt.
- `var/esteira.db` also has the tables `acessos` and `falhas`, written as things happen.
- An admission whose e-mail already belongs to an active employee is asked back to HR (`em_uso`).
- Grounding was kept simple after measuring 24 hard texts with `gemini-3.8-flash` with zero slips: reading the context is left to the extraction prompt.
- The package also has `models.py`, with the types shared between modules.
