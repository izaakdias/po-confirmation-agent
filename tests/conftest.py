from __future__ import annotations

import json
from typing import Any

import pytest

from poagent.corpus import generate_corpus


@pytest.fixture(scope="session")
def corpus() -> dict[str, Any]:
    return generate_corpus(seed=20261222, per_scenario=5)


@pytest.fixture(scope="session")
def tiny_corpus() -> dict[str, Any]:
    return generate_corpus(seed=7, per_scenario=2)


def pick(corpus: dict[str, Any], scenario: str, index: int = 0) -> dict[str, Any]:
    """Pick the n-th unique email of a scenario from a corpus."""
    matches = [e for e in corpus["emails"] if e["scenario"] == scenario and e["delivery_role"] == "unique"]
    return matches[index]


def pos_for(corpus: dict[str, Any], po_numbers: list[str]) -> list[dict[str, Any]]:
    wanted = set(po_numbers)
    return [po for po in corpus["po_seed"] if po["po_number"] in wanted]


def po_for(corpus: dict[str, Any], po_number: str) -> dict[str, Any]:
    matches = [po for po in corpus["po_seed"] if po["po_number"] == po_number]
    assert matches, f"PO {po_number} not in seed"
    return matches[0]


def dump(data: Any) -> str:
    return json.dumps(data, sort_keys=True, ensure_ascii=False)
