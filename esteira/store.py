"""var/esteira.db: requests, accesses, failures and audit trail."""

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Literal

from esteira.config import STORE_DB_PATH
from esteira.models import Access

_SCHEMA = """
CREATE TABLE IF NOT EXISTS pedidos (
    pedido_id TEXT PRIMARY KEY,
    situacao TEXT NOT NULL,
    pendencia TEXT,
    pedido TEXT
);
CREATE TABLE IF NOT EXISTS acessos (
    pedido_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    sistema TEXT NOT NULL,
    recurso TEXT NOT NULL,
    UNIQUE (pedido_id, kind, sistema, recurso)
);
CREATE TABLE IF NOT EXISTS falhas (
    pedido_id TEXT NOT NULL,
    sistema TEXT NOT NULL,
    recurso TEXT NOT NULL,
    erro TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS trilha (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pedido_id TEXT NOT NULL,
    horario TEXT NOT NULL,
    etapa TEXT NOT NULL,
    detalhe TEXT NOT NULL
);
"""

_REQUEST_FIELDS = ("tipo", "pessoa", "time", "cargo", "nivel")


@contextmanager
def _connect() -> Iterator[sqlite3.Connection]:
    """Open a connection, commit on success and always close it."""
    conn = sqlite3.connect(STORE_DB_PATH, timeout=5)  # busy_timeout 5000 ms
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def _dumps(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False)


def _require_row(cursor: sqlite3.Cursor, pedido_id: str) -> None:
    if cursor.rowcount != 1:
        raise LookupError(f"Pedido inexistente: {pedido_id}")


def create_schema() -> None:
    with _connect() as conn:
        conn.execute("PRAGMA journal_mode=WAL")  # persisted in the database file
        conn.executescript(_SCHEMA)


def create_request(pedido_id: str) -> None:
    with _connect() as conn:
        conn.execute(
            "INSERT INTO pedidos (pedido_id, situacao) VALUES (?, 'aguardando_resposta')",
            (pedido_id,),
        )


def set_structured(pedido_id: str, pedido: dict) -> None:
    with _connect() as conn:
        cursor = conn.execute(
            "UPDATE pedidos SET pedido = ? WHERE pedido_id = ?", (_dumps(pedido), pedido_id)
        )
    _require_row(cursor, pedido_id)


def add_access(pedido_id: str, kind: Literal["criado", "revogado"], access: Access) -> None:
    with _connect() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO acessos VALUES (?, ?, ?, ?)",
            (pedido_id, kind, access.sistema, access.recurso),
        )


def add_failure(pedido_id: str, access: Access, erro: str) -> None:
    with _connect() as conn:
        conn.execute(
            "INSERT INTO falhas VALUES (?, ?, ?, ?)",
            (pedido_id, access.sistema, access.recurso, erro),
        )


def has_failure(pedido_id: str) -> bool:
    with _connect() as conn:
        row = conn.execute("SELECT 1 FROM falhas WHERE pedido_id = ? LIMIT 1", (pedido_id,)).fetchone()
    return row is not None


def get_failures(pedido_id: str) -> list[dict]:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT sistema, recurso, erro FROM falhas WHERE pedido_id = ? ORDER BY rowid",
            (pedido_id,),
        ).fetchall()
    return [{"sistema": s, "recurso": r, "erro": e} for s, r, e in rows]


def set_status(pedido_id: str, situacao: str, pendencia: dict | None) -> None:
    with _connect() as conn:
        cursor = conn.execute(
            "UPDATE pedidos SET situacao = ?, pendencia = ? WHERE pedido_id = ?",
            (situacao, None if pendencia is None else _dumps(pendencia), pedido_id),
        )
    _require_row(cursor, pedido_id)


def claim_pending(pedido_id: str, pendencia_id: str) -> bool:
    """Clear the pending item if it is still the given one. True for a single caller."""
    with _connect() as conn:
        cursor = conn.execute(
            "UPDATE pedidos SET pendencia = NULL "
            "WHERE pedido_id = ? AND json_extract(pendencia, '$.id') = ?",
            (pedido_id, pendencia_id),
        )
    return cursor.rowcount == 1


def get_request(pedido_id: str) -> dict | None:
    with _connect() as conn:
        conn.execute("BEGIN")  # both reads see the same snapshot
        row = conn.execute(
            "SELECT situacao, pendencia, pedido FROM pedidos WHERE pedido_id = ?", (pedido_id,)
        ).fetchone()
        if row is None:
            return None
        accesses = conn.execute(
            "SELECT kind, sistema, recurso FROM acessos WHERE pedido_id = ? ORDER BY rowid",
            (pedido_id,),
        ).fetchall()
    situacao, pendencia, pedido = row
    if pedido is not None:
        stored = json.loads(pedido)
        pedido = {field: stored.get(field) for field in _REQUEST_FIELDS}
    acessos: dict[str, list[dict]] = {"criados": [], "revogados": []}
    for kind, sistema, recurso in accesses:
        acessos[f"{kind}s"].append({"sistema": sistema, "recurso": recurso})
    return {
        "pedido_id": pedido_id,
        "situacao": situacao,
        "pendencia": None if pendencia is None else json.loads(pendencia),
        "pedido": pedido,
        "acessos": acessos,
    }


def add_trail(pedido_id: str, etapa: str, detalhe: dict) -> None:
    horario = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    with _connect() as conn:
        conn.execute(
            "INSERT INTO trilha (pedido_id, horario, etapa, detalhe) VALUES (?, ?, ?, ?)",
            (pedido_id, horario, etapa, _dumps(detalhe)),
        )


def get_trail(pedido_id: str) -> list[dict]:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT horario, etapa, detalhe FROM trilha WHERE pedido_id = ? ORDER BY id", (pedido_id,)
        ).fetchall()
    return [{"horario": h, "etapa": e, "detalhe": json.loads(d)} for h, e, d in rows]
