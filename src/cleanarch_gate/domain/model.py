from dataclasses import dataclass


@dataclass(frozen=True, order=True, slots=True)
class Location:
    path: str
    line: int = 1
    column: int = 1


@dataclass(frozen=True, order=True, slots=True)
class Diagnostic:
    location: Location
    code: str
    message: str


@dataclass(frozen=True, slots=True)
class ImportRef:
    location: Location
    module: str
    member: str | None = None
    level: int = 0


@dataclass(frozen=True, slots=True)
class Module:
    name: str
    is_package: bool
    imports: tuple[ImportRef, ...]
    exports: frozenset[str] = frozenset()
