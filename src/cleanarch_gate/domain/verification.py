from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Operation:
    target: str
    mode: str
    ports: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Transaction:
    target: str
    implementation: str
    invoke: str
    tables: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class RelationCase:
    command: str
    allow: bool
    bindings: dict[str, str]


@dataclass(frozen=True, slots=True)
class Conformance:
    target: str
    model: str
    seed: str
    invoke: str
    table: str
    key: str
    binding: str
    column: str
    value: str
    cases: tuple[RelationCase, ...]


@dataclass(frozen=True, slots=True)
class Migration:
    previous: int
    current: int
    previous_sha256: str
    legacy_write: str
    current_write: str
    read: str


@dataclass(frozen=True, slots=True)
class Rule:
    name: str
    target: str
    evidence: str
    reference: str


@dataclass(frozen=True, slots=True)
class VerificationPlan:
    ports: dict[str, str]
    operations: tuple[Operation, ...]
    transactions: tuple[Transaction, ...]
    conformance: tuple[Conformance, ...]
    migration: Migration
    rules: tuple[Rule, ...]
    scripts: tuple[str, ...]
