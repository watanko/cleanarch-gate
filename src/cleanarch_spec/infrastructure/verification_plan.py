import hashlib
import keyword
import re
import tomllib
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TypeVar

from cleanarch_spec.domain.verification import (
    Conformance,
    Migration,
    Operation,
    RelationCase,
    Rule,
    Transaction,
    VerificationPlan,
)
from cleanarch_spec.infrastructure.project import ConfigError

T = TypeVar("T")
MAX_SCRIPTS = 30


def load_verification_plan(root: Path, required: bool) -> VerificationPlan | None:
    file = root / "verification.toml"
    if not file.exists() and not file.is_symlink() and not required:
        return None
    try:
        value = tomllib.loads(_read(file))
        _keys(
            value, "version ports operations transactions conformance migration rules"
        )
        if type(value["version"]) is not int or value["version"] != 1:
            raise ValueError("Use verification manifest version 1.")
        raw_ports = _table(value["ports"])
        ports = {
            _qualified(name): _choice(effect, {"read", "write", "atomic"})
            for name, effect in raw_ports.items()
        }
        operations = _items(value, "operations", _operation)
        transactions = _items(value, "transactions", _transaction)
        conformance = _items(value, "conformance", _conformance)
        rules = _items(value, "rules", _rule)
        migration = _migration(_table(value["migration"]))
        scripts = _scripts(root / "migrations", migration)
        return VerificationPlan(
            ports, operations, transactions, conformance, migration, rules, scripts
        )
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ConfigError(f"verification.toml: {exc}") from exc


def _read(path: Path) -> str:
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 256_000:
        raise ValueError(f"Use a regular UTF-8 file of at most 256 KB at {path.name}.")
    return path.read_bytes().decode("utf-8")


def _table(value: object) -> dict[str, object]:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise ValueError("Use a TOML table.")
    return value


def _keys(table: Mapping[str, object], expected: str) -> None:
    keys = set(expected.split())
    if table.keys() != keys:
        raise ValueError(
            f"Expected fields {expected}. Unmatched: {sorted(table.keys() ^ keys)}."
        )


def _items(
    table: Mapping[str, object], key: str, parse: Callable[[dict[str, object]], T]
) -> tuple[T, ...]:
    value = table[key]
    if not isinstance(value, list) or not value or len(value) > 200:
        raise ValueError(f"Declare 1 to 200 {key} entries.")
    return tuple(parse(_table(item)) for item in value)


def _identifier(value: object) -> str:
    if (
        not isinstance(value, str)
        or not value.isascii()
        or not value.isidentifier()
        or keyword.iskeyword(value)
        or value.startswith("_")
    ):
        raise ValueError(f"Use a public ASCII identifier: {value!r}.")
    return value


def _qualified(value: object) -> str:
    if not isinstance(value, str) or "." not in value:
        raise ValueError(f"Use a qualified public name: {value!r}.")
    return ".".join(_identifier(part) for part in value.split("."))


def _choices(
    value: object, parse: Callable[[object], str], *, empty: bool = False
) -> tuple[str, ...]:
    if not isinstance(value, list) or (not value and not empty):
        raise ValueError("Use an array of distinct names.")
    names = tuple(parse(item) for item in value)
    if len(names) != len(set(names)):
        raise ValueError("Declare each entry once.")
    return names


def _choice(value: object, allowed: set[str]) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise ValueError(f"Expected one of {sorted(allowed)}, got {value!r}.")
    return value


def _operation(table: dict[str, object]) -> Operation:
    _keys(table, "target mode ports")
    return Operation(
        _qualified(table["target"]),
        _choice(table["mode"], {"read-only", "single-write", "transactional"}),
        _choices(table["ports"], _qualified, empty=True),
    )


def _transaction(table: dict[str, object]) -> Transaction:
    _keys(table, "target implementation invoke tables")
    names = _choices(table["tables"], _identifier)
    if len(names) < 2:
        raise ValueError("An atomic outbox contract must observe at least two tables.")
    return Transaction(
        _qualified(table["target"]),
        _qualified(table["implementation"]),
        _qualified(table["invoke"]),
        names,
    )


def _case(table: dict[str, object]) -> RelationCase:
    _keys(table, "command allow bindings")
    allow = table["allow"]
    if not isinstance(allow, bool):
        raise TypeError("Set allow to true or false.")
    bindings = {}
    for name, value in _table(table["bindings"]).items():
        if not isinstance(value, str) or not re.fullmatch(
            r"\$[A-Za-z][A-Za-z0-9_]*", value
        ):
            raise ValueError("Bind a case argument to a named Alloy skolem.")
        bindings[_identifier(name)] = value
    if not bindings:
        raise ValueError("Bind at least one Alloy atom per case.")
    return RelationCase(_identifier(table["command"]), allow, bindings)


def _conformance(table: dict[str, object]) -> Conformance:
    _keys(table, "target model seed invoke table key binding column value cases")
    cases = _items(table, "cases", _case)
    if {case.allow for case in cases} != {False, True} or len(
        {case.command for case in cases}
    ) != len(cases):
        raise ValueError(
            "Declare distinct Alloy commands with both allow and deny witnesses."
        )
    binding = _identifier(table["binding"])
    key = _identifier(table["key"])
    column = _identifier(table["column"])
    value = table["value"]
    if (
        key == column
        or not isinstance(value, str)
        or any(binding not in case.bindings for case in cases)
    ):
        raise ValueError(
            "Bind a distinct update column and a fixture key present in every Alloy case."
        )
    return Conformance(
        _qualified(table["target"]),
        _identifier(table["model"]) + ".als",
        _qualified(table["seed"]),
        _qualified(table["invoke"]),
        _identifier(table["table"]),
        key,
        binding,
        column,
        value,
        cases,
    )


def _rule(table: dict[str, object]) -> Rule:
    _keys(table, "name target evidence reference")
    kind = _choice(
        table["evidence"],
        {"test", "proof", "model", "transaction", "conformance", "migration"},
    )
    reference = table["reference"]
    return Rule(
        _identifier(table["name"]),
        _qualified(table["target"]),
        kind,
        _qualified(reference) if kind in {"test", "model"} else _identifier(reference),
    )


def _migration(table: dict[str, object]) -> Migration:
    _keys(table, "previous current previous-sha256 legacy-write current-write read")
    previous, current, digest = (
        table["previous"],
        table["current"],
        table["previous-sha256"],
    )
    if (
        type(previous) is not int
        or type(current) is not int
        or not 1 <= previous < current <= MAX_SCRIPTS
    ):
        raise ValueError(f"Require 1 <= previous < current <= {MAX_SCRIPTS}.")
    if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError("Pin the previous migration chain with its SHA-256.")
    return Migration(
        previous,
        current,
        digest,
        _qualified(table["legacy-write"]),
        _qualified(table["current-write"]),
        _qualified(table["read"]),
    )


def migration_digest(scripts: tuple[str, ...]) -> str:
    hashes = [hashlib.sha256(script.encode("utf-8")).digest() for script in scripts]
    return hashlib.sha256(b"".join(hashes)).hexdigest()


def _scripts(directory: Path, migration: Migration) -> tuple[str, ...]:
    expected = [f"{number:04d}.sql" for number in range(1, migration.current + 1)]
    if (
        directory.is_symlink()
        or not directory.is_dir()
        or sorted(path.name for path in directory.glob("*.sql")) != expected
    ):
        raise ValueError(
            "Provide a contiguous regular migrations/0001.sql sequence ending at current."
        )
    scripts = tuple(_read(directory / name) for name in expected)
    if migration_digest(scripts[: migration.previous]) != migration.previous_sha256:
        raise ValueError("Published migration hashes differ from previous-sha256.")
    return scripts
