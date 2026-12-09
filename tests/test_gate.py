import contextlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from cleanarch_spec.bootstrap.cli import main


class GateTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.project = Path(directory.name) / "example"
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(
                main(["init", str(self.project), "--package", "task_demo", "--basic"]),
                0,
            )
        self.package = self.project / "src" / "task_demo"

    def write(self, path: str, source: str) -> None:
        file = self.package / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(source, encoding="utf-8")

    def check(self, expected_code: int) -> dict:
        with contextlib.redirect_stdout(io.StringIO()) as stdout:
            self.assertEqual(
                main(["check", "--project", str(self.project), "--format", "json"]),
                expected_code,
                stdout.getvalue(),
            )
        return json.loads(stdout.getvalue())

    def test_scaffold_uses_a_port_and_persists_a_task(self) -> None:
        self.assertEqual(self.check(0)["diagnostics"], [])
        database = self.project / "example.sqlite3"
        env = {
            **os.environ,
            "PYTHONPATH": os.pathsep.join(
                filter(None, (str(self.project / "src"), os.environ.get("PYTHONPATH")))
            ),
        }
        subprocess.run(
            [sys.executable, "-m", "unittest", "discover", "-s", "tests"],
            cwd=self.project,
            env=env,
            check=True,
            capture_output=True,
            text=True,
        )
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "task_demo.bootstrap",
                "  Test SQLite  ",
                "--db",
                str(database),
            ],
            cwd=self.project,
            env=env,
            check=True,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.stdout.strip(), "Saved: Test SQLite")
        with contextlib.closing(sqlite3.connect(database)) as connection:
            self.assertEqual(
                connection.execute("SELECT title FROM tasks").fetchall(),
                [("Test SQLite",)],
            )

    def test_outward_imports_in_all_supported_forms(self) -> None:
        self.use_imports_profile()
        self.write(
            "domain/violation.py",
            "from typing import TYPE_CHECKING\n"
            "if TYPE_CHECKING:\n"
            "    from ..infrastructure.sqlite_tasks import SQLiteTasks\n"
            "from task_demo import adapters\n"
            "import task_demo.bootstrap\n"
            "import task_demo as root_package\n"
            "outer = root_package.infrastructure\n",
        )
        self.write(
            "domain/violation.pyi", "from ..application.add_task import AddTask\n"
        )
        errors = self.check(1)["diagnostics"]
        self.assertEqual([entry["code"] for entry in errors], ["CA101"] * 5)
        self.assertEqual(
            [entry["location"]["line"] for entry in errors], [3, 4, 5, 7, 1]
        )

    def test_reexports_are_checked_at_the_definition(self) -> None:
        self.use_imports_profile()
        self.write(
            "domain/bridge/__init__.py",
            "from ...infrastructure import sqlite_tasks as database\n",
        )
        self.write("domain/consumer.py", "from .bridge import database\n")
        errors = self.check(1)["diagnostics"]
        self.assertEqual([entry["code"] for entry in errors], ["CA101"])
        self.assertTrue(errors[0]["location"]["path"].endswith("bridge/__init__.py"))

    def test_configuration_allows_external_imports_per_layer(self) -> None:
        self.use_imports_profile()
        self.write(
            "domain/deps.py", "import decimal\nimport sqlite3\nimport vendor_core\n"
        )
        self.write(
            "application/deps.py", "from vendor_core import foo\nimport vendor_app\n"
        )
        config = self.project / "pyproject.toml"
        with config.open("a", encoding="utf-8") as file:
            file.write('\n[tool.cleanarch.allow-external]\ndomain = ["vendor_core"]\n')
            file.write('application = ["vendor_app"]\n')
        errors = self.check(1)["diagnostics"]
        self.assertEqual([entry["code"] for entry in errors], ["CA102"])
        self.assertIn("sqlite3", errors[0]["message"])
        self.write("domain/deps.py", "import vendor_app\n")
        self.assertIn("vendor_app", self.check(1)["diagnostics"][0]["message"])

    def test_fails_on_unclassified_or_ambiguous_sources(self) -> None:
        self.use_imports_profile()
        self.write("__init__.py", "from . import infrastructure\n")
        self.write("unlayered.py", "pass\n")
        self.write("domain/no_init/helper.py", "pass\n")
        self.write("domain/task/__init__.py", "pass\n")
        self.write("application/generated.py", "pass\n")
        (self.package / "domain" / "symlink.py").symlink_to(
            "../application/generated.py"
        )
        errors = self.check(1)["diagnostics"]
        self.assertEqual([entry["code"] for entry in errors], ["CA001"] * 5)

    def test_missing_imports_and_invalid_syntax_are_errors(self) -> None:
        self.use_imports_profile()
        self.write("application/invalid.py", "return 1\n")
        self.write(
            "application/missing.py",
            "from ..domain.unknown import Unknown\n"
            "from ... import other\n"
            "from task_demo import *\n",
        )
        errors = self.check(1)["diagnostics"]
        self.assertEqual(
            [entry["code"] for entry in errors], ["CA002", "CA103", "CA103", "CA103"]
        )

    def test_detects_common_dynamic_import_forms_without_executing_source(self) -> None:
        self.use_imports_profile()
        self.write(
            "bootstrap/plugins.py",
            "import importlib as modules\n"
            "from builtins import __import__ as load\n"
            "raise RuntimeError('Source code was executed by the checker')\n"
            "modules.import_module('task_demo.domain')\n"
            "__import__('task_demo.domain')\n",
        )
        errors = self.check(1)["diagnostics"]
        self.assertEqual([entry["code"] for entry in errors], ["CA104"] * 3)
        self.assertEqual([entry["location"]["line"] for entry in errors], [2, 4, 5])

    def test_existing_destination_is_preserved(self) -> None:
        config = self.project / "pyproject.toml"
        original = config.read_bytes()
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(["init", str(self.project), "--package", "other"]), 2)
        self.assertEqual(config.read_bytes(), original)

    def test_misspelled_configuration_key_is_an_error(self) -> None:
        self.replace_config(
            'profile = "strict"', 'profile = "strict"\nsource_root = "elsewhere"'
        )
        with contextlib.redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(main(["check", "--project", str(self.project)]), 2)
        self.assertIn("source_root", stderr.getvalue())

    def use_imports_profile(self) -> None:
        config = self.project / "pyproject.toml"
        contents = config.read_text(encoding="utf-8")
        config.write_text(
            contents.replace('profile = "strict"', 'profile = "imports"')
            .replace("require-models = true\n", "")
            .replace('test-profile = "layered"\n', ""),
            encoding="utf-8",
        )
        # These cases check the legacy import graph, whose fixture had no formal runtime.
        self.write("domain/workflow.py", "")
        self.write("domain/pricing.py", "")

    def replace_config(self, old: str, new: str) -> None:
        config = self.project / "pyproject.toml"
        original = config.read_text(encoding="utf-8")
        self.assertIn(old, original)
        config.write_text(original.replace(old, new), encoding="utf-8")

    def assert_diagnostics(self, *expected: str) -> None:
        diagnostics = self.check(1)["diagnostics"]
        codes = {item["code"] for item in diagnostics}
        self.assertTrue(set(expected) <= codes, diagnostics)

    def test_strict_layer_matrix_and_defining_exports(self) -> None:
        self.write(
            "adapters/bad_edges.py",
            "import task_demo.application.add_task\n"
            "from ..application.add_task import TaskRepository\n"
            "from ..domain.task import Task\n",
        )
        self.write(
            "infrastructure/bad_edges.py", "from ..adapters.console import run\n"
        )
        self.assert_diagnostics("CA101", "CA105")

    def test_strict_cycles_include_same_layer_imports(self) -> None:
        self.write(
            "application/left.py",
            "from __future__ import annotations\n"
            "from .right import right\n"
            "def left() -> int:\n"
            "    return right()\n",
        )
        self.write(
            "application/right.py",
            "from __future__ import annotations\n"
            "from .left import left\n"
            "def right() -> int:\n"
            "    return left()\n",
        )
        errors = self.check(1)["diagnostics"]
        self.assertEqual([item["code"] for item in errors], ["CA106"])
        self.assertIn("task_demo.application.left", errors[0]["message"])
        self.assertIn("task_demo.application.right", errors[0]["message"])

    def test_strict_layout_blocks_hidden_imports_and_reexports(self) -> None:
        self.write("application/__init__.py", "from .add_task import AddTask\n")
        self.write("application/ghost.pyi", "from .add_task import AddTask\n")
        self.write(
            "bootstrap/improper.py",
            "from __future__ import annotations\n"
            "from ..application.add_task import *\n"
            "def load() -> None:\n"
            "    from ..domain.task import Task\n",
        )
        self.assert_diagnostics("CA107", "CA108")

    def test_strict_resolves_bases_and_checks_protocol_bodies(self) -> None:
        self.write(
            "infrastructure/improper.py",
            "from __future__ import annotations\n"
            "from typing import final as seal\n"
            "from ..application.ports import TaskRepository\n"
            "@seal\n"
            "class Repo(TaskRepository):\n"
            "    pass\n",
        )
        self.write(
            "application/ports.py",
            "from __future__ import annotations\n"
            "from typing import Protocol as Contract\n"
            "from ..domain.task import Task\n"
            "class TaskRepository(Contract):\n"
            "    def save(self, task: Task) -> None:\n"
            "        print(task)\n",
        )
        self.assert_diagnostics("CA110", "CA112", "CA113")

    def test_strict_rejects_rebound_decorators_dynamic_classes_and_patching(
        self,
    ) -> None:
        self.write(
            "bootstrap/patching.py",
            "from __future__ import annotations\n"
            "from typing import final\n"
            "from ..infrastructure.sqlite_tasks import SQLiteTasks\n"
            "def final(value: object) -> object:\n"
            "    return value\n"
            "def patch() -> None:\n"
            "    class Hidden(SQLiteTasks):\n"
            "        pass\n"
            "    type('Dynamic', (SQLiteTasks,), {})\n"
            "    SQLiteTasks.save = patch\n",
        )
        self.assert_diagnostics("CA108", "CA110", "CA113")

    def test_strict_domain_requires_markers_for_enum_valued_records(
        self,
    ) -> None:
        self.write(
            "domain/states.py",
            "from __future__ import annotations\n"
            "from dataclasses import dataclass\n"
            "from enum import StrEnum\n"
            "from typing import final\n"
            "@final\n"
            "class State(StrEnum):\n"
            "    OPEN = 'open'\n"
            "    CLOSED = 'closed'\n"
            "@final\n"
            "@dataclass(frozen=True, slots=True, kw_only=True)\n"
            "class Record:\n"
            "    state: State\n"
            "    tags: tuple[str, ...] = ()\n"
            "    def close(self) -> Record:\n"
            "        if self.state == State.CLOSED:\n"
            "            raise ValueError('Already closed')\n"
            "        return Record(state=State.CLOSED, tags=self.tags)\n",
        )
        self.assert_diagnostics("CA150")

    def test_strict_rejects_mutable_domain_and_opaque_core_types(self) -> None:
        self.write(
            "domain/improper.py",
            "from __future__ import annotations\n"
            "from dataclasses import dataclass\n"
            "from typing import final\n"
            "import math\n"
            "@final\n"
            "@dataclass(frozen=True, slots=True, kw_only=True)\n"
            "class Record:\n"
            "    items: list[str] = []\n"
            "    def revise(self, value: str) -> None:\n"
            "        self.items.append(value)\n"
            "        self.items = [value]\n",
        )
        self.write(
            "application/unsafe.py",
            "from __future__ import annotations\n"
            "from typing import Any, cast\n"
            "def load(value: Any) -> str:\n"
            "    return cast(str, value)  # ty: ignore[invalid-return-type]\n",
        )
        self.assert_diagnostics("CA111", "CA117", "CA120", "CA122", "CA124")

    def test_strict_keeps_concrete_wiring_outside_adapters(self) -> None:
        self.write(
            "adapters/wiring.py",
            "from __future__ import annotations\n"
            "from ..application.add_task import AddTask\n"
            "from ..application.ports import TaskRepository\n"
            "def wire(repo: TaskRepository) -> AddTask:\n"
            "    factory = AddTask\n"
            "    return factory(repo)\n",
        )
        self.assert_diagnostics("CA118")

    def test_strict_use_case_boundary_uses_dtos_in_place_of_domain_types(self) -> None:
        self.write(
            "application/leak.py",
            "from __future__ import annotations\n"
            "from ..domain.task import Task\n"
            "def expose(task: Task) -> Task:\n"
            "    return task\n",
        )
        self.assert_diagnostics("CA119")

    def test_ci_can_require_the_strict_profile(self) -> None:
        self.use_imports_profile()
        with contextlib.redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(
                main(["check", "--project", str(self.project), "--require-strict"]), 2
            )
        self.assertIn("strict", stderr.getvalue())

    def test_third_party_dependencies_are_scoped_by_layer(self) -> None:
        dependency = "from entirely_new_sdk.client import Client\n"
        self.write("infrastructure/vendor.py", dependency)
        self.write("infrastructure/other_vendor.py", dependency)
        self.assertEqual(self.check(0)["diagnostics"], [])
        expected = {
            "src/task_demo/domain/vendor.py": "CA120",
            "src/task_demo/application/vendor.py": "CA116",
            "src/task_demo/adapters/vendor.py": "CA116",
            "src/task_demo/bootstrap/vendor.py": "CA116",
        }
        for path in expected:
            self.write(path.removeprefix("src/task_demo/"), dependency)
        self.assertEqual(
            {
                item["location"]["path"]: item["code"]
                for item in self.check(1)["diagnostics"]
            },
            expected,
        )

    def test_standard_library_io_stays_in_infrastructure(self) -> None:
        self.write(
            "infrastructure/other_db.py", "from sqlite3 import Connection, connect\n"
        )
        self.assertEqual(self.check(0)["diagnostics"], [])
        self.write("bootstrap/wrong_layer.py", "from sqlite3 import connect\n")
        self.write("adapters/wrong_capability.py", "from pathlib import Path\n")
        errors = self.check(1)["diagnostics"]
        self.assertEqual([error["code"] for error in errors], ["CA116", "CA116"])

    def test_import_reflection_stays_outside_the_strict_policy(self) -> None:
        self.write("infrastructure/reflect.py", "from importlib import import_module\n")
        self.assert_diagnostics("CA116")

    def test_default_deny_builtin_accepts_new_names_only_after_declarations(
        self,
    ) -> None:
        self.write(
            "adapters/unsafe.py",
            "from __future__ import annotations\n"
            "def load() -> str:\n"
            "    handler = getattr\n"
            "    return handler(object(), 'name')\n",
        )
        self.assert_diagnostics("CA113")

    def test_ports_have_immutable_payloads_and_no_dependency_on_use_cases(self) -> None:
        self.write(
            "application/ports.py",
            "from __future__ import annotations\n"
            "from typing import Protocol\n"
            "from ..domain.task import Task\n"
            "from .add_task import AddTask\n"
            "class TaskRepository(Protocol):\n"
            "    def save(self, task: list[Task]) -> None: ...\n",
        )
        self.assert_diagnostics("CA125", "CA126")

    def test_receiver_name_cannot_open_the_private_interface(self) -> None:
        self.write(
            "adapters/spoof.py",
            "from __future__ import annotations\n"
            "from ..application.add_task import AddTask\n"
            "def read(use_case: AddTask) -> object:\n"
            "    self = use_case\n"
            "    return self._repository\n",
        )
        self.assert_diagnostics("CA119", "CA127")

    def test_core_can_replace_values_but_cannot_write_to_injected_objects(self) -> None:
        self.write(
            "application/mutation.py",
            "from __future__ import annotations\n"
            "def _edit(data: list[int]) -> None:\n"
            "    data[0] = 1\n",
        )
        self.assert_diagnostics("CA128")

    def test_domain_recursion_and_unlisted_operator(self) -> None:
        self.write(
            "domain/recursion.py",
            "from __future__ import annotations\n"
            "def left(n: int) -> int:\n"
            "    return right(n)\n"
            "def right(n: int) -> int:\n"
            "    return left(n) ** 2\n",
        )
        self.assert_diagnostics("CA124", "CA130")

    def test_strict_source_uses_docstrings_instead_of_tool_comment_directives(
        self,
    ) -> None:
        self.write("adapters/comment.py", "# any tool directive\n")
        self.assert_diagnostics("CA117")

    def test_third_party_reexport_does_not_cross_the_infrastructure_boundary(
        self,
    ) -> None:
        self.write(
            "infrastructure/vendor.py", "from entirely_new_sdk.client import Client\n"
        )
        self.write(
            "bootstrap/vendor.py", "from ..infrastructure.vendor import Client\n"
        )
        self.assert_diagnostics("CA105")

    def test_third_party_type_only_import_is_rejected(self) -> None:
        self.write(
            "application/type_only.py",
            "from __future__ import annotations\n"
            "from typing import TYPE_CHECKING\n"
            "if TYPE_CHECKING:\n"
            "    from entirely_new_sdk.client import Client\n"
            "def _use(value: Client) -> None:\n"
            "    return None\n",
        )
        self.assert_diagnostics("CA108")
        content = (self.package / "application/type_only.py").read_text(
            encoding="utf-8"
        )
        self.write(
            "application/type_only.py",
            content.replace(
                "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    ", ""
            ),
        )
        self.assert_diagnostics("CA116")

    def test_legacy_infrastructure_grants_have_a_migration_error(self) -> None:
        config = self.project / "pyproject.toml"
        with config.open("a", encoding="utf-8") as file:
            file.write(
                '\n[tool.cleanarch.infrastructure.stdlib]\nothers = ["sqlite3.connect"]\n'
            )
        with contextlib.redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(main(["check", "--project", str(self.project)]), 2)
        self.assertIn("authorized by layer", stderr.getvalue())
