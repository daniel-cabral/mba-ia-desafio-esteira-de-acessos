# Esteira de acessos da Nimbus

A API recebe um pedido do RH em português, de admissão ou de desligamento, e cria ou remove os acessos da pessoa em quatro sistemas (e-mail, GitHub, chat e nuvem). Um agente Gemini lê o texto, a política de `dados/politica.json` decide os acessos em código, e acesso sensível só entra depois que o gestor do time aprova. Construída com Google ADK 2.17.1, FastAPI e SQLite.

O enunciado original do desafio está no commit `9acdff9` (`git show 9acdff9:README.md`).

## Arquitetura

### O grafo

O workflow está em `esteira/workflow.py`, função `_build_workflow`.

```mermaid
flowchart TD
    START([START]) --> compose
    compose --> extract["extract (agente Gemini)"]
    extract --> validate
    validate -- incompleto --> ask_hr[/"ask_hr: pausa para o RH"/]
    ask_hr --> compose

    validate -- admissao --> plan
    plan --> email
    plan --> github
    plan --> chat
    plan --> cloud
    plan --> approval[/"approval: pausa para o gestor"/]
    approval --> github_sensitive
    approval --> chat_sensitive
    approval --> cloud_sensitive
    email --> join_admission
    github --> join_admission
    chat --> join_admission
    cloud --> join_admission
    github_sensitive --> join_admission
    chat_sensitive --> join_admission
    cloud_sensitive --> join_admission
    join_admission --> finish

    validate -- desligamento --> revoke_email
    validate -- desligamento --> revoke_github
    validate -- desligamento --> revoke_chat
    validate -- desligamento --> revoke_cloud
    revoke_email --> join_offboarding
    revoke_github --> join_offboarding
    revoke_chat --> join_offboarding
    revoke_cloud --> join_offboarding
    join_offboarding --> finish
```

### Os nós e o agente

| Nó | O que faz | Por que existe |
|---|---|---|
| `compose` | Guarda no estado o texto do RH e as respostas, e monta a entrada do agente com o pedido e todas as perguntas e respostas | O agente não recebe histórico (`include_contents="none"`), então vê exatamente o que este nó entrega, e uma resposta pode corrigir um campo anterior |
| `extract` | **O único agente.** Gemini com temperatura 0, saída com schema (`tipo`, `pessoa`, `time`, `cargo`, `nivel`), sem ferramentas | Transformar texto livre em campos é a única parte que precisa de modelo |
| `validate` | Confere cada campo no texto do RH e no diretório (via MCP), gera o e-mail corporativo e roteia | O que o modelo devolve é uma proposta, não um fato |
| `ask_hr` | Pausa (`RequestInput`) com uma pergunta que cobre todos os problemas; a resposta volta para `compose` | Dado faltante ou inexistente vira pergunta, nunca chute |
| `plan` | Aplica a política ao time e ao nível e separa comuns de sensíveis | Quem decide acesso é código |
| `email`, `github`, `chat`, `cloud` | Criam os acessos comuns, um sistema por nó | Os quatro sistemas em paralelo |
| `approval` | Se há acesso sensível, pausa informando o gestor e os acessos; se não há, segue na hora | Aprovação humana sem parar os acessos comuns |
| `github_sensitive`, `chat_sensitive`, `cloud_sensitive` | Criam os sensíveis, só se a resposta for exatamente `true` (não há e-mail sensível) | Separam o que depende do gestor |
| `join_admission` | Espera os sete ramos da admissão | O pedido só conclui quando todos terminam |
| `revoke_email`, `revoke_github`, `revoke_chat`, `revoke_cloud` | Removem tudo da pessoa, um sistema por nó | Desligamento em paralelo |
| `join_offboarding` | Espera as quatro remoções | Idem |
| `finish` | Junta as falhas dos ramos, registra a conclusão na trilha e marca o fim do fluxo | A API só responde `concluido` se chegou até aqui sem falha |

Fora do grafo, o plugin `AuditPlugin` (`esteira/audit.py`) registra na trilha o texto do RH, as perguntas, as respostas, a decisão do gestor e os erros. O pedido estruturado, o plano de acessos e cada chamada HTTP aos sistemas são registrados pelo próprio código.

### Por que assim

- **O agente só extrai e não tem ferramentas.** Ele não escolhe acesso, não escreve em sistema nenhum e não vê o catálogo do diretório, então não tem como ajustar um valor desconhecido para um que existe.
- **O diretório é conferido por código, via MCP** (`esteira/directory.py`). Quem decide o que consultar é o código, sem depender de o modelo resolver chamar uma ferramenta.
- **Aprovação em ramo paralelo.** A pausa segura só o próprio ramo: os acessos comuns são criados enquanto o gestor não responde, e isso fica visível no grafo.
- **Os nós sensíveis sempre executam**, com lista vazia quando não há o que criar. A junção espera todos os predecessores, e um ramo pulado a travaria.
- **A repetição de escrita fica dentro do nó** (`esteira/systems.py`), não no `RetryConfig` do ADK. Repetir o nó inteiro não garante a leitura antes de cada escrita, e uma exceção que sai do nó cancela os ramos irmãos. `RetryConfig` é usado só no `extract`, que não escreve nada.
- **Dois arquivos SQLite** em `var/`. `sessoes.db` é a sessão do ADK (é dela que o fluxo retoma depois de um reinício). `esteira.db` guarda pedidos, acessos, falhas e trilha. Separados, as escritas paralelas da trilha não disputam o bloqueio de escrita com o ADK.

### O que encontramos no ADK 2.17.1

| Comportamento | Como tratamos |
|---|---|
| Uma exceção em um ramo cancela os ramos irmãos, possivelmente no meio de uma escrita | Nós de provisionamento não levantam exceção: devolvem a falha como resultado, e o `finish` e a API decidem o status |
| Uma resposta vazia do modelo vira saída `None` sem exceção, então não há nova tentativa | `after_model_callback` levanta erro em resposta sem texto, e o `RetryConfig` do agente repete (até 3 tentativas) |
| A tentativa que falhou gera um evento com `error_code` mesmo quando a seguinte dá certo | A trilha registra como `tentativa_com_erro`, sem marcar o pedido como falho |
| A saída do agente chega ao nó seguinte sem os campos nulos | Todos os campos de `ExtractedRequest` têm `None` como padrão |
| Depois de uma pausa, os nós seguintes recebem a resposta crua do usuário | A checagem `aprovado is not True` fica nos próprios nós sensíveis |
| A pausa de um ramo aparece enquanto os irmãos ainda escrevem | A API consome o stream de eventos até o fim antes de definir o status |
| Para retomar fora do `adk web` usamos `create_request_input_response`, de um módulo privado do ADK | Versão fixada em `google-adk[db]==2.17.1` |

## Garantias

### Garantia 1: quem decide acesso é a política

`esteira/policy.py`, função `plan_accesses`:

```python
    layers = [policy["todos"], policy["por_time"][time], policy["por_nivel"][nivel]]
```

`esteira/validation.py`, função `validate_request` (o nível citado precisa estar em um texto do RH, fora do nome da pessoa):

```python
    elif not any(
        _level_of(word, levels) == nivel and not any(i in span for span in found)
        for text, found in zip(texts, spans)
        for i, word in enumerate(text.words)
    ):
        problems.append(Problem(campo="nivel", motivo="ausente"))
```

**Por que não depende do modelo:** a lista de acessos é a união dos três blocos da política, calculada em código. O modelo não tem onde informar um acesso: o schema dele só tem tipo, pessoa, time, cargo e nível. Time e cargo precisam existir no diretório e aparecer no texto do RH (o time, fora do nome do cargo e do nome da pessoa), e o nível também precisa aparecer no texto.

O limite dessa garantia: quem interpreta a frase ainda é o modelo. A conferência em código barra valor inventado ou inexistente, mas não percebe se ele leu errado um valor que está no texto (por exemplo, o nível de outra pessoa). Em 2026-12-30, 24 textos difíceis passados ao `gemini-3.8-flash` com o prompt de extração não tiveram nenhuma extração errada, o que é uma amostra pequena, não uma prova.

### Garantia 2: nada sensível sem o gestor

`esteira/workflow.py`, nó `approval`:

```python
    yield RequestInput(
        message=message,
        payload={
            "tipo": "aprovacao",
            "mensagem": message,
            "gestor": pedido["gestor"],
            "acessos": sensitive,
        },
    )
```

`esteira/workflow.py`, função `_grant_node`:

```python
            # A sensitive node receives the manager's response: only an exact True approves.
            if sensitive and node_input.get("aprovado") is not True:
                accesses = []
```

`esteira/api.py`, função `answer_pending`:

```python
        if not isinstance(resposta.get("aprovado"), bool):
```

**Por que não depende do modelo:** o que é sensível vem do bloco `sensiveis` da política e o gestor vem do diretório. Os nós sensíveis só existem depois do nó `approval`, a resposta vai direto da API para eles, sem passar pelo agente, e só um booleano `true` cria alguma coisa. Texto do RH dizendo que "já está aprovado" não muda nada. A pausa fica em SQLite, então sobrevive ao reinício da API, e `claim_pending` (`esteira/store.py`) deixa uma única chamada responder cada pendência: a segunda recebe `409`.

### Garantia 3: cada acesso acontece uma vez só

`esteira/systems.py`, função `_ensure`:

```python
        if await read(number) == desired:
            return
        try:
            result = await _call(
                run, operacao, target.recurso, number, target.method, target.write_path, **target.write_args
            )
        except _Inconclusive:
            ours = True
            raise
```

`esteira/systems.py`, função `_target` (chave de idempotência do chat):

```python
        args = {"json": {"email": email}, "headers": {"Idempotency-Key": f"acesso:{email}:{recurso}"}}
```

**Por que não depende do modelo:** é o único caminho de escrita, e é código. Toda tentativa de escrita é precedida de uma leitura. Quando a nuvem grava e responde `504`, a rodada seguinte lê, encontra o papel e não envia outro `POST`. O chat ainda recebe a mesma `Idempotency-Key` a cada repetição. Um `5xx`, timeout ou erro de conexão é repetido (espera de 0,5 s dobrando até 5 s); outro `4xx` falha na hora. Na admissão são até 10 tentativas por acesso.

### Garantia 4: os quatro sistemas em paralelo

`esteira/workflow.py`, função `_build_workflow`:

```python
            (plan, (*common, approval)),
            (approval, sensitive),
            ((*common, *sensitive), join_admission, finish),
            (revocations, join_offboarding, finish),
```

**Por que não depende do modelo:** o paralelismo está nas arestas do grafo, montado em código antes de qualquer pedido. Cada nó usa o próprio cliente HTTP assíncrono, e o `JoinNode` segura a conclusão até todos terminarem. Dentro de um mesmo sistema os acessos são feitos um de cada vez.

### Garantia 5: desligamento não deixa sobra

`esteira/systems.py`, função `revoke_all`:

```python
        if sistema == "nuvem":
            outcomes = await _revoke_cloud(run, email)
        else:
            recursos = ["conta"] if sistema == "email" else all_resources(sistema)
```

`esteira/policy.py`, função `all_resources`:

```python
    layers = [policy["todos"], *policy["por_time"].values(), *policy["por_nivel"].values()]
```

**Por que não depende do modelo:** o que revogar não vem do pedido. São a conta de e-mail, todos os times do GitHub e canais citados em qualquer bloco da política (não só os do time da pessoa) e todas as atribuições que a nuvem listar para o e-mail, sensíveis incluídos. Cada remoção é confirmada por leitura, a nuvem é listada de novo no fim, e o e-mail usado é o que o diretório devolveu, então ninguém mais é tocado. Se um sistema estiver fora do ar, o nó insiste sem limite de tentativas nem de tempo, até concluir. O modelo só indica quem e que se trata de um desligamento: o nome precisa estar no texto do RH, existir no diretório, e o texto precisa trazer um termo de desligamento.

## Como rodar

### Pré-requisitos

- Python 3.12 ou superior e [uv](https://docs.astral.sh/uv/)
- Chave do Gemini criada no [Google AI Studio](https://aistudio.google.com/)
- Portas 8000, 8100 e 8765 livres

### Variáveis do `.env`

Na raiz do projeto, copie o exemplo (`cp .env.example .env`, que também funciona no PowerShell) e preencha:

| Variável | Obrigatória | Descrição |
|---|---|---|
| `GEMINI_API_KEY` | sim | Chave do Google AI Studio |
| `GEMINI_MODEL` | não | Modelo do agente. Padrão: `gemini-3.8-flash` |

### Subir

```
uv sync
```

Depois, um comando em cada terminal, os três na raiz do projeto:

```
uv run nimbus-sistemas     # terminal 1: sistemas simulados, porta 8100
uv run nimbus-diretorio    # terminal 2: diretório via MCP, porta 8765
uv run esteira-api         # terminal 3: a API, http://localhost:8000
```

### Abrir e responder um pedido

Em bash (o corpo com acentos vai pela entrada padrão, porque o `curl` do Windows corrompe acentos passados em `-d`):

```bash
curl -s -X POST http://localhost:8000/pedidos \
  -H 'Content-Type: application/json' \
  --data-binary @- <<'JSON'
{"texto": "Admissão da Beatriz Nunes, engenheira de software sênior no time de Plataforma, entra dia 01/04."}
JSON

# use o pedido_id e o pendencia.id da resposta acima
curl -s -X POST http://localhost:8000/pedidos/PEDIDO_ID/respostas \
  -H 'Content-Type: application/json' \
  -d '{"pendencia_id": "PENDENCIA_ID", "resposta": {"aprovado": true}}'

curl -s http://localhost:8000/pedidos/PEDIDO_ID/trilha
```

Em PowerShell:

```powershell
$json = "application/json; charset=utf-8"
$corpo = @{ texto = "Admissão da Beatriz Nunes, engenheira de software sênior no time de Plataforma, entra dia 01/04." } | ConvertTo-Json
$pedido = Invoke-RestMethod -Method Post -Uri http://localhost:8000/pedidos -ContentType $json -Body $corpo -TimeoutSec 900

$corpo = @{ pendencia_id = $pedido.pendencia.id; resposta = @{ aprovado = $true } } | ConvertTo-Json
Invoke-RestMethod -Method Post -Uri "http://localhost:8000/pedidos/$($pedido.pedido_id)/respostas" -ContentType $json -Body $corpo -TimeoutSec 900

Invoke-RestMethod -Uri "http://localhost:8000/pedidos/$($pedido.pedido_id)/trilha"
```

Quando a pendência é do tipo `dado_faltante`, a resposta é `{"texto": "É do time de Dados"}`.

### Fluxo do avaliador automatizado

```
uv run python scripts/evaluator_flow.py               # passos 1 a 11 do enunciado
uv run python scripts/evaluator_flow.py --variacoes   # seis admissões com outras redações
```

O script sobe e derruba sozinho os dois serviços e a API, então **pare os três terminais antes** (as portas precisam estar livres). Ele chama o Gemini de verdade e gasta cota da sua chave. Imprime uma linha por verificação, para na primeira falha e deixa os logs em `var/`. Em 2026-12-30 o fluxo completo passou contra o `gemini-3.8-flash`.

## Limites conhecidos

**Tempo de resposta e falhas**

- `POST /pedidos` e `POST .../respostas` só respondem quando o pedido conclui, falha ou pausa. Com sistemas fora do ar isso leva minutos: use um timeout longo no cliente.
- Na admissão a esteira desiste depois de 10 tentativas por acesso. No desligamento não desiste: insiste até o sistema voltar, e a chamada só responde quando tudo foi revogado.
- Com um pedido em andamento, o Ctrl+C espera até uns 20 segundos por ele. Se não terminar, o pedido fica como `falhou`, e o RH abre outro depois que a API voltar.
- `falhou` é final, com `pendencia` nula: responder dá `409`. O que foi criado permanece e aparece em `acessos.criados`, e a trilha diz o que faltou. Depois de resolver a causa, o RH abre um pedido novo, que não duplica o que já existe (e não lista esses acessos em `criados`).
- Se a API morrer durante o provisionamento, o pedido fica em `aguardando_resposta` sem pendência e não é retomado. O reinício é suportado enquanto há uma pergunta ou aprovação aberta.

**Leitura do texto e diretório**

- O desligamento aceita termos como "sai" e "deixa". Se o modelo classificar errado um texto como "vai sair de férias" como desligamento, o código não barra.
- O diretório é somente leitura: quem foi admitido pela esteira não entra nele, então um desligamento posterior dessa pessoa vira pergunta ao RH.
- Com nomes iguais no diretório, vale o primeiro que ele devolver.
- Algumas redações normais geram pergunta desnecessária, por exemplo "engenheira em software".
- Se o modelo errar de quem é o pedido, outra pessoa citada no texto pode ser desligada: o código só confere que o nome está no texto e no diretório.
- Duas admissões com o mesmo primeiro nome e último sobrenome geram o mesmo e-mail (regra do enunciado) e dividem uma conta: o código só barra a colisão com quem já está ativo no diretório.

**Fora do escopo do desafio**

- A API não tem autenticação: quem a alcança consegue responder uma aprovação.
- Pedidos simultâneos para a mesma pessoa não são protegidos, porque entre a leitura e a escrita outro pedido poderia gravar.
