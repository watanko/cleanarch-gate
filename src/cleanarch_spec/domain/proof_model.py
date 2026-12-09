from dataclasses import dataclass

from cleanarch_spec.domain.model import Location


@dataclass(frozen=True, slots=True)
class Variable:
    symbol: str
    name: str
    sort: str
    labels: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Query:
    title: str
    assertion: str
    expected: str = "unsat"


@dataclass(frozen=True, slots=True)
class Proof:
    name: str
    family: str
    location: Location
    source_sha256: str
    variables: tuple[Variable, ...]
    queries: tuple[Query, ...]
