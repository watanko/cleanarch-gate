import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path

from cleanarch_spec.adapters.smt_python import collect_proofs
from cleanarch_spec.bootstrap.cli import main


class ProofTest(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.project = Path(temp.name) / "example"
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(
                main(["init", str(self.project), "--package", "proof_demo", "--basic"]),
                0,
            )
        self.source = self.project / "src/proof_demo/domain/pricing.py"
        self.relation = self.project / "formal/tenant_access.als"

    def mutate(self, path: Path, old: str, new: str) -> None:
        content = path.read_text(encoding="utf-8")
        self.assertIn(old, content)
        path.write_text(content.replace(old, new, 1), encoding="utf-8")

    def invoke(self, command: str, expected: int, *args: str) -> str:
        with contextlib.redirect_stdout(io.StringIO()) as output:
            code = main([command, "--project", str(self.project), *args])
            self.assertEqual(code, expected, output.getvalue())
        return output.getvalue()

    def test_rejects_nonlinear_python_before_using_the_solver(self) -> None:
        self.mutate(self.source, "return requested\n", "return requested * subtotal\n")
        self.assertIn("literal multiplier", self.invoke("check", 1))

    def test_rejects_local_shadowing_of_an_inlined_function(self) -> None:
        self.mutate(
            self.source,
            "    return discount(subtotal, discount",
            "    discount = 1\n    return discount(subtotal, discount",
        )
        self.assertIn("CA124", self.invoke("check", 1))
        _, diagnostics = collect_proofs(
            {
                "proof_demo.domain.pricing": ("pricing.py", self.source.read_bytes()),
            }
        )
        self.assertTrue(
            any("local names distinct" in item.message for item in diagnostics)
        )

    def test_required_family_cannot_be_silently_removed(self) -> None:
        self.mutate(
            self.source, '@law(requires="subtotal >= 0 and requested >= 0")\n', ""
        )
        output = self.invoke("prove", 1, "--require-proofs")
        self.assertIn("Declare the required proof families: law", output)

    @unittest.skipUnless(
        os.environ.get("CLEANARCH_TEST_PROOFS"),
        "Set CLEANARCH_TEST_PROOFS with Z3 and Java installed.",
    )
    def test_solver_backends_and_reproducible_queries(self) -> None:
        artifacts = self.project / "artifacts"
        result = self.invoke("prove", 0, "--require-proofs", "--emit", str(artifacts))
        self.assertEqual(result.count("Z3 verified"), 5)
        self.assertIn("Alloy verified", result)
        reports = [
            json.loads(path.read_text(encoding="utf-8"))
            for path in (artifacts / "smt").glob("*/report.json")
        ]
        self.assertEqual(
            {report["family"] for report in reports},
            {
                "contract",
                "decision_table",
                "equivalent",
                "law",
                "fold_contract",
            },
        )
        receipt = artifacts / "relations/tenant_access/receipt.json"
        self.assertTrue(receipt.is_file())

    @unittest.skipUnless(
        os.environ.get("CLEANARCH_TEST_PROOFS"),
        "Set CLEANARCH_TEST_PROOFS with Z3 and Java installed.",
    )
    def test_failing_contract_reports_a_concrete_input(self) -> None:
        self.mutate(self.source, "return requested\n", "return requested + 1\n")
        result = self.invoke("prove", 1)
        self.assertIn("discount / postcondition: counterexample", result)
        self.assertIn('"requested":', result)

    @unittest.skipUnless(
        os.environ.get("CLEANARCH_TEST_PROOFS"),
        "Set CLEANARCH_TEST_PROOFS with Z3 and Java installed.",
    )
    def test_vacuous_precondition_is_rejected(self) -> None:
        self.mutate(
            self.source,
            "subtotal >= 0 and requested >= 0",
            "subtotal >= 0 and subtotal < 0",
        )
        self.assertIn(
            "precondition has an input: no witness exists", self.invoke("prove", 1)
        )

    @unittest.skipUnless(
        os.environ.get("CLEANARCH_TEST_PROOFS"),
        "Set CLEANARCH_TEST_PROOFS with Z3 and Java installed.",
    )
    def test_decision_gap_and_overlap_report_distinct_counterexamples(self) -> None:
        self.mutate(
            self.source, "if not flagged and amount >= 10000", "if amount >= 10000"
        )
        self.mutate(
            self.source,
            "if not flagged and amount < 10000",
            "if not flagged and amount < 9999",
        )
        result = self.invoke("prove", 1)
        self.assertIn("covers the input domain: counterexample", result)
        self.assertIn("mutually exclusive: counterexample", result)
        self.assertIn('"amount": 9999', result)

    @unittest.skipUnless(
        os.environ.get("CLEANARCH_TEST_PROOFS"),
        "Set CLEANARCH_TEST_PROOFS with Z3 and Java installed.",
    )
    def test_equivalence_and_law_are_proved_from_their_functions(self) -> None:
        self.mutate(self.source, "else subtotal\n", "else subtotal - 1\n")
        self.mutate(self.source, "requested)) == discount(", "requested)) != discount(")
        result = self.invoke("prove", 1)
        self.assertIn("results are equal: counterexample", result)
        self.assertIn("law holds: counterexample", result)

    @unittest.skipUnless(
        os.environ.get("CLEANARCH_TEST_PROOFS"),
        "Set CLEANARCH_TEST_PROOFS with Z3 and Java installed.",
    )
    def test_induction_step_fails_for_a_bug_in_the_python_loop(self) -> None:
        self.mutate(self.source, "total = total + item", "total = total + item + 1")
        result = self.invoke("prove", 1)
        self.assertIn("inductive step: counterexample", result)
        self.assertIn('"prefix_sum":', result)

    @unittest.skipUnless(
        os.environ.get("CLEANARCH_TEST_PROOFS"),
        "Set CLEANARCH_TEST_PROOFS with Z3 and Java installed.",
    )
    def test_alloy_finds_cross_tenant_counterexample(self) -> None:
        self.mutate(
            self.relation,
            "m.owner = d.workspace and m in d.delegates",
            "m.owner = d.workspace or m in d.delegates",
        )
        result = self.invoke("prove", 1)
        self.assertIn("counterexample for TenantIsolation", result)
        self.assertIn('"workspace":', result)

    @unittest.skipUnless(
        os.environ.get("CLEANARCH_TEST_PROOFS"),
        "Set CLEANARCH_TEST_PROOFS with Java installed.",
    )
    def test_alloy_witness_must_use_the_same_scope_as_the_assertion(self) -> None:
        self.mutate(
            self.relation, "check TenantIsolation for 4", "check TenantIsolation for 5"
        )
        self.assertIn("satisfiable run in the same scope", self.invoke("prove", 1))

    @unittest.skipUnless(
        os.environ.get("CLEANARCH_TEST_PROOFS"),
        "Set CLEANARCH_TEST_PROOFS with Z3 installed.",
    )
    def test_symbolic_paths_preserve_floor_division_and_short_circuit_rejection(
        self,
    ) -> None:
        with self.source.open("a", encoding="utf-8") as source:
            source.write("""

@contract(ensures="result * 3 <= amount and amount < result * 3 + 3")
def quotient(amount: int) -> int:
    return amount // 3


def guarded(amount: int) -> int:
    if amount == 0:
        raise ValueError("Zero is outside the operation.")
    return amount


@law()
def guard_preserves_result(amount: int) -> bool:
    return amount == 0 or guarded(amount) == amount
""")
        result = self.invoke("prove", 0)
        self.assertIn("quotient (contract", result)
        self.assertIn("guard_preserves_result (law", result)
