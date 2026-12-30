"""Checks what the model extracted against HR's text and the directory.

Reading the context (truncated names, whose level it is, corrections) is the
extract prompt's job. Here a value only has to occur in one of HR's texts (the
request or an answer) and exist in the directory.
"""

import re
import unicodedata
from typing import Literal

from pydantic import BaseModel

from esteira.directory import find_employee, find_team, list_jobs
from esteira.models import ExtractedRequest, StructuredRequest

_EMAIL_DOMAIN = "nimbus.dev"
_CONNECTORS = {"de", "do", "da", "dos", "das", "e"}
_LEVEL_ALIASES = {"jr": "junior", "pl": "pleno", "sr": "senior"}
_OFFBOARDING_TERMS = (
    "deslig", "demiss", "demit", "rescis", "rescind", "dispens", "said", "sair", "sai", "encerr",
    "revog", "offboard", "deix",
)
# Ignored when job titles are compared, along with level words.
# A lone "a" or "o" is the gender mark of "engenheiro(a)".
_JOB_IGNORED = {"cargo", "funcao", "vaga", "de", "do", "da", "a", "o"}
_TITLE = re.compile(r"^(?:sr|sra|dr|dra)\.?\s+", re.IGNORECASE)
_TEAM_PREFIX = re.compile(
    r"^(?:(?:time|equipe|squad|[aá]rea|setor|departamento)\b\s*)?(?:(?:de|do|da)\b\s*)?",
    re.IGNORECASE,
)


class Problem(BaseModel):
    campo: str
    motivo: Literal["ausente", "inexistente", "em_uso"]
    valor: str | None = None


class _Text:
    def __init__(self, text: str):
        self.raw = unicodedata.normalize("NFC", text)
        self.matches = list(re.finditer(r"\w+", self.raw))
        self.words = [_normalize(match[0]) for match in self.matches]


def _normalize(value: str) -> str:
    """Lower case without accents."""
    decomposed = unicodedata.normalize("NFKD", value.casefold())
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def _words(value: str) -> list[str]:
    return _Text(value).words


def _fold(word: str) -> str:
    """Drops gender and plural endings."""
    singular = word.removesuffix("s")
    return singular[:-1] if singular.endswith(("o", "a")) else singular


def _occurrences(words: list[str], wanted: list[str]) -> list[range]:
    size = len(wanted)
    return [
        range(i, i + size)
        for i in range(len(words) - size + 1)
        if size and words[i : i + size] == wanted
    ]


def _grounded(texts: list[_Text], value: str) -> bool:
    wanted = [_fold(word) for word in _words(value)]
    return any(_occurrences([_fold(w) for w in text.words], wanted) for text in texts)


def _name_spans(text: _Text, name: list[str]) -> list[range]:
    """Where the name appears with no comma or line break between its words."""
    return [
        span
        for span in _occurrences(text.words, name)
        if not any(
            set(",\r\n") & set(text.raw[text.matches[i - 1].end() : text.matches[i].start()])
            for i in span[1:]
        )
    ]


def _level_of(word: str, levels: list[str]) -> str | None:
    # Aliases are compared unfolded, so "sra" is never read as "sr".
    if word in _LEVEL_ALIASES:
        return _LEVEL_ALIASES[word]
    return {_fold(_normalize(level)): level for level in levels}.get(_fold(word))


def _job_positions(words: list[str], levels: list[str]) -> list[int]:
    return [
        i for i, word in enumerate(words)
        if word not in _JOB_IGNORED and not _level_of(word, levels)
    ]


def _job_words(job: dict) -> list[str]:
    return [word for word in _words(job["nome"]) if word not in _JOB_IGNORED]


def _is_job(words: list[str], job: dict) -> bool:
    """A word of three or more letters may abbreviate the catalog one."""
    wanted = _job_words(job)
    return len(words) == len(wanted) and all(
        _fold(word) == _fold(full) or (len(word) >= 3 and full.startswith(word))
        for word, full in zip(words, wanted)
    )


def _job_spans(words: list[str], job: dict, levels: list[str]) -> list[range]:
    kept = _job_positions(words, levels)
    size = len(_job_words(job))
    windows = [kept[i : i + size] for i in range(len(kept) - size + 1)]
    return [range(w[0], w[-1] + 1) for w in windows if _is_job([words[i] for i in w], job)]


def _team_outside_jobs(
    text: _Text, team: str, name_spans: list[range], jobs: list[dict], levels: list[str]
) -> bool:
    """Whether the team occurs outside the person's name and every job title."""
    job_spans = [span for job in jobs for span in _job_spans(text.words, job, levels)]
    taken = {i for span in (*name_spans, *job_spans) for i in span}
    words = [_fold(word) for word in text.words]
    wanted = [_fold(word) for word in _words(team)]
    return any(not taken.intersection(span) for span in _occurrences(words, wanted))


def _refused(campo: str, value: str | None, texts: list[_Text]) -> Problem:
    """A value that matched nothing: unknown if HR wrote it, otherwise missing."""
    if value and _grounded(texts, value):
        return Problem(campo=campo, motivo="inexistente", valor=value)
    return Problem(campo=campo, motivo="ausente")


def corporate_email(pessoa: str) -> str:
    joined = re.sub("['’]", "", pessoa)
    names = [word for word in _words(joined) if word not in _CONNECTORS]
    return f"{names[0]}.{names[-1]}@{_EMAIL_DOMAIN}"


async def validate_request(
    extracted: ExtractedRequest, request_text: str, answers: list[str]
) -> StructuredRequest | list[Problem]:
    """Returns the request with directory ids, or every problem found."""
    texts = [_Text(text) for text in (request_text, *answers)]
    tipo = _normalize((extracted.tipo or "").strip())
    person = _TITLE.sub("", " ".join((extracted.pessoa or "").split()))
    name = _words(person)
    spans = [_name_spans(text, name) for text in texts]
    # The name as HR wrote it, from its first occurrence.
    written = next(
        (
            " ".join(t.raw[t.matches[s[0].start].start() : t.matches[s[0][-1]].end()].split())
            for t, s in zip(texts, spans)
            if s
        ),
        None,
    )

    offboarding = tipo == "desligamento" and any(
        word.startswith(_OFFBOARDING_TERMS) for text in texts for word in text.words
    )
    if not (offboarding or tipo == "admissao"):
        problems = [Problem(campo="tipo", motivo="ausente")]
        if not written:
            problems += [
                Problem(campo=campo, motivo="ausente")
                for campo in ("pessoa", "time", "cargo", "nivel")
                if campo == "pessoa" or not getattr(extracted, campo)
            ]
        return problems

    if offboarding:
        if not written:
            return [Problem(campo="pessoa", motivo="ausente")]
        employee = await find_employee(person)
        if not employee:
            return [Problem(campo="pessoa", motivo="inexistente", valor=written)]
        return StructuredRequest(
            tipo="desligamento", pessoa=employee["nome"], email=employee["email"],
            time=None, cargo=None, nivel=None, gestor=None,
        )

    catalog = await list_jobs()
    jobs, levels = catalog["cargos"], catalog["niveis"]
    problems = []

    email = None
    # The e-mail needs a first name and a surname.
    if written and "@" not in person and len([w for w in name if w not in _CONNECTORS]) >= 2:
        email = corporate_email(written)
        if await find_employee(email):
            problems.append(Problem(campo="pessoa", motivo="em_uso", valor=email))
    else:
        problems.append(Problem(campo="pessoa", motivo="ausente"))

    team_name = _TEAM_PREFIX.sub("", (extracted.time or "").strip())
    team = await find_team(team_name) if team_name else None
    if not team:
        problems.append(_refused("time", team_name, texts))
    elif not any(
        _team_outside_jobs(text, team["nome"], found, jobs, levels)
        for text, found in zip(texts, spans)
    ):
        problems.append(Problem(campo="time", motivo="ausente"))

    cited = _words(extracted.cargo or "")
    cited = [cited[i] for i in _job_positions(cited, levels)]
    job = next((job for job in jobs if _is_job(cited, job)), None)
    if not job:
        problems.append(_refused("cargo", extracted.cargo, texts))
    elif not any(_job_spans(text.words, job, levels) for text in texts):
        problems.append(Problem(campo="cargo", motivo="ausente"))

    cited_level = [word for word in _words(extracted.nivel or "") if word != "nivel"]
    nivel = _level_of(cited_level[0], levels) if len(cited_level) == 1 else None
    if not nivel:
        problems.append(_refused("nivel", extracted.nivel, texts))
    elif not any(
        _level_of(word, levels) == nivel and not any(i in span for span in found)
        for text, found in zip(texts, spans)
        for i, word in enumerate(text.words)
    ):
        problems.append(Problem(campo="nivel", motivo="ausente"))

    if problems:
        return problems
    return StructuredRequest(
        tipo="admissao", pessoa=written, email=email,
        time=team["id"], cargo=job["id"], nivel=nivel,
        gestor={key: team["gestor"][key] for key in ("nome", "email")},
    )


_LABELS = {
    "tipo": "se é uma admissão ou um desligamento",
    "pessoa": "o nome completo da pessoa (nome e sobrenome)",
    "time": "o time",
    "cargo": "o cargo",
    "nivel": "o nível",
}


def _describe(problem: Problem) -> str:
    if problem.motivo == "em_uso":
        return (
            f"o nome a registrar (o e-mail corporativo {problem.valor} "
            "já pertence a um colaborador ativo)"
        )
    if problem.motivo == "inexistente":
        return f"{_LABELS[problem.campo]} (“{problem.valor}” não existe no diretório)"
    return _LABELS[problem.campo]


def question_for(problems: list[Problem], pessoa: str | None) -> str:
    """One question in PT-BR covering every problem."""
    *head, last = [_describe(problem) for problem in problems]
    items = f"{', '.join(head)} e {last}" if head else last
    subject = f"Sobre o pedido de {pessoa}: pode" if pessoa else "Pode"
    return f"{subject} informar {items}?"
