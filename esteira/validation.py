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
_DISMISSAL_TERMS = ("deslig", "demiss", "demit", "rescis", "dispens")
_OFFBOARDING_TERMS = (*_DISMISSAL_TERMS, "said", "sair", "sai", "encerr", "revog")
_HIRING_TERMS = ("admiss", "admit", "contrat")
_ADMISSION_TERMS = (*_HIRING_TERMS, "entra", "comec", "inici")
_CONTRACT_NOUNS = {"contrato", "contratos"}  # a document, not a hiring
_TEAM_PREFIXES = {"time", "equipe", "squad", "area", "setor", "departamento"}
_TEAM_MARKERS = _TEAM_PREFIXES | {"em", "no", "na", "para", "pro", "pra"}
_TEAM_FILLERS = {"o", "a", "de", "do", "da"}
_TITLES = {"sr", "sra", "dr", "dra"}
_ARTICLES = {"o", "a", "os", "as", "um", "uma"}
_REQUEST_WORDS = {
    "admissao", "admitir", "contratacao", "contratar", "contratamos", "desligamento",
    "desligar", "demissao", "nova", "novo", "nome", "colaborador", "colaboradora",
    "funcionario", "funcionaria",
}
# Words that may stand next to a name without being part of it.
_NOT_NAME = _REQUEST_WORDS | _CONNECTORS | _ARTICLES | _TITLES
# Ignored inside a job title ("engenheiro(a)") and in the value that cites it.
_JOB_FILLERS = _CONNECTORS | {"a", "o"}
_JOB_LABELS = {"cargo", "funcao", "vaga", "nivel"}
_PUNCTUATION = re.compile("[,.;:!?()\\[\\]\"|/\n\u2013\u2014]| - ")
_NAME_GAP = re.compile("[ \t]+|[-'\u2019]")
_ADDRESS = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")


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
    removed: bool = False  # part of an address, the person's name or a job title


@dataclass
class _Segment:
    text: str
    words: list[_Word]
    addresses: set[str]


def _strip_accents(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text.lower())
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def _segment(text: str) -> _Segment:
    text = unicodedata.normalize("NFC", text)
    addresses = list(_ADDRESS.finditer(text))
    words, previous = [], 0
    for match in re.finditer(r"\w+", text):
        gap = text[previous : match.start()]
        # The words of an e-mail address are never read as a name, team or level.
        inside = any(a.start() <= match.start() < a.end() for a in addresses)
        words.append(_Word(_strip_accents(match[0]), match.start(), match.end(), gap, inside))
        previous = match.end()
    return _Segment(text, words, {a[0].lower() for a in addresses})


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
        if w.norm not in _JOB_FILLERS and not _level_of(w.norm, levels)
    ]
    spans = []
    for start in range(len(kept) - len(wanted) + 1):
        window = kept[start : start + len(wanted)]
        if all(_same_job_word(words[i].norm, t) for i, t in zip(window, wanted)):
            spans.append(range(window[0], window[-1] + 1))
    return spans


def _cited_job(value: str, jobs: list[dict], levels: list[str]) -> dict | None:
    """The catalog job the cited value names, with only labels and levels around it."""
    words = _segment(value).words
    content = [
        i for i, w in enumerate(words)
        if w.norm not in _JOB_FILLERS | _JOB_LABELS and not _level_of(w.norm, levels)
    ]
    for job in jobs:
        for span in _job_spans(words, job, levels):
            if content and span.start == content[0] and span.stop == content[-1] + 1:
                return job
    return None


def _is_known(word: _Word, known: set[str], levels: list[str]) -> bool:
    """A job or team word, a team marker or a level: never part of a name."""
    return _fold(word.norm) in known or _level_of(word.norm, levels) is not None


def _capitalized(segment: _Segment, word: _Word) -> bool:
    # In an all-caps text capitalization says nothing.
    return not segment.text.isupper() and segment.text[word.start].isupper()


def _written(segment: _Segment, found: range) -> str:
    return segment.text[segment.words[found.start].start : segment.words[found.stop - 1].end]


def _continues_after(
    segment: _Segment, name: range, job_words: set[int], known: set[str], levels: list[str]
) -> bool:
    words, after = segment.words, name.stop
    if after >= len(words) or words[after].removed or not _NAME_GAP.fullmatch(words[after].gap):
        return False
    if words[after].norm in ("junior", "jr"):
        return True
    last = after
    while last < len(words) and words[last].norm in _CONNECTORS:
        last += 1
    if last >= len(words) or not all(
        _NAME_GAP.fullmatch(w.gap) for w in words[after + 1 : last + 1]
    ):
        return False
    if last in job_words or _is_known(words[last], known, levels):
        return False
    if _capitalized(segment, words[last]):
        return True
    lowercase = segment.text.isupper() or _written(segment, name).islower()
    return lowercase and last > after and words[last - 1].norm in ("da", "do", "dos", "das")


def _starts_before(segment: _Segment, name: range, known: set[str], levels: list[str]) -> bool:
    words, before = segment.words, name.start - 1
    if before < 0 or not _NAME_GAP.fullmatch(words[name.start].gap):
        return False
    word = words[before]
    return (
        _capitalized(segment, word)
        and word.norm not in _NOT_NAME
        and not _is_known(word, known, levels)
    )


def _name_occurrences(words: list[_Word], norms: list[str]) -> list[range]:
    """Occurrences with nothing but spaces, hyphens or apostrophes between the words."""
    return [
        found
        for found in _occurrences(words, norms)
        if all(_NAME_GAP.fullmatch(words[i].gap) for i in found[1:])
    ]


def _cited_name(value: str, jobs: list[dict]) -> list[str]:
    """Tokens of the cited name without its title, or none when it is not a name."""
    norms = _norms(value)
    while norms and norms[0] in _TITLES:
        norms = norms[1:]
    job_words = {_fold(n) for job in jobs for n in _norms(job["nome"]) if n not in _CONNECTORS}
    foreign = any(n in _REQUEST_WORDS | _TEAM_MARKERS or _fold(n) in job_words for n in norms)
    return [] if foreign else norms


def _take_person(
    segments: list[_Segment], norms: list[str], jobs: list[dict], teams: list[dict],
    levels: list[str],
) -> str | None:
    """Removes the name and every job title from the texts.

    Returns the name as HR wrote it, or None when it is missing or cut short.
    A cut in one text is cleared only by a later answer that is just the name.
    """
    catalog_words = (n for entry in (*jobs, *teams) for n in _norms(entry["nome"]))
    known = {
        _fold(n)
        for n in (*catalog_words, *_TEAM_PREFIXES, "empresa")
        if n not in _CONNECTORS
    }
    written, cut = None, False
    for segment in segments:
        words = segment.words
        spans = [span for job in jobs for span in _job_spans(words, job, levels)]
        job_words = {i for span in spans for i in span}
        occurrences = _name_occurrences(words, norms)
        name_words = {i for found in occurrences for i in found}
        if any(
            _continues_after(segment, found, job_words, known, levels)
            or _starts_before(segment, found, known, levels)
            for found in occurrences
        ):
            written, cut = None, True
        elif occurrences:
            allowed = _NOT_NAME | {"completo", "completa"}
            only_name = all(i in name_words or w.norm in allowed for i, w in enumerate(words))
            if not cut or only_name:
                written, cut = " ".join(_written(segment, occurrences[-1]).split()), False
        for found in occurrences:
            # "Sr. Fulano" is a title, not a level.
            before = found.start - 1
            if before >= 0 and words[before].norm in ("sr", "sra"):
                if re.fullmatch(r"[\s.]+", words[found.start].gap):
                    words[before].removed = True
        for i in name_words | job_words:
            if i in name_words or not _level_of(words[i].norm, levels):
                words[i].removed = True
    return written


def _stands_alone(segment: _Segment, found: range, around: set[str]) -> bool:
    """A whole stretch between punctuation, not closed by a colon ("Dados: ...")."""
    words, first, last = segment.words, found.start, found.stop - 1
    while first > 0 and not _PUNCTUATION.search(words[first].gap) and words[first - 1].norm in around:
        first -= 1
    while (
        last + 1 < len(words)
        and not _PUNCTUATION.search(words[last + 1].gap)
        and words[last + 1].norm in around
    ):
        last += 1
    if segment.text[words[last].end :].lstrip().startswith(":"):
        return False
    opens = first == 0 or _PUNCTUATION.search(words[first].gap)
    closes = last == len(words) - 1 or _PUNCTUATION.search(words[last + 1].gap)
    return bool(opens and closes)


def _team_grounded(segment: _Segment, norms: list[str], around: set[str]) -> bool:
    """The team needs a marker or a capital after do/da/de, or to stand alone."""
    words = segment.words
    for found in _occurrences(words, norms):
        before = found.start - 1
        if (
            before >= 0
            and words[before].norm in ("de", "do", "da")
            and _capitalized(segment, words[found.start])
        ):
            return True
        while before >= 0 and words[before].norm in _TEAM_FILLERS:
            before -= 1
        if before >= 0 and not words[before].removed and words[before].norm in _TEAM_MARKERS:
            return True
        if _stands_alone(segment, found, around):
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


def _mentions(segments: list[_Segment], terms: tuple[str, ...]) -> bool:
    return any(
        w.norm.startswith(terms) and w.norm not in _CONTRACT_NOUNS
        for s in segments
        for w in s.words
    )


def _settled_type(answers: list[_Segment]) -> str | None:
    """The type named by the most recent answer that names only one of the two."""
    for segment in reversed(answers):
        dismissal = _mentions([segment], _DISMISSAL_TERMS)
        if dismissal != _mentions([segment], _HIRING_TERMS):
            return "desligamento" if dismissal else "admissao"
    return None


async def _named_by_address(answers: list[_Segment], norms: list[str]) -> str | None:
    """An answer that is only the address of the cited person also identifies them."""
    for segment in answers:
        address = segment.text.strip(" .<>\n").lower()
        if address in segment.addresses:
            employee = await find_employee(address)
            if employee and _norms(employee["nome"]) == norms:
                return address
    return None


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
    cited_person = (extracted.pessoa or "").strip()
    norms = [] if "@" in cited_person else _cited_name(cited_person, jobs)
    pessoa = _take_person(segments, norms, jobs, await list_teams(), levels)

    settled = _settled_type(segments[1:])
    if settled:
        offboarding = tipo == settled == "desligamento"
        admission = tipo == settled == "admissao"
    else:
        offboarding = (
            tipo == "desligamento"
            and _mentions(segments, _OFFBOARDING_TERMS)
            and not _mentions(segments[:1], _HIRING_TERMS)
        )
        admission = tipo == "admissao" and (
            not _mentions(segments, _DISMISSAL_TERMS) or _mentions(segments, _ADMISSION_TERMS)
        )
    if not (admission or offboarding):
        unknown = tipo not in ("", "admissao", "desligamento")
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
        # An address is accepted as the person only here.
        if any(cited_person.lower() in s.addresses for s in segments):
            pessoa = cited_person
        pessoa = pessoa or await _named_by_address(segments[1:], norms)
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
        name = _norms(found["nome"])
        around = _CONNECTORS | _ARTICLES
        if _team_grounded(segments[0], name, set()) or any(
            _team_grounded(s, name, around) for s in segments[1:]
        ):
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
