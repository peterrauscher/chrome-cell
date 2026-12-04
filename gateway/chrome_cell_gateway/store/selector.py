"""Equality-based Kubernetes label selectors (`k=v`, `k==v`, `k!=v`, `k`, `!k`).

The API server filters list and watch by selector; the gateway also needs to check single pods
it GETs by name, so a session id can never make it touch a pod outside the cell set.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass

_KEY = re.compile(r"^([A-Za-z0-9][-A-Za-z0-9_.]*/)?[A-Za-z0-9]([-A-Za-z0-9_.]*[A-Za-z0-9])?$")
_VALUE = re.compile(r"^([A-Za-z0-9]([-A-Za-z0-9_.]*[A-Za-z0-9])?)?$")


@dataclass(frozen=True, slots=True)
class _Requirement:
    key: str
    op: str  # "=", "!=", "exists", "!exists"
    value: str = ""

    def matches(self, labels: Mapping[str, str]) -> bool:
        match self.op:
            case "=":
                return labels.get(self.key) == self.value
            case "!=":
                return labels.get(self.key) != self.value
            case "exists":
                return self.key in labels
            case _:
                return self.key not in labels


@dataclass(frozen=True, slots=True)
class LabelSelector:
    text: str
    requirements: tuple[_Requirement, ...]

    @classmethod
    def parse(cls, text: str) -> LabelSelector:
        """Raises ValueError for anything but the equality-based subset."""
        requirements = []
        for raw in text.split(","):
            term = raw.strip()
            if not term:
                raise ValueError(f"empty term in selector {text!r}")
            requirements.append(_parse_term(term))
        return cls(text=text.strip(), requirements=tuple(requirements))

    def matches(self, labels: Mapping[str, str]) -> bool:
        return all(r.matches(labels) for r in self.requirements)

    def __str__(self) -> str:
        return self.text


def _parse_term(term: str) -> _Requirement:
    for op, symbol in (("!=", "!="), ("=", "=="), ("=", "=")):
        key, found, value = term.partition(symbol)
        if found:
            key, value = key.strip(), value.strip()
            _check(key, value, term)
            return _Requirement(key, op, value)
    if term.startswith("!"):
        key = term[1:].strip()
        _check(key, "", term)
        return _Requirement(key, "!exists")
    _check(term, "", term)
    return _Requirement(term, "exists")


def _check(key: str, value: str, term: str) -> None:
    if not _KEY.match(key) or not _VALUE.match(value) or len(value) > 63:
        raise ValueError(f"unsupported selector term {term!r}")
