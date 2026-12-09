from cleanarch_gate.infrastructure.verification_plan import migration_digest

LEGACY_SCHEMA = "CREATE TABLE IF NOT EXISTS tasks (title TEXT NOT NULL);\n"
EXPAND_SCHEMA = """ALTER TABLE tasks ADD COLUMN tenant_id TEXT;
ALTER TABLE tasks ADD COLUMN request_id TEXT;

CREATE UNIQUE INDEX tasks_request_identity ON tasks(tenant_id, request_id);

CREATE TABLE task_outbox (
    tenant_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    event TEXT NOT NULL,
    title TEXT NOT NULL,
    PRIMARY KEY (tenant_id, request_id),
    FOREIGN KEY (tenant_id, request_id) REFERENCES tasks(tenant_id, request_id)
);

CREATE TABLE members (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL);
CREATE TABLE documents (id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, title TEXT NOT NULL);
CREATE TABLE document_delegates (
    document_id TEXT NOT NULL REFERENCES documents(id),
    member_id TEXT NOT NULL REFERENCES members(id),
    PRIMARY KEY (document_id, member_id)
);
"""
RELATION = """
    sig Tenant {}
    sig Member { owner: one Tenant }
    sig Document { workspace: one Tenant, delegates: set Member }

    pred mayRename[m: Member, d: Document] {
      m.owner = d.workspace and m in d.delegates
    }

    assert TenantIsolation {
      all m: Member, d: Document | mayRename[m, d] implies m.owner = d.workspace
    }

    allowed: run { some actor: Member, document: Document | mayRename[actor, document] }
      for 4 but exactly 2 Tenant
    crossTenant: run { some actor: Member, document: Document |
      actor.owner != document.workspace and actor in document.delegates }
      for 4 but exactly 2 Tenant
    missingDelegation: run { some actor: Member, document: Document |
      actor.owner = document.workspace and actor not in document.delegates }
      for 4 but exactly 2 Tenant
    check TenantIsolation for 4 but exactly 2 Tenant
"""
MANIFEST = """
    version = 1

    [ports]
    "__PACKAGE__.application.ports.TaskRepository.save" = "write"
    "__PACKAGE__.application.ports.AtomicTaskRepository.commit_task" = "atomic"
    "__PACKAGE__.application.ports.DocumentRepository.rename" = "write"

    [[operations]]
    target = "__PACKAGE__.application.add_task.AddTask.execute"
    mode = "single-write"
    ports = ["__PACKAGE__.application.ports.TaskRepository.save"]

    [[operations]]
    target = "__PACKAGE__.application.create_task.CreateTask.execute"
    mode = "transactional"
    ports = ["__PACKAGE__.application.ports.AtomicTaskRepository.commit_task"]

    [[operations]]
    target = "__PACKAGE__.application.rename_document.RenameDocument.execute"
    mode = "single-write"
    ports = ["__PACKAGE__.application.ports.DocumentRepository.rename"]

    [[transactions]]
    target = "__PACKAGE__.application.create_task.CreateTask.execute"
    implementation = "__PACKAGE__.infrastructure.sqlite_updates.SQLiteAtomicTasks.commit_task"
    invoke = "tests.verification.drivers.create"
    tables = ["tasks", "task_outbox"]

    [[conformance]]
    target = "__PACKAGE__.application.rename_document.RenameDocument.execute"
    model = "tenant_access"
    seed = "tests.verification.drivers.seed"
    invoke = "tests.verification.drivers.rename"
    table = "documents"
    key = "id"
    binding = "document"
    column = "title"
    value = "renamed"

    [[conformance.cases]]
    command = "allowed"
    allow = true
    bindings = { actor = "$allowed_actor", document = "$allowed_document" }

    [[conformance.cases]]
    command = "crossTenant"
    allow = false
    bindings = { actor = "$crossTenant_actor", document = "$crossTenant_document" }

    [[conformance.cases]]
    command = "missingDelegation"
    allow = false
    bindings = { actor = "$missingDelegation_actor", document = "$missingDelegation_document" }

    [migration]
    previous = 1
    current = 2
    previous-sha256 = "__LEGACY_SHA__"
    legacy-write = "tests.verification.drivers.legacy_write"
    current-write = "tests.verification.drivers.current_write"
    read = "tests.verification.drivers.read_titles"

    [[rules]]
    name = "task_returns_saved_title"
    target = "__PACKAGE__.application.add_task.AddTask.execute"
    evidence = "test"
    reference = "tests.application.test_add_task.AddTaskTest.test_saves_the_normalized_task"

    [[rules]]
    name = "task_and_outbox_commit_once"
    target = "__PACKAGE__.application.create_task.CreateTask.execute"
    evidence = "transaction"
    reference = "atomic"

    [[rules]]
    name = "tenant_and_delegation_authorize_rename"
    target = "__PACKAGE__.application.rename_document.RenameDocument.execute"
    evidence = "conformance"
    reference = "alloy"

    [[rules]]
    name = "expanded_schema_preserves_legacy_writes"
    target = "__PACKAGE__.application.create_task.CreateTask.execute"
    evidence = "migration"
    reference = "sqlite"

    [[rules]]
    name = "workflow_completion_follows_attempt"
    target = "__PACKAGE__.domain.workflow.TaskWorkflow.completion_requires_attempt"
    evidence = "model"
    reference = "__PACKAGE__.domain.workflow.TaskWorkflow"

    [[rules]]
    name = "discount_bounds"
    target = "__PACKAGE__.domain.pricing.discount"
    evidence = "proof"
    reference = "contract"

    [[rules]]
    name = "discount_equivalence"
    target = "__PACKAGE__.domain.pricing.revised_discount"
    evidence = "proof"
    reference = "equivalent"

    [[rules]]
    name = "discount_idempotence"
    target = "__PACKAGE__.domain.pricing.discount_is_idempotent"
    evidence = "proof"
    reference = "law"

    [[rules]]
    name = "decision_table_partition"
    target = "__PACKAGE__.domain.pricing.review"
    evidence = "proof"
    reference = "decision_table"

    [[rules]]
    name = "decision_table_boundary"
    target = "__PACKAGE__.domain.pricing.review"
    evidence = "test"
    reference = "tests.domain.test_pricing.PricingTest.test_decision_boundaries"

    [[rules]]
    name = "invoice_sum"
    target = "__PACKAGE__.domain.pricing.invoice_total"
    evidence = "proof"
    reference = "fold_contract"
""".replace("__LEGACY_SHA__", migration_digest((LEGACY_SCHEMA,)))

PORTS = """


class AtomicTaskRepository(Protocol):
    def commit_task(self, tenant: str, request_id: str, task: Task) -> str: ...


class DocumentRepository(Protocol):
    def rename(self, actor: str, document: str, title: str) -> bool: ...
"""

SOURCE = {
    "application/create_task.py": """
        from __future__ import annotations

        from dataclasses import dataclass
        from typing import final

        from ..domain.task import create_task
        from ..domain.workflow import TaskWorkflow
        from .dto import AddTaskResult
        from .ports import AtomicTaskRepository


        @final
        @dataclass(frozen=True, slots=True, kw_only=True)
        class CreateTask:
            _repository: AtomicTaskRepository

            def execute(self, tenant: str, request_id: str, title: str) -> AddTaskResult:
                if not tenant or not request_id:
                    raise ValueError("Set tenant and request ID.")
                task = create_task(title, TaskWorkflow.start())
                saved = self._repository.commit_task(tenant, request_id, task)
                return AddTaskResult(title=saved)
    """,
    "application/rename_document.py": """
        from __future__ import annotations

        from dataclasses import dataclass
        from typing import final

        from .ports import DocumentRepository


        @final
        @dataclass(frozen=True, slots=True, kw_only=True)
        class RenameDocument:
            _repository: DocumentRepository

            def execute(self, actor: str, document: str, title: str) -> bool:
                return self._repository.rename(actor, document, title)
    """,
    "infrastructure/sqlite_updates.py": """
        from __future__ import annotations

        from collections.abc import Callable
        from contextlib import closing
        from sqlite3 import connect
        from typing import final

        from ..domain.task import Task


        @final
        class SQLiteAtomicTasks:
            def __init__(self, path: str, checkpoint: Callable[[str], None]) -> None:
                self.path = path
                self.checkpoint = checkpoint

            def commit_task(self, tenant: str, request_id: str, task: Task) -> str:
                with closing(connect(self.path, timeout=5, isolation_level=None)) as database:
                    database.execute("PRAGMA foreign_keys = ON")
                    database.execute("BEGIN IMMEDIATE")
                    previous = database.execute(
                        "SELECT title FROM tasks WHERE tenant_id = ? AND request_id = ?",
                        (tenant, request_id),
                    ).fetchone()
                    if previous is not None:
                        if previous[0] != task.title:
                            raise ValueError("Request ID already belongs to another payload.")
                        database.commit()
                        return task.title
                    database.execute(
                        "INSERT INTO tasks (tenant_id, request_id, title) VALUES (?, ?, ?)",
                        (tenant, request_id, task.title),
                    )
                    self.checkpoint("between_writes")
                    database.execute(
                        "INSERT INTO task_outbox (tenant_id, request_id, event, title)"
                        " VALUES (?, ?, ?, ?)",
                        (tenant, request_id, "TaskCreated", task.title),
                    )
                    self.checkpoint("before_commit")
                    database.commit()
                    self.checkpoint("after_commit")
                    return task.title


        @final
        class SQLiteDocuments:
            def __init__(self, path: str) -> None:
                self.path = path

            def rename(self, actor: str, document: str, title: str) -> bool:
                with closing(connect(self.path, timeout=5)) as database, database:
                    cursor = database.execute(
                        "UPDATE documents SET title = ? WHERE id = ? AND EXISTS ("
                        " SELECT 1 FROM document_delegates AS g"
                        " JOIN members AS m ON m.id = g.member_id"
                        " WHERE g.document_id = documents.id AND m.id = ?"
                        " AND m.tenant_id = documents.tenant_id)",
                        (title, document, actor),
                    )
                    return cursor.rowcount == 1
    """,
}

TESTS = {
    "tests/verification/__init__.py": "",
    "tests/verification/drivers.py": """
        from collections.abc import Callable
        from contextlib import closing
        from sqlite3 import connect
        from typing import Any

        from __PACKAGE__.application.add_task import AddTask
        from __PACKAGE__.application.create_task import CreateTask
        from __PACKAGE__.application.rename_document import RenameDocument
        from __PACKAGE__.infrastructure.sqlite_tasks import SQLiteTasks
        from __PACKAGE__.infrastructure.sqlite_updates import SQLiteAtomicTasks, SQLiteDocuments


        def create(
            path: str, request_id: str, title: str, checkpoint: Callable[[str], None]
        ) -> str:
            repository = SQLiteAtomicTasks(path, checkpoint)
            return CreateTask(_repository=repository).execute("tenant", request_id, title).title


        def rename(path: str, args: dict[str, str]) -> bool:
            return RenameDocument(_repository=SQLiteDocuments(path)).execute(
                args["actor"], args["document"], "renamed"
            )


        def seed(path: str, instance: dict[str, Any]) -> None:
            fields = instance["fields"]
            with closing(connect(path)) as database, database:
                database.execute("PRAGMA foreign_keys = ON")
                database.executemany(
                    "INSERT INTO members VALUES (?, ?)", fields["Member.owner"]
                )
                database.executemany(
                    "INSERT INTO documents VALUES (?, ?, 'original')",
                    fields["Document.workspace"],
                )
                database.executemany(
                    "INSERT INTO document_delegates VALUES (?, ?)", fields["Document.delegates"]
                )


        def legacy_write(path: str, title: str) -> None:
            AddTask(_repository=SQLiteTasks(path)).execute(title)


        def ignore(checkpoint: str) -> None:
            pass


        def current_write(path: str, title: str) -> None:
            create(path, "new-request", title, ignore)


        def read_titles(path: str) -> list[str]:
            with closing(connect(path)) as database:
                return [title for (title,) in database.execute("SELECT title FROM tasks")]
    """,
    "tests/application/test_updates.py": """
        from unittest import TestCase

        from __PACKAGE__.application.create_task import CreateTask
        from __PACKAGE__.application.rename_document import RenameDocument
        from __PACKAGE__.domain.task import Task


        class FakeTasks:
            def __init__(self) -> None:
                self.calls: list[tuple[str, str, str]] = []

            def commit_task(self, tenant: str, request_id: str, task: Task) -> str:
                self.calls.append((tenant, request_id, task.title))
                return "committed"


        class FakeDocuments:
            def rename(self, actor: str, document: str, title: str) -> bool:
                return (actor, document, title) == ("actor", "document", "title")


        class UpdateTest(TestCase):
            def test_atomic_port_receives_normalized_task(self) -> None:
                repository = FakeTasks()
                result = CreateTask(_repository=repository).execute("team", "key", "  task  ")
                self.assertEqual(repository.calls, [("team", "key", "task")])
                self.assertEqual(result.title, "committed")

            def test_rename_returns_port_authorization_result(self) -> None:
                use_case = RenameDocument(_repository=FakeDocuments())
                self.assertTrue(use_case.execute("actor", "document", "title"))
                self.assertFalse(use_case.execute("other", "document", "title"))
    """,
    "tests/infrastructure/test_updates.py": """
        from contextlib import closing
        from pathlib import Path
        from sqlite3 import connect
        from tempfile import TemporaryDirectory
        from unittest import TestCase

        from __PACKAGE__.domain.task import create_task
        from __PACKAGE__.domain.workflow import TaskWorkflow
        from __PACKAGE__.infrastructure.sqlite_updates import SQLiteAtomicTasks


        class AtomicTasksTest(TestCase):
            def test_inserts_task_and_outbox_event(self) -> None:
                with TemporaryDirectory() as directory:
                    path = str(Path(directory) / "test.sqlite3")
                    with closing(connect(path)) as database, database:
                        database.execute(
                            "CREATE TABLE tasks (tenant_id TEXT, request_id TEXT, title TEXT)"
                        )
                        database.execute(
                            "CREATE TABLE task_outbox (tenant_id TEXT, request_id TEXT,"
                            " event TEXT, title TEXT)"
                        )
                    checkpoints: list[str] = []
                    repository = SQLiteAtomicTasks(path, checkpoints.append)
                    task = create_task("task", TaskWorkflow.start())
                    self.assertEqual(repository.commit_task("team", "key", task), "task")
                    with closing(connect(path)) as database:
                        self.assertEqual(
                            database.execute("SELECT * FROM tasks").fetchall(),
                            [("team", "key", "task")],
                        )
                        self.assertEqual(
                            database.execute("SELECT * FROM task_outbox").fetchall(),
                            [("team", "key", "TaskCreated", "task")],
                        )
                    self.assertEqual(
                        checkpoints, ["between_writes", "before_commit", "after_commit"]
                    )
    """,
}
