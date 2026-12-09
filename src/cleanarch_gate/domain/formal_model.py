from dataclasses import dataclass

from cleanarch_gate.domain.model import Location

Scalar = bool | int | str
State = tuple[Scalar, ...]


@dataclass(frozen=True, slots=True)
class Dimension:
    name: str
    sort: str
    values: tuple[Scalar, ...]
    labels: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Edge:
    before: State
    arguments: State
    after: State


@dataclass(frozen=True, slots=True)
class Action:
    name: str
    location: Location
    parameters: tuple[Dimension, ...]
    fair: bool
    edges: tuple[Edge, ...]


@dataclass(frozen=True, slots=True)
class Predicate:
    name: str
    location: Location
    kind: str
    accepts: tuple[State, ...]
    goal: str | None = None


@dataclass(frozen=True, slots=True)
class Machine:
    name: str
    location: Location
    fields: tuple[Dimension, ...]
    initializer: str
    initial: State
    actions: tuple[Action, ...]
    predicates: tuple[Predicate, ...]
    valuation_count: int
    source_sha256: str
