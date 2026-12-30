"""Checks what the model extracted against HR's text and the directory.

A value counts only when HR's text (the request or one of the answers) grounds
it. Each of those texts is matched on its own, so no span crosses two of them.
"""

import re
import unicodedata
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel

from esteira.directory import find_employee, find_team, list_jobs, list_teams
from esteira.models import ExtractedRequest, StructuredRequest

_EMAIL_DOMAIN = "nimbus.dev"
_CONNECTORS = {"de", "do", "da", "dos", "das", "e"}
_LEVEL_ALIASES = {"jr": "junior", "pl": "pleno", "sr": "senior"}
_OFFBOARDING_TERMS = (
    "deslig", "demiss", "demit", "rescis", "said", "sair", "sai", "deix", "encerr", "revog",
)
_TEAM_PREFIXES = {"time", "equipe", "squad", "area"}
_TEAM_MARKERS = _TEAM_PREFIXES | {"em", "no", "na", "para", "pro", "pra"}
_TEAM_FILLERS = {"o", "a", "de", "do", "da"}
_TITLES = {"sr", "sra", "dr", "dra"}
_PUNCTUATION = re.compile("[,.;:!?()\\[\\]\"|/\n\u2013\u2014]| - ")
_NAME_GAP = re.compile(r"[ \t]+|[-']")


class Problem(BaseModel):
    campo: str
    motivo: Literal["ausente", "inexistente", "em_uso"]
    valor: str | None = None


@dataclass
class _Word:
    norm: str  # lowercase, no accents
    start: int
    end: int
    gap: str  # what separates it from the previous word
    removed: bool = False  # part of the person's name or of a job title


@dataclass
class _Segment:
    text: str
    words: list[_Word]


def _strip_accents(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text.lower())
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def _segment(text: str) -> _Segment:
    text = unicodedata.normalize("NFC", text)
    words, previous = [], 0
    for match in re.finditer(r"\w+", text):
        gap = text[previous : match.start()]
        words.append(_Word(_strip_accents(match[0]), match.start(), match.end(), gap))
        previous = match.end()
    return _Segment(text, words)


def _norms(value: str) -> list[str]:
    return [word.norm for word in _segment(value).words]


def _fold(token: str) -> str:
    """Drops gender and plural endings."""
    singular = token.removesuffix("s")
    return singular[:-1] if singular.endswith(("o", "a")) else singular


def _occurrences(words: list[_Word], norms: list[str]) -> list[range]:
    """Where the tokens appear contiguously among the words not yet removed."""
    size = len(norms)
    return [
        range(i, i + size)
        for i in range(len(words) - size + 1)
        if size and all(not w.removed and w.norm == n for w, n in zip(words[i : i + size], norms))
    ]


def _grounded(segments: list[_Segment], value: str) -> bool:
    return any(_occurrences(s.words, _norms(value)) for s in segments)


def _level_of(token: str, levels: list[str]) -> str | None:
    # Aliases are compared unfolded, so "sra" is never read as "sr".
    if token in _LEVEL_ALIASES:
        return _LEVEL_ALIASES[token]
    return {_fold(_strip_accents(level)): level for level in levels}.get(_fold(token))


def _same_job_word(token: str, job_token: str) -> bool:
    return _fold(token) == _fold(job_token) or (len(token) >= 3 and job_token.startswith(token))


def _job_spans(words: list[_Word], job: dict, levels: list[str]) -> list[range]:
    """Spans of a catalog job, looking past level words and connectors."""
    wanted = [t for t in _norms(job["nome"]) if t not in _CONNECTORS]
    kept = [
        i for i, w in enumerate(words)
        if w.norm not in _CONNECTORS and not _level_of(w.norm, levels)
    ]
    spans = []
    for start in range(len(kept) - len(wanted) + 1):
        window = kept[start : start + len(wanted)]
        if all(_same_job_word(words[i].norm, t) for i, t in zip(window, wanted)):
            spans.append(range(window[0], window[-1] + 1))
    return spans


def _cited_job(value: str, jobs: list[dict], levels: list[str]) -> dict | None:
    """The catalog job the cited value names, with nothing but level words around it."""
    words = _segment(value).words
    content = [
        i for i, w in enumerate(words)
        if w.norm not in _CONNECTORS and not _level_of(w.norm, levels)
    ]
    for job in jobs:
        for span in _job_spans(words, job, levels):
            if content and span.start == content[0] and span.stop == content[-1] + 1:
                return job
    return None


def _is_known(word: _Word, known: set[str], levels: list[str]) -> bool:
    """A job or team word, a team marker or a level: never part of a name."""
    return _fold(word.norm) in known or _level_of(word.norm, levels) is not None


def _continues_after(
    segment: _Segment, name: range, job_words: set[int], known: set[str], levels: list[str]
) -> bool:
    words, after = segment.words, name.stop
    if after >= len(words) or not _NAME_GAP.fullmatch(words[after].gap):
        return False
    word = words[after]
    if word.norm in ("junior", "jr"):
        return True
    if word.norm not in _CONNECTORS:
        return (
            segment.text[word.start].isupper()
            and after not in job_words
            and not _level_of(word.norm, levels)
        )
    last = after
    while last < len(words) and words[last].norm in _CONNECTORS:
        last += 1
    if last >= len(words) or not all(_NAME_GAP.fullmatch(w.gap) for w in words[after : last + 1]):
        return False
    if last in job_words or _is_known(words[last], known, levels):
        return False
    lowercase_name = segment.text[words[name.start].start : words[name.stop - 1].end].islower()
    return segment.text[words[last].start].isupper() or (
        lowercase_name and words[last - 1].norm in ("da", "do", "dos", "das")
    )


def _starts_before(segment: _Segment, name: range, known: set[str], levels: list[str]) -> bool:
    words, before = segment.words, name.start - 1
    # The first word of a sentence or segment is capitalized whatever it is.
    if before <= 0 or not _NAME_GAP.fullmatch(words[name.start].gap):
        return False
    word = words[before]
    return (
        not _PUNCTUATION.search(word.gap)
        and segment.text[word.start].isupper()
        and word.norm not in _TITLES
        and not _is_known(word, known, levels)
    )


def _take_person(
    segments: list[_Segment], name: str | None, jobs: list[dict], teams: list[dict], levels: list[str]
) -> str | None:
    """Removes the name and every job title from the texts.

    Returns the name as HR wrote it, or None when no occurrence holds it whole.
    """
    norms = _norms(name or "")
    catalog_words = (n for entry in (*jobs, *teams) for n in _norms(entry["nome"]))
    known = {_fold(n) for n in (*catalog_words, *_TEAM_PREFIXES) if n not in _CONNECTORS}
    written = None
    for segment in segments:
        words = segment.words
        spans = [span for job in jobs for span in _job_spans(words, job, levels)]
        job_words = {i for span in spans for i in span}
        for found in _occurrences(words, norms):
            truncated = _continues_after(segment, found, job_words, known, levels)
            if not truncated and not _starts_before(segment, found, known, levels):
                raw = segment.text[words[found.start].start : words[found.stop - 1].end]
                written = " ".join(raw.split())
            # "Sr. Fulano" is a title, not a level.
            before = found.start - 1
            if before >= 0 and words[before].norm in ("sr", "sra"):
                if re.fullmatch(r"[\s.]+", words[found.start].gap):
                    words[before].removed = True
            for i in found:
                words[i].removed = True
        for i in job_words:
            if not _level_of(words[i].norm, levels):
                words[i].removed = True
    return written


def _team_in_request(segment: _Segment, norms: list[str]) -> bool:
    """In the request, the team needs a marker before it or to stand alone."""
    words = segment.words
    for found in _occurrences(words, norms):
        before = found.start - 1
        while before >= 0 and words[before].norm in _TEAM_FILLERS:
            before -= 1
        if before >= 0 and not words[before].removed and words[before].norm in _TEAM_MARKERS:
            return True
        opens = found.start == 0 or _PUNCTUATION.search(words[found.start].gap)
        closes = found.stop == len(words) or _PUNCTUATION.search(words[found.stop].gap)
        if opens and closes:
            return True
    return False


def _strip_team_prefix(value: str) -> str:
    segment = _segment(value)
    words = segment.words
    if words and words[0].norm in _TEAM_PREFIXES:
        words = words[1:]
        if words and words[0].norm in ("de", "do", "da"):
            words = words[1:]
    return segment.text[words[0].start :].strip() if words else ""


def _refused(campo: str, value: str | None, segments: list[_Segment]) -> Problem:
    """A value that matched nothing: unknown if HR wrote it, otherwise missing."""
    if value and _grounded(segments, value):
        return Problem(campo=campo, motivo="inexistente", valor=value)
    return Problem(campo=campo, motivo="ausente")


def corporate_email(pessoa: str) -> str:
    names = [n for n in _norms(pessoa) if n not in _CONNECTORS]
    return f"{names[0]}.{names[-1]}@{_EMAIL_DOMAIN}"


async def validate_request(
    extracted: ExtractedRequest, request_text: str, answers: list[str]
) -> StructuredRequest | list[Problem]:
    """Returns the request with directory ids, or every problem found."""
    segments = [_segment(text) for text in (request_text, *answers)]
    tipo = _strip_accents((extracted.tipo or "").strip())
    catalog = await list_jobs()
    jobs, levels = catalog["cargos"], catalog["niveis"]
    pessoa = _take_person(segments, extracted.pessoa, jobs, await list_teams(), levels)

    offboarding = tipo == "desligamento" and any(
        w.norm.startswith(_OFFBOARDING_TERMS) for s in segments for w in s.words
    )
    if tipo != "admissao" and not offboarding:
        unknown = tipo not in ("", "desligamento")
        problems = [
            Problem(
                campo="tipo",
                motivo="inexistente" if unknown else "ausente",
                valor=extracted.tipo if unknown else None,
            )
        ]
        if not pessoa:
            problems += [
                Problem(campo=campo, motivo="ausente")
                for campo in ("pessoa", "time", "cargo", "nivel")
                if campo == "pessoa" or not getattr(extracted, campo)
            ]
        return problems

    if offboarding:
        if not pessoa:
            return [Problem(campo="pessoa", motivo="ausente")]
        employee = await find_employee(pessoa)
        if not employee:
            return [Problem(campo="pessoa", motivo="inexistente", valor=pessoa)]
        return StructuredRequest(
            tipo="desligamento", pessoa=employee["nome"], email=employee["email"],
            time=None, cargo=None, nivel=None, gestor=None,
        )

    problems = []

    # Admission needs first name and surname to build the e-mail.
    if pessoa and len([n for n in _norms(pessoa) if n not in _CONNECTORS]) < 2:
        pessoa = None
    email = corporate_email(pessoa) if pessoa else None
    if not pessoa:
        problems.append(Problem(campo="pessoa", motivo="ausente"))

    team = None
    team_name = _strip_team_prefix(extracted.time or "")
    found = await find_team(team_name) if team_name else None
    if not found:
        problems.append(_refused("time", team_name, segments))
    else:
        norms = _norms(found["nome"])
        request, replies = segments[0], segments[1:]
        if _team_in_request(request, norms) or any(_occurrences(s.words, norms) for s in replies):
            team = found
        else:
            problems.append(Problem(campo="time", motivo="ausente"))

    job = _cited_job(extracted.cargo or "", jobs, levels)
    if not job:
        # Job titles were removed from the segments, so look at the whole texts.
        whole = [_segment(s.text) for s in segments]
        problems.append(_refused("cargo", extracted.cargo, whole))
    elif not any(_job_spans(s.words, job, levels) for s in segments):
        problems.append(Problem(campo="cargo", motivo="ausente"))

    cited = {_level_of(n, levels) for n in _norms(extracted.nivel or "")} - {None}
    nivel = cited.pop() if len(cited) == 1 else None
    if not nivel:
        problems.append(_refused("nivel", extracted.nivel, segments))
    elif not any(
        not w.removed and _level_of(w.norm, levels) == nivel for s in segments for w in s.words
    ):
        problems.append(Problem(campo="nivel", motivo="ausente"))

    # The person comes before the other fields in the order of the question.
    if email and await find_employee(email):
        problems.insert(0, Problem(campo="pessoa", motivo="em_uso", valor=email))

    if problems:
        return problems
    return StructuredRequest(
        tipo="admissao", pessoa=pessoa, email=email,
        time=team["id"], cargo=job["id"], nivel=nivel,
        gestor={key: team["gestor"][key] for key in ("nome", "email")},
    )


_LABELS = {
    "tipo": "se é uma admissão ou um desligamento",
    "pessoa": "o nome completo da pessoa",
    "time": "o time",
    "cargo": "o cargo",
    "nivel": "o nível",
}


def _describe(problem: Problem) -> str:
    campo, valor = problem.campo, problem.valor
    if problem.motivo == "ausente":
        return f"Informe {_LABELS[campo]}."
    if problem.motivo == "em_uso":
        return (
            f"O e-mail corporativo {valor} já pertence a um colaborador ativo. "
            "Informe o nome completo da pessoa como deve ser cadastrado."
        )
    if campo == "tipo":
        return f'Não atendemos pedidos do tipo "{valor}". Informe {_LABELS[campo]}.'
    if campo == "pessoa":
        return f'Não encontrei "{valor}" no diretório. Informe o nome completo ou o e-mail.'
    return f'Não encontrei {_LABELS[campo]} "{valor}" no diretório. Informe um valor válido.'


def question_for(problems: list[Problem], pessoa: str | None) -> str:
    """One question for HR covering every problem."""
    subject = f" de {pessoa}" if pessoa else ""
    return " ".join([f"Para seguir com o pedido{subject}:", *map(_describe, problems)])
