import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from cleanarch_gate.bootstrap.cli import main


class LayeredTestingTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name) / "demo"
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(
                main(["init", str(self.root), "--package", "task_demo", "--basic"]), 0
            )

    def run_gate(self, command: str, *args: str) -> tuple[int, str]:
        with contextlib.redirect_stdout(io.StringIO()) as output:
            status = main([command, "--project", str(self.root), *args])
        return status, output.getvalue()

    def add(self, location: str, contents: str) -> None:
        (self.root / location).write_text(contents, encoding="utf-8")

    def replace(self, location: str, before: str, after: str) -> None:
        path = self.root / location
        original = path.read_text(encoding="utf-8")
        self.assertIn(before, original)
        self.add(location, original.replace(before, after))

    def test_layer_imports_and_runner_hooks_are_enforced_in_helpers(self) -> None:
        self.add(
            "tests/domain/hidden.py",
            "from task_demo.infrastructure.sqlite_tasks import SQLiteTasks\n"
            "from unittest.mock import patch\n"
            "def load_tests(loader, tests, pattern):\n"
            "    from sqlite3 import connect\n"
            "    return tests  # ty: ignore\n",
        )
        status, output = self.run_gate("check", "--format", "json")
        self.assertEqual(status, 1, output)
        findings = json.loads(output)["diagnostics"]
        self.assertEqual([item["code"] for item in findings], ["CA171"] * 5)
        self.assertEqual(
            [item["location"]["line"] for item in findings], [1, 2, 3, 4, 5]
        )

    def test_third_party_exceptions_are_symbol_and_layer_scoped(self) -> None:
        self.add(
            "tests/infrastructure/driver.py", "from example_driver import Connection\n"
        )
        self.assertEqual(self.run_gate("check")[0], 1)
        config = self.root / "pyproject.toml"
        with config.open("a", encoding="utf-8") as file:
            file.write(
                "\n[tool.cleanarch.test-allow-external]\n"
                'infrastructure = ["example_driver:Connection"]\n'
            )
        status, output = self.run_gate("check")
        self.assertEqual(status, 0, output)
        self.add("tests/domain/driver.py", "from example_driver import Connection\n")
        status, output = self.run_gate("check")
        self.assertEqual(status, 1)
        self.assertIn("domain tests cannot import Connection", output)

    def test_required_profile_cannot_be_removed(self) -> None:
        self.replace("pyproject.toml", 'test-profile = "layered"\n', "")
        with contextlib.redirect_stderr(io.StringIO()) as error:
            status, _ = self.run_gate("verify", "--require-tests")
        self.assertEqual(status, 2)
        self.assertIn("test-profile", error.getvalue())

    def test_template_runs_hypothesis_replay_and_shared_contracts(self) -> None:
        report = self.root / "tests.json"
        status, output = self.run_gate("test", "--test-report", str(report))
        self.assertEqual(status, 0, output)
        suites = json.loads(report.read_text())["tests"]
        self.assertEqual(suites["domain"]["model_checks"], 26)
        self.assertEqual(suites["domain"]["properties"], 4)
        self.assertEqual(suites["application"]["contracts"], 1)
        self.assertEqual(suites["infrastructure"]["contracts"], 1)
        self.assertTrue(all(suite["executed"] for suite in suites.values()))

    def test_contract_must_run_against_a_fake_and_the_real_implementation(self) -> None:
        self.replace(
            "tests/application/test_add_task.py",
            "assert_repository_saves(self, repository, repository.titles)",
            "self.assertEqual(repository.titles(), [])",
        )
        status, output = self.run_gate("test")
        self.assertEqual(status, 1)
        self.assertIn("Run each port contract in application", output)

    def test_wrong_business_boundary_fails_the_owning_suite(self) -> None:
        self.replace("src/task_demo/domain/pricing.py", "10000", "10001")
        status, output = self.run_gate("test")
        self.assertEqual(status, 1)
        self.assertIn("test_decision_boundaries", output)
        self.assertIn("domain: failed", output)

    def test_mutation_report_keeps_other_layer_detection_and_budget_distinct(
        self,
    ) -> None:
        self.add(
            "tests/application/test_add_task.py",
            "from unittest import TestCase\n"
            "from task_demo.domain.task import Task\n"
            "from tests.contracts.task_repository import assert_repository_saves\n"
            "class FakeTasks:\n"
            "    def __init__(self) -> None:\n"
            "        self.titles: list[str] = []\n"
            "    def save(self, task: Task) -> None:\n"
            "        self.titles.append(task.title)\n"
            "class ApplicationTest(TestCase):\n"
            "    def test_port_contract(self) -> None:\n"
            "        fake = FakeTasks()\n"
            "        assert_repository_saves(self, fake, lambda: fake.titles)\n",
        )
        source = self.root / "src/task_demo/application/add_task.py"
        before = source.read_bytes()
        report = self.root / "mutations.json"
        status, output = self.run_gate(
            "mutate", "--mutation-budget", "5", "--test-report", str(report)
        )
        self.assertEqual(status, 1, output)
        variants = json.loads(report.read_text())["mutations"]
        port = next(
            variant
            for variant in variants
            if variant["operator"] == "omit-port-command"
        )
        self.assertEqual(port["status"], "survived")
        self.assertEqual(port["other_layers"], ["bootstrap"])
        self.assertTrue(any(variant["status"] == "unexecuted" for variant in variants))
        self.assertEqual(source.read_bytes(), before)

    def test_empty_unittest_module_is_an_execution_error(self) -> None:
        self.add("tests/domain/test_placeholder.py", "from unittest import TestCase\n")
        status, output = self.run_gate("test")
        self.assertEqual(status, 1)
        self.assertIn("test_placeholder has no concrete unittest methods", output)

    def test_fixture_assertions_and_skips_are_execution_errors(self) -> None:
        self.add(
            "tests/bootstrap/test_fixture.py",
            "from unittest import TestCase\n"
            "class StartupTest(TestCase):\n"
            "    def setUp(self) -> None:\n"
            "        self.assertTrue(False)\n"
            "    def test_ignored(self) -> None:\n"
            "        pass\n",
        )
        report = self.root / "fixture.json"
        status, output = self.run_gate("test", "--test-report", str(report))
        self.assertEqual(status, 1, output)
        self.assertIn("test fixture or suite", output)
        self.assertEqual(
            json.loads(report.read_text())["tests"]["bootstrap"]["status"], "error"
        )
        self.replace(
            "tests/bootstrap/test_fixture.py",
            "self.assertTrue(False)",
            'self.skipTest("disabled")',
        )
        status, output = self.run_gate("test")
        self.assertEqual(status, 1, output)
        self.assertIn("bootstrap: error", output)
        self.assertIn("Layered tests must all execute", output)
