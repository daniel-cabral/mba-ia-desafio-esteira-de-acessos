"""Accesses defined by dados/politica.json."""

import json
from typing import Literal

from esteira.config import POLICY_PATH
from esteira.models import Access, AccessPlan

# Policy key of each system's resource list.
_KEYS = {"github": "times_github", "chat": "canais", "nuvem": "papeis_nuvem"}


def _load() -> dict:
    return json.loads(POLICY_PATH.read_text(encoding="utf-8"))


def _merge(layers: list[dict], key: str) -> list[str]:
    return list(dict.fromkeys(item for layer in layers for item in layer.get(key, [])))


def plan_accesses(time: str, nivel: str) -> AccessPlan:
    policy = _load()
    layers = [policy["todos"], policy["por_time"][time], policy["por_nivel"][nivel]]
    plan = AccessPlan(comuns=[], sensiveis=[])
    if any(layer.get("email") for layer in layers):
        plan.comuns.append(Access(sistema="email", recurso="conta"))
    for sistema, key in _KEYS.items():
        sensitive = policy["sensiveis"].get(key, [])
        for recurso in _merge(layers, key):
            target = plan.sensiveis if recurso in sensitive else plan.comuns
            target.append(Access(sistema=sistema, recurso=recurso))
    return plan


def all_resources(sistema: Literal["github", "chat"]) -> list[str]:
    """Every resource the policy mentions for a system, used by offboarding."""
    policy = _load()
    layers = [policy["todos"], *policy["por_time"].values(), *policy["por_nivel"].values()]
    return _merge(layers, _KEYS[sistema])
