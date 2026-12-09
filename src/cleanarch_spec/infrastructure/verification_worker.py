import io
import json
import sqlite3
import sys
import unittest
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier
from types import FrameType, ModuleType
from typing import Any

Resolver = Callable[[str], ModuleType]


class ContractFailure(ValueError):
    pass


class InjectedFailure(Exception):
    pass


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ContractFailure(message)


def _fixture(reference: str, load: Resolver) -> Callable[..., Any]:
    module, _, name = reference.rpartition(".")
    return getattr(load(module), name)


def _observe(
    call: Callable[[], Any],
    targets: set[str],
    *,
    within: str | None = None,
) -> Any:
    seen = set()

    def trace(frame: FrameType, event: str, arg: object) -> None:
        if event == "call":
            name = f"{frame.f_globals.get('__name__')}.{frame.f_code.co_qualname}"
            if name in targets and (within is None or _on_stack(frame.f_back, within)):
                seen.add(name)

    previous = sys.getprofile()
    sys.setprofile(trace)
    try:
        return call()
    finally:
        sys.setprofile(previous)
        _require(
            seen == targets,
            f"Fixture did not invoke the registered Python path: {sorted(targets - seen)}.",
        )


def _on_stack(frame: FrameType | None, expected: str) -> bool:
    while frame is not None:
        if f"{frame.f_globals.get('__name__')}.{frame.f_code.co_qualname}" == expected:
            return True
        frame = frame.f_back
    return False


def _migrate(path: Path, scripts: list[str], target: int) -> None:
    with closing(sqlite3.connect(path)) as database:
        version = database.execute("PRAGMA user_version").fetchone()[0]
        _require(
            0 <= version <= target <= len(scripts),
            f"Invalid migration path {version} → {target}.",
        )
        database.execute("PRAGMA foreign_keys = ON")
        for number in range(version + 1, target + 1):
            first = True

            def authorize(
                action: int,
                name: str | None,
                _: str | None,
                schema: str | None,
                source: str | None,
            ) -> int:
                nonlocal first
                if action == sqlite3.SQLITE_TRANSACTION and first and name == "BEGIN":
                    first = False
                    return sqlite3.SQLITE_OK
                if action in {
                    sqlite3.SQLITE_TRANSACTION,
                    sqlite3.SQLITE_ATTACH,
                    sqlite3.SQLITE_DETACH,
                    sqlite3.SQLITE_PRAGMA,
                    sqlite3.SQLITE_SAVEPOINT,
                }:
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            database.set_authorizer(authorize)
            try:
                database.executescript(
                    "BEGIN IMMEDIATE;\n" + scripts[number - 1] + "\n;"
                )
                _require(
                    database.in_transaction,
                    f"Migration {number} must leave the framework transaction active.",
                )
            finally:
                database.set_authorizer(None)
            database.execute(f"PRAGMA user_version = {number}")
            database.commit()
        _require(
            database.execute("PRAGMA integrity_check").fetchall() == [("ok",)],
            "SQLite integrity check failed.",
        )
        _require(
            not database.execute("PRAGMA foreign_key_check").fetchall(),
            "SQLite foreign key check failed.",
        )


def _rows(path: Path, tables: list[str]) -> tuple[list[tuple[object, ...]], ...]:
    with closing(sqlite3.connect(path)) as connection:
        return tuple(
            sorted(connection.execute(f'SELECT * FROM "{table}"').fetchall(), key=repr)
            for table in tables
        )


def _atomic(
    root: Path, spec: dict[str, Any], scripts: list[str], load: Resolver
) -> list[str]:
    invoke = _fixture(spec["invoke"], load)
    targets = {spec["target"], spec["implementation"]}
    tables = spec["tables"]
    migration = len(scripts)
    evidence = []

    def run(path: Path, key: str, title: str, hook: Callable[[str], None]) -> str:
        return _observe(lambda: invoke(str(path), key, title, hook), targets)

    def ignore(checkpoint: str) -> None:
        pass

    for checkpoint in ("between_writes", "before_commit", "after_commit"):
        path = root / f"{checkpoint}.sqlite3"
        _migrate(path, scripts, migration)
        _require(
            not any(_rows(path, tables)), "Atomic contract tables must start empty."
        )

        def fail(at: str, *, expected: str = checkpoint) -> None:
            if at == expected:
                raise InjectedFailure(at)

        try:
            run(path, "same-key", "original title", fail)
        except InjectedFailure as error:
            _require(
                str(error) == checkpoint, f"Reached the wrong fault boundary: {error}."
            )
        else:
            raise ContractFailure(
                f"Fault at {checkpoint} was not surfaced to the caller."
            )
        original = _rows(path, tables)
        expected_count = 1 if checkpoint == "after_commit" else 0
        _require(
            all(len(rows) == expected_count for rows in original),
            f"{checkpoint}: expected {expected_count} row(s) in each table, saw {[len(rows) for rows in original]}.",
        )
        result = run(path, "same-key", "original title", ignore)
        retried = _rows(path, tables)
        _require(
            result == "original title" and all(len(rows) == 1 for rows in retried),
            f"{checkpoint}: retry must return the original title with one row per table.",
        )
        if expected_count:
            _require(original == retried, "A retry changed already-committed effects.")
        evidence.append(checkpoint)

    path = root / "competing.sqlite3"
    _migrate(path, scripts, migration)
    barrier = Barrier(2, timeout=5)

    def compete() -> str:
        barrier.wait()
        return run(path, "competing-key", "parallel title", ignore)

    with ThreadPoolExecutor(max_workers=2) as executor:
        first, second = executor.submit(compete), executor.submit(compete)
        results = [first.result(timeout=12), second.result(timeout=12)]
    committed = _rows(path, tables)
    _require(
        results == ["parallel title", "parallel title"]
        and all(len(rows) == 1 for rows in committed),
        "Two connections racing with the same request must return one committed outcome.",
    )
    evidence.append("duplicate_race")
    try:
        run(path, "competing-key", "different payload", ignore)
    except ValueError as exc:
        if isinstance(exc, ContractFailure):
            raise
    else:
        raise ContractFailure(
            "Reusing a request key with a different payload must return a conflict."
        )
    _require(
        _rows(path, tables) == committed,
        "A conflicting request changed committed effects.",
    )
    evidence.append("conflicting_payload")
    _require(
        run(path, "distinct-key", "separate title", ignore) == "separate title",
        "A distinct request must create a separate outcome.",
    )
    _require(
        all(len(rows) == 2 for rows in _rows(path, tables)),
        "A separate request did not commit both effects.",
    )
    evidence.append("distinct_request")
    return evidence


def _conformance(
    root: Path,
    spec: dict[str, Any],
    scripts: list[str],
    witnesses: dict[str, Any],
    load: Resolver,
) -> list[dict[str, object]]:
    seed = _fixture(spec["seed"], load)
    invoke = _fixture(spec["invoke"], load)
    evidence = []
    for index, case in enumerate(spec["cases"]):
        instance = witnesses.get(spec["model"], {}).get(case["command"])
        _require(
            isinstance(instance, dict),
            f"Alloy did not provide a satisfiable instance for {case['command']}.",
        )
        bindings = {}
        for name, variable in case["bindings"].items():
            binding = instance["skolems"].get(variable, {})
            rows = binding.get("data")
            _require(
                binding.get("arity") == 1
                and isinstance(rows, list)
                and len(rows) == 1
                and isinstance(rows[0], list)
                and len(rows[0]) == 1
                and isinstance(rows[0][0], str),
                f"{case['command']}: {variable} must identify one Alloy atom.",
            )
            bindings[name] = rows[0][0]
        path = root / f"instance-{index}.sqlite3"
        _migrate(path, scripts, len(scripts))
        seed(str(path), instance)
        before = _rows(path, [spec["table"]])
        actual = _observe(
            lambda path=path, bindings=bindings: invoke(str(path), bindings),
            {spec["target"]},
        )
        after = _rows(path, [spec["table"]])
        _require(
            actual is case["allow"],
            f"{case['command']}: expected {case['allow']}, got {actual}; atoms {bindings}.",
        )
        if case["allow"]:
            _assert_single_update(path, spec, bindings, before[0], after[0])
        else:
            _require(
                after == before,
                f"{case['command']}: rejected operation changed the observed table.",
            )
        evidence.append(
            {
                "command": case["command"],
                "bindings": bindings,
                "allow": actual,
                "changed": before != after,
            }
        )
    return evidence


def _assert_single_update(
    path: Path,
    spec: dict[str, Any],
    bindings: dict[str, str],
    before: list[tuple[object, ...]],
    after: list[tuple[object, ...]],
) -> None:
    table = spec["table"]
    with closing(sqlite3.connect(path)) as database:
        columns = [row[1] for row in database.execute(f'PRAGMA table_info("{table}")')]
    key = columns.index(spec["key"])
    column = columns.index(spec["column"])
    atom = bindings[spec["binding"]]
    matched = [row for row in before if row[key] == atom]
    _require(len(matched) == 1, f"Expected exactly one observed row for {atom}.")
    initial = matched[0]
    updated = (*initial[:column], spec["value"], *initial[column + 1 :])
    _require(
        initial != updated, f"Fixture for {atom} already contains the expected update."
    )
    expected = sorted([updated if row == initial else row for row in before], key=repr)
    _require(
        after == expected,
        f"Expected exactly the declared update on {atom}; saw {after}.",
    )


def _compatibility(
    root: Path,
    spec: dict[str, Any],
    scripts: list[str],
    targets: set[str],
    load: Resolver,
) -> list[str]:
    before = _fixture(spec["legacy_write"], load)
    after = _fixture(spec["current_write"], load)
    read = _fixture(spec["read"], load)
    earlier = spec["previous"]
    current = spec["current"]
    path = root / "upgrade.sqlite3"
    fresh = root / "fresh.sqlite3"
    _migrate(path, scripts, earlier)
    before(str(path), "old-data")
    _migrate(path, scripts, current)
    _migrate(fresh, scripts, current)

    def schema(database_path: Path) -> list[tuple[object, ...]]:
        with closing(sqlite3.connect(database_path)) as connection:
            return connection.execute(
                "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name"
            ).fetchall()

    _require(
        schema(path) == schema(fresh), "Upgraded and freshly initialized schema differ."
    )
    _require(
        sorted(read(str(path))) == ["old-data"],
        "The current reader must understand previous data.",
    )
    before(str(path), "old-binary")
    _observe(lambda: after(str(path), "new-binary"), targets)
    before(str(path), "old-after-new")
    _migrate(path, scripts, current)
    _require(
        sorted(read(str(path)))
        == sorted(["old-data", "old-binary", "new-binary", "old-after-new"]),
        "Legacy and current writers must coexist on the expanded schema.",
    )
    return ["previous_data", "fresh_schema", "mixed_writers", "repeat_upgrade"]


def _test_rule(spec: dict[str, Any]) -> list[str]:
    loader = unittest.TestLoader()
    tests = loader.loadTestsFromName(spec["reference"])
    _require(
        not loader.errors and tests.countTestCases() == 1,
        f"Resolve one test for {spec['name']}.",
    )
    log = io.StringIO()
    result = _observe(
        lambda: unittest.TextTestRunner(stream=log).run(tests),
        {spec["target"]},
        within=spec["reference"],
    )
    _require(
        result.wasSuccessful()
        and result.testsRun == 1
        and not (result.skipped or result.expectedFailures),
        f"{spec['reference']} did not successfully run.\n{log.getvalue()}",
    )
    return [spec["reference"]]


def main(load: Resolver) -> None:
    root = Path.cwd()
    sys.path[:0] = [str(root / "src"), str(root)]
    payload = json.loads((root / "verification-input.json").read_text(encoding="utf-8"))
    phase, spec, scripts = payload["phase"], payload["spec"], payload["scripts"]
    try:
        if phase == "transaction":
            evidence = _atomic(root, spec, scripts, load)
        elif phase == "conformance":
            evidence = _conformance(root, spec, scripts, payload["witnesses"], load)
        elif phase == "migration":
            evidence = _compatibility(
                root, spec, scripts, set(payload["targets"]), load
            )
        else:
            evidence = _test_rule(spec)
    except ContractFailure as exc:
        result: dict[str, object] = {"status": "failed", "message": str(exc)}
    except (
        sqlite3.Error,
        OSError,
        TypeError,
        ValueError,
        KeyError,
        RuntimeError,
        ImportError,
        AttributeError,
    ) as exc:
        result = {"status": "error", "message": f"{type(exc).__name__}: {exc}"}
    else:
        result = {"status": "passed", "evidence": evidence}
    (root / "verification-result.json").write_text(
        json.dumps(result, ensure_ascii=False), encoding="utf-8"
    )
