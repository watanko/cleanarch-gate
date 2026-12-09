import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from cleanarch_gate.bootstrap.cli import main
from cleanarch_gate.infrastructure.test_project import test_inventory
from cleanarch_gate.infrastructure.verification_runtime import _run


class VerificationTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.project = Path(directory.name) / "demo"
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(
                main(["init", str(self.project), "--package", "task_demo"]), 0
            )

    def replace(self, path: str, before: str, after: str) -> None:
        file = self.project / path
        original = file.read_text(encoding="utf-8")
        self.assertIn(before, original)
        file.write_text(original.replace(before, after, 1), encoding="utf-8")

    def check(self) -> tuple[int, str]:
        with (
            contextlib.redirect_stdout(io.StringIO()) as out,
            contextlib.redirect_stderr(out),
        ):
            status = main(["check", "--project", str(self.project), "--format", "json"])
        return status, out.getvalue()

    def test_enforces_write_budget_for_every_registered_operation(self) -> None:
        self.replace(
            "src/task_demo/application/add_task.py",
            "self._repository.save(task)",
            "self._repository.save(task)\n        self._repository.save(task)",
        )
        status, out = self.check()
        self.assertEqual(status, 1, out)
        results = json.loads(out)["diagnostics"]
        self.assertTrue(
            any(
                item["code"] == "CA180" and "write budget" in item["message"]
                for item in results
            )
        )

    def test_added_public_operation_requires_its_own_contract(self) -> None:
        source = self.project / "src/task_demo/application/untracked.py"
        source.write_text(
            "from __future__ import annotations\n\ndef status() -> str:\n    return 'ready'\n"
        )
        status, out = self.check()
        self.assertEqual(status, 1, out)
        self.assertIn(
            "Declare operation for task_demo.application.untracked.status", out
        )
        self.assertIn(
            "Bind task_demo.application.untracked.status to at least one verification rule",
            out,
        )

    def test_scope_rejects_misbound_proof(self) -> None:
        self.replace("verification.toml", 'reference = "contract"', 'reference = "law"')
        status, out = self.check()
        self.assertEqual(status, 1, out)
        self.assertIn("discount_bounds has no proof evidence", out)

    def test_previous_schema_must_match_its_release_hash(self) -> None:
        self.replace("migrations/0001.sql", "TEXT NOT NULL", "TEXT")
        status, out = self.check()
        self.assertEqual(status, 2, out)
        self.assertIn("Published migration hashes differ", out)

    def test_evidence_requires_entry_call_inside_the_named_test(self) -> None:
        self.replace(
            "tests/domain/test_pricing.py",
            "self.assertEqual(review(9999, False), Review.APPROVE)\n"
            "        self.assertEqual(review(10000, False), Review.ESCALATE)\n"
            "        self.assertEqual(review(10000, True), Review.DENY)",
            "self.assertEqual(1, 1)",
        )
        source = self.project / "src"
        snapshot = {
            path.relative_to(source): path.read_bytes() for path in source.rglob("*.py")
        }
        tests, errors = test_inventory(self.project)
        self.assertEqual(errors, [])
        result = _run(
            snapshot,
            tests,
            "test",
            {
                "name": "decision_table_boundary",
                "target": "task_demo.domain.pricing.review",
                "reference": "tests.domain.test_pricing.PricingTest.test_decision_boundaries",
            },
            (),
            {},
            {},
        )
        self.assertEqual(result["status"], "failed", result)
        self.assertIn("Fixture did not invoke", result["message"])
