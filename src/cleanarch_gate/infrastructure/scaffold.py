import re
from importlib.resources import files
from pathlib import Path
from textwrap import dedent

from cleanarch_gate.domain.policy import LAYERS
from cleanarch_gate.infrastructure.project import ConfigError, valid_package_name
from cleanarch_gate.infrastructure.scaffold_verification import (
    EXPAND_SCHEMA,
    LEGACY_SCHEMA,
    MANIFEST,
    PORTS,
    RELATION,
    SOURCE,
    TESTS,
)
from cleanarch_gate.infrastructure.test_runner import HYPOTHESIS_VERSION


def create_project(directory: Path, package: str, *, basic: bool = False) -> None:
    if not re.fullmatch(r"[a-z][a-z0-9_]*", package) or not valid_package_name(package):
        raise ConfigError(
            "--package expects a lowercase Python package name, such as task_demo."
        )

    distribution = package.rstrip("_").replace("_", "-")
    if distribution in {
        "cleanarch-gate",
        "ruff",
        "ty",
        "tests",
        "hypothesis",
        "z3-solver",
    }:
        raise ConfigError(
            "Choose an application package name distinct from tests and the framework dependencies."
        )

    directory.mkdir()
    for relative, template in PROJECT_FILES.items():
        if not basic and relative == "formal/tenant_access.als":
            template = RELATION
        if not basic and relative == ".github/workflows/quality.yml":
            template = template.replace(
                "--require-tests --mutate",
                "--require-tests --require-verification --verification-report verification-report.json --mutate",
            ).replace(
                "                  path: quality-tests.json",
                "                  path: |\n                    quality-tests.json\n                    verification-report.json",
            )
        _write(directory / relative, template, package, distribution)
    rules = files("cleanarch_gate.infrastructure").joinpath("semgrep.yml").read_bytes()
    with (directory / ".semgrep.yml").open("xb") as file:
        file.write(rules)

    source = directory / "src" / package
    _write(source / "__init__.py", "", package, distribution)
    for layer in LAYERS:
        _write(source / layer / "__init__.py", "", package, distribution)
    for relative, template in {**SOURCE_FILES, **({} if basic else SOURCE)}.items():
        if not basic and relative == "application/ports.py":
            template = dedent(template).rstrip() + PORTS
        _write(source / relative, template, package, distribution)
    if not basic:
        supplemental = {
            "verification.toml": MANIFEST,
            "migrations/0001.sql": LEGACY_SCHEMA,
            "migrations/0002.sql": EXPAND_SCHEMA,
            **TESTS,
        }
        for relative, template in supplemental.items():
            _write(directory / relative, template, package, distribution)


def _write(path: Path, template: str, package: str, distribution: str) -> None:
    path.parent.mkdir(exist_ok=True, parents=True)
    contents = dedent(template).lstrip("\n")
    contents = (
        contents.replace("__PACKAGE__", package)
        .replace("__DISTRIBUTION__", distribution)
        .replace("__HYPOTHESIS__", HYPOTHESIS_VERSION)
    )
    with path.open("x", encoding="utf-8") as file:
        file.write(contents)


PROJECT_FILES = {
    ".gitignore": """
        .venv/
        __pycache__/
        .ruff_cache/
        .hypothesis/
        quality-tests.json
        verification-report.json
        *.egg-info/
        *.sqlite3
        build/
        dist/
    """,
    "pyproject.toml": """
        [build-system]
        requires = ["setuptools>=61"]
        build-backend = "setuptools.build_meta"

        [project]
        name = "__DISTRIBUTION__"
        version = "0.1.0"
        requires-python = ">=3.11"

        [dependency-groups]
        dev = ["ruff==0.17.6", "ty==1.3.0", "z3-solver==4.15.0.0", "hypothesis==__HYPOTHESIS__"]

        [tool.setuptools.packages.find]
        where = ["src"]

        [tool.ruff]
        target-version = "py311"

        [tool.ruff.lint]
        extend-select = ["B", "I", "SIM", "UP"]

        [tool.ty.environment]
        python-version = "3.11"

        [tool.cleanarch]
        package = "__PACKAGE__"
        profile = "strict"
        require-models = true
        test-profile = "layered"
    """,
    ".github/workflows/quality.yml": """
        name: Quality and tests

        on: [push, pull_request]

        permissions:
          contents: read

        jobs:
          check:
            runs-on: ubuntu-latest
            strategy:
              matrix:
                python-version: ["3.11", "3.14"]
            steps:
              - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
              - uses: astral-sh/setup-uv@1db35dd8eee11c5894872e0b383ae6c406cf738d # v10.4.0
                with:
                  version: "0.12.10"
                  require-checksums: true
                  python-version: ${{ matrix.python-version }}
              - uses: actions/setup-java@b6effb05e454b25005698d916606bdc6ffcbf961 # v5
                with:
                  distribution: temurin
                  java-version: "21"
              - run: uv sync --locked
              - run: uv run --locked cleanarch verify --require-models --require-proofs --require-tests --mutate --test-report quality-tests.json
              - uses: actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02 # v4.6.2
                if: always()
                with:
                  name: quality-tests-${{ matrix.python-version }}
                  path: quality-tests.json
    """,
    "formal/tenant_access.als": """
        sig Tenant {}
        sig Member { owner: one Tenant }
        sig Document { workspace: one Tenant, delegates: set Member }

        pred mayRead[m: Member, d: Document] {
          m.owner = d.workspace and m in d.delegates
        }

        assert TenantIsolation {
          all m: Member, d: Document | mayRead[m, d] implies m.owner = d.workspace
        }

        run {
          some disj reader, outsider: Member, d: Document |
            mayRead[reader, d] and outsider.owner != d.workspace and outsider in d.delegates
        } for 4 but exactly 2 Tenant

        check TenantIsolation for 4 but exactly 2 Tenant
    """,
    "tests/__init__.py": "",
    "tests/domain/__init__.py": "",
    "tests/application/__init__.py": "",
    "tests/adapters/__init__.py": "",
    "tests/infrastructure/__init__.py": "",
    "tests/bootstrap/__init__.py": "",
    "tests/contracts/__init__.py": "",
    "tests/domain/test_pricing.py": """
        from unittest import TestCase

        from hypothesis import given, strategies

        from __PACKAGE__.domain.pricing import (
            Review,
            discount,
            discount_is_idempotent,
            invoice_total,
            review,
            revised_discount,
        )


        class PricingTest(TestCase):
            def test_decision_boundaries(self) -> None:
                self.assertEqual(review(9999, False), Review.APPROVE)
                self.assertEqual(review(10000, False), Review.ESCALATE)
                self.assertEqual(review(10000, True), Review.DENY)

            @given(strategies.integers(min_value=0), strategies.integers(min_value=0))
            def test_discount_matches_the_price_cap(
                self, subtotal: int, requested: int
            ) -> None:
                expected = min(subtotal, requested)
                self.assertEqual(discount(subtotal, requested), expected)
                self.assertEqual(revised_discount(subtotal, requested), expected)
                self.assertTrue(discount_is_idempotent(subtotal, requested))

            @given(strategies.integers(min_value=0), strategies.booleans())
            def test_review_obeys_business_policy(self, amount: int, flagged: bool) -> None:
                expected = (
                    Review.DENY
                    if flagged
                    else (Review.APPROVE if amount < 10000 else Review.ESCALATE)
                )
                self.assertEqual(review(amount, flagged), expected)

            @given(strategies.lists(strategies.integers(min_value=0), max_size=40))
            def test_fold_matches_reference_sum(self, items: list[int]) -> None:
                self.assertEqual(invoice_total(tuple(items)), sum(items))

            def test_fold_large_input(self) -> None:
                self.assertEqual(invoice_total((2,) * 25_000), 50_000)
    """,
    "tests/domain/test_workflow.py": """
        from unittest import TestCase

        from hypothesis import strategies
        from hypothesis.stateful import (
            RuleBasedStateMachine,
            invariant,
            rule,
            run_state_machine_as_test,
        )

        from __PACKAGE__.domain.task import Task, create_task
        from __PACKAGE__.domain.workflow import TaskWorkflow, WorkflowState


        class WorkflowModel(RuleBasedStateMachine):
            def __init__(self) -> None:
                super().__init__()
                self.current = TaskWorkflow.start()
                self.count = 0
                self.done = False

            @rule(amount=strategies.integers(min_value=0, max_value=3))
            def record(self, amount: int) -> None:
                before = self.current
                if self.done or amount not in (1, 2) or amount > 2 - self.count:
                    with TestCase().assertRaises(ValueError):
                        self.current.record_attempt(amount)
                    assert self.current is before
                else:
                    self.current = self.current.record_attempt(amount)
                    assert before.attempts == self.count
                    self.count += amount

            @rule()
            def complete(self) -> None:
                before = self.current
                if self.done or self.count == 0:
                    with TestCase().assertRaises(ValueError):
                        self.current.complete()
                    assert self.current is before
                else:
                    self.current = self.current.complete()
                    assert before.state == WorkflowState.OPEN
                    self.done = True

            @invariant()
            def matches_model(self) -> None:
                assert self.current.attempts == self.count
                assert self.current.finished() == self.done
                assert self.current.completion_requires_attempt()
                assert self.current.state == (
                    WorkflowState.DONE if self.done else WorkflowState.OPEN
                )


        class WorkflowTest(TestCase):
            def test_operation_sequences(self) -> None:
                run_state_machine_as_test(WorkflowModel)

            def test_rejects_attempt_after_completion(self) -> None:
                done = TaskWorkflow.start().record_attempt(1).complete()
                with self.assertRaisesRegex(ValueError, "attempt is unavailable"):
                    done.record_attempt(1)

            def test_reports_an_attempt_overflow_as_a_business_rejection(self) -> None:
                started = TaskWorkflow.start().record_attempt(1)
                with self.assertRaisesRegex(ValueError, "attempt is unavailable"):
                    started.record_attempt(2)

            def test_constructor_and_normalization(self) -> None:
                started = TaskWorkflow.start()
                self.assertEqual(create_task("  Write tests  ", started).title, "Write tests")
                with self.assertRaises(ValueError):
                    Task(title="  Write tests  ", workflow=started)
                with self.assertRaises(ValueError):
                    create_task("   ", started)
                with self.assertRaises(TypeError):
                    TaskWorkflow(state=started.state, attempts=1)
    """,
    "tests/contracts/task_repository.py": """
        from collections.abc import Callable
        from unittest import TestCase

        from __PACKAGE__.application.ports import TaskRepository
        from __PACKAGE__.domain.task import create_task
        from __PACKAGE__.domain.workflow import TaskWorkflow


        def assert_repository_saves(
            case: TestCase, repository: TaskRepository, observe: Callable[[], list[str]]
        ) -> None:
            start = TaskWorkflow.start()
            titles = ["通常のタイトル", "it's a test" + chr(10) + "second line"]
            case.assertEqual(observe(), [])
            for title in titles:
                repository.save(create_task(title, start))
                case.assertIn(title, observe())
            case.assertCountEqual(observe(), titles)
    """,
    "tests/application/test_add_task.py": """
        from unittest import TestCase

        from hypothesis import given, strategies

        from __PACKAGE__.application.add_task import AddTask
        from __PACKAGE__.domain.task import Task
        from __PACKAGE__.domain.workflow import TaskWorkflow
        from tests.contracts.task_repository import assert_repository_saves


        class FakeTasks:
            def __init__(self) -> None:
                self.saved: list[Task] = []

            def save(self, task: Task) -> None:
                self.saved.append(task)

            def titles(self) -> list[str]:
                return [task.title for task in self.saved]


        class UnavailableTasks:
            def save(self, task: Task) -> None:
                raise OSError("Backend unavailable.")


        class AddTaskTest(TestCase):
            def test_fake_satisfies_the_same_port_contract(self) -> None:
                repository = FakeTasks()
                assert_repository_saves(self, repository, repository.titles)

            @given(
                strategies.text(
                    alphabet=strategies.characters(categories=("L", "N")), min_size=1
                )
            )
            def test_saves_the_normalized_task(self, title: str) -> None:
                repository = FakeTasks()
                result = AddTask(_repository=repository).execute(f"  {title}  ")
                self.assertEqual(
                    repository.saved, [Task(title=title, workflow=TaskWorkflow.start())]
                )
                self.assertEqual(result.title, title)

            def test_rejects_blank_title_without_saving(self) -> None:
                repository = FakeTasks()
                with self.assertRaisesRegex(ValueError, "title"):
                    AddTask(_repository=repository).execute("   ")
                self.assertEqual(repository.saved, [])

            def test_reports_a_port_failure(self) -> None:
                with self.assertRaisesRegex(OSError, "Backend unavailable"):
                    AddTask(_repository=UnavailableTasks()).execute("Write tests")
    """,
    "tests/adapters/test_console.py": """
        from contextlib import redirect_stdout
        from io import StringIO
        from unittest import TestCase

        from __PACKAGE__.adapters.console import parse_args, run
        from __PACKAGE__.application.add_task import AddTask
        from __PACKAGE__.domain.task import Task


        class DiscardTasks:
            def save(self, task: Task) -> None:
                pass


        class ConsoleTest(TestCase):
            def test_default_and_explicit_database_path(self) -> None:
                self.assertEqual(parse_args(("Title",)).database, "tasks.sqlite3")
                args = parse_args(("Title", "--db", "other.sqlite3"))
                self.assertEqual((args.title, args.database), ("Title", "other.sqlite3"))

            def test_translates_success_and_failure(self) -> None:
                use_case = AddTask(_repository=DiscardTasks())
                with redirect_stdout(StringIO()) as output:
                    self.assertEqual(run(use_case, "  Title  "), 0)
                self.assertEqual(output.getvalue().strip(), "Saved: Title")
                with redirect_stdout(StringIO()) as output:
                    self.assertEqual(run(use_case, "   "), 1)
                self.assertIn("title", output.getvalue())
    """,
    "tests/infrastructure/test_sqlite_tasks.py": """
        from contextlib import closing
        from pathlib import Path
        from sqlite3 import connect
        from tempfile import TemporaryDirectory
        from unittest import TestCase

        from hypothesis import given, strategies

        from __PACKAGE__.domain.task import create_task
        from __PACKAGE__.domain.workflow import TaskWorkflow
        from __PACKAGE__.infrastructure.sqlite_tasks import SQLiteTasks
        from tests.contracts.task_repository import assert_repository_saves


        def read_titles(database: Path) -> list[str]:
            with closing(connect(database)) as connection:
                if (
                    connection.execute(
                        "SELECT 1 FROM sqlite_master WHERE name = 'tasks' AND type = 'table'"
                    ).fetchone()
                    is None
                ):
                    return []
                return [row[0] for row in connection.execute("SELECT title FROM tasks")]


        class SQLiteTaskTest(TestCase):
            def test_sqlite_satisfies_the_same_port_contract(self) -> None:
                with TemporaryDirectory() as directory:
                    database = Path(directory) / "tasks.sqlite3"
                    assert_repository_saves(
                        self, SQLiteTasks(str(database)), lambda: read_titles(database)
                    )

            @given(strategies.text(max_size=80))
            def test_stores_unicode_as_bound_data(self, middle: str) -> None:
                title = f"表'{middle}終"
                with TemporaryDirectory() as directory:
                    database = Path(directory) / "tasks.sqlite3"
                    SQLiteTasks(str(database)).save(create_task(title, TaskWorkflow.start()))
                    self.assertEqual(read_titles(database), [title])
    """,
    "tests/bootstrap/test_cli.py": """
        from contextlib import closing
        from pathlib import Path
        from sqlite3 import connect
        from subprocess import run
        from sys import executable
        from tempfile import TemporaryDirectory
        from unittest import TestCase


        class CLITest(TestCase):
            def test_real_command_writes_to_the_requested_database(self) -> None:
                with TemporaryDirectory() as directory:
                    database = Path(directory) / "selected.sqlite3"
                    result = run(
                        [
                            executable,
                            "-m",
                            "__PACKAGE__.bootstrap",
                            "  CLI task  ",
                            "--db",
                            str(database),
                        ],
                        check=False,
                        capture_output=True,
                        text=True,
                        timeout=10,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout.strip(), "Saved: CLI task")
                    self.assertTrue(database.is_file())
                    with closing(connect(database)) as connection:
                        self.assertEqual(
                            connection.execute("SELECT title FROM tasks").fetchall(),
                            [("CLI task",)],
                        )
    """,
}


SOURCE_FILES = {
    "domain/pricing.py": """
        from __future__ import annotations

        from enum import StrEnum
        from typing import final

        from cleanarch_gate.domain.proof import (
            contract,
            decision_table,
            equivalent,
            fold_contract,
            law,
        )


        @contract(
            requires="subtotal >= 0 and requested >= 0",
            ensures="0 <= result <= subtotal and result <= requested",
        )
        def discount(subtotal: int, requested: int) -> int:
            if requested > subtotal:
                return subtotal
            return requested


        @equivalent(other="discount", requires="subtotal >= 0 and requested >= 0")
        def revised_discount(subtotal: int, requested: int) -> int:
            return requested if requested <= subtotal else subtotal


        @law(requires="subtotal >= 0 and requested >= 0")
        def discount_is_idempotent(subtotal: int, requested: int) -> bool:
            return discount(subtotal, discount(subtotal, requested)) == discount(
                subtotal, requested
            )


        @final
        class Review(StrEnum):
            APPROVE = "approve"
            ESCALATE = "escalate"
            DENY = "deny"


        @decision_table(requires="amount >= 0")
        def review(amount: int, flagged: bool) -> Review:
            if flagged:
                return Review.DENY
            if not flagged and amount >= 10000:
                return Review.ESCALATE
            if not flagged and amount < 10000:
                return Review.APPROVE
            raise ValueError("No decision rule matched.")


        @fold_contract(
            each="item >= 0",
            invariant="total == prefix_sum and total >= 0",
            ensures="result == prefix_sum and result >= 0",
        )
        def invoice_total(items: tuple[int, ...]) -> int:
            total = 0
            for item in items:
                total = total + item
            return total
    """,
    "domain/workflow.py": """
        from __future__ import annotations

        from dataclasses import dataclass
        from enum import StrEnum
        from typing import final

        from cleanarch_gate.domain.formal import (
            initial,
            invariant,
            machine,
            terminal,
            transition,
        )


        @final
        class WorkflowState(StrEnum):
            OPEN = "open"
            DONE = "done"


        @final
        @machine(bounds={"attempts": (0, 2)})
        @dataclass(frozen=True, slots=True, kw_only=True)
        class TaskWorkflow:
            state: WorkflowState
            attempts: int

            @staticmethod
            @initial
            def start() -> TaskWorkflow:
                return TaskWorkflow(state=WorkflowState.OPEN, attempts=0)

            @transition(bounds={"amount": (1, 2)}, fair=True)
            def record_attempt(self, amount: int) -> TaskWorkflow:
                if self.state != WorkflowState.OPEN or self.attempts + amount > 2:
                    raise ValueError("The attempt is unavailable.")
                return TaskWorkflow(state=self.state, attempts=self.attempts + amount)

            @transition(fair=True)
            def complete(self) -> TaskWorkflow:
                if self.state != WorkflowState.OPEN or self.attempts == 0:
                    raise ValueError("An attempt is required before completion.")
                return TaskWorkflow(state=WorkflowState.DONE, attempts=self.attempts)

            @invariant
            def completion_requires_attempt(self) -> bool:
                return self.state != WorkflowState.DONE or self.attempts > 0

            @terminal
            def finished(self) -> bool:
                return self.state == WorkflowState.DONE
    """,
    "domain/task.py": """
        from __future__ import annotations

        from dataclasses import dataclass
        from typing import final

        from .workflow import TaskWorkflow


        @final
        @dataclass(frozen=True, slots=True, kw_only=True)
        class Task:
            title: str
            workflow: TaskWorkflow

            def __post_init__(self) -> None:
                if not self.title or self.title != self.title.strip():
                    raise ValueError("A task needs a title.")

            def renamed(self, title: str) -> Task:
                return create_task(title, self.workflow)


        def create_task(title: str, workflow: TaskWorkflow) -> Task:
            return Task(title=title.strip(), workflow=workflow)
    """,
    "application/ports.py": """
        from __future__ import annotations

        from typing import Protocol

        from ..domain.task import Task


        class TaskRepository(Protocol):
            def save(self, task: Task) -> None: ...
    """,
    "application/dto.py": """
        from __future__ import annotations

        from dataclasses import dataclass
        from typing import final


        @final
        @dataclass(frozen=True, slots=True, kw_only=True)
        class AddTaskResult:
            title: str
    """,
    "application/add_task.py": """
        from __future__ import annotations

        from dataclasses import dataclass
        from typing import final

        from ..domain.task import create_task
        from ..domain.workflow import TaskWorkflow
        from .dto import AddTaskResult
        from .ports import TaskRepository


        @final
        @dataclass(frozen=True, slots=True, kw_only=True)
        class AddTask:
            _repository: TaskRepository

            def execute(self, title: str) -> AddTaskResult:
                task = create_task(title, TaskWorkflow.start())
                self._repository.save(task)
                return AddTaskResult(title=task.title)
    """,
    "adapters/console.py": """
        from __future__ import annotations

        from argparse import ArgumentParser
        from dataclasses import dataclass
        from typing import final

        from ..application.add_task import AddTask


        @final
        @dataclass(frozen=True, slots=True, kw_only=True)
        class ConsoleArgs:
            title: str
            database: str


        def parse_args(arguments: tuple[str, ...] | None = None) -> ConsoleArgs:
            parser = ArgumentParser(description="Add a task to a local SQLite database.")
            parser.add_argument("title")
            parser.add_argument("--db", default="tasks.sqlite3")
            args = parser.parse_args(arguments)
            title: object = args.title
            database: object = args.db
            if not isinstance(title, str) or not isinstance(database, str):
                raise ValueError("Pass a title and database path.")
            return ConsoleArgs(title=title, database=database)


        def run(use_case: AddTask, title: str) -> int:
            try:
                task = use_case.execute(title)
            except ValueError as exc:
                print(exc)
                return 1
            print(f"Saved: {task.title}")
            return 0
    """,
    "infrastructure/sqlite_tasks.py": """
        from __future__ import annotations

        from contextlib import closing
        from sqlite3 import connect
        from typing import final

        from ..domain.task import Task


        @final
        class SQLiteTasks:
            def __init__(self, path: str) -> None:
                self.path = path

            def save(self, task: Task) -> None:
                with closing(connect(self.path)) as connection, connection:
                    connection.execute("CREATE TABLE IF NOT EXISTS tasks (title TEXT NOT NULL)")
                    connection.execute("INSERT INTO tasks (title) VALUES (?)", (task.title,))
    """,
    "bootstrap/__main__.py": """
        from __future__ import annotations

        from ..adapters.console import parse_args, run
        from ..application.add_task import AddTask
        from ..infrastructure.sqlite_tasks import SQLiteTasks


        def main() -> int:
            args = parse_args()
            return run(AddTask(_repository=SQLiteTasks(args.database)), args.title)


        if __name__ == "__main__":
            raise SystemExit(main())
    """,
}
