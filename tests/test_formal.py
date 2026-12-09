import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path

from cleanarch_gate.adapters.formal_python import collect_machines
from cleanarch_gate.application.tla import (
    coverage_diagnostics,
    reachable_states,
    render_model,
)
from cleanarch_gate.bootstrap.cli import main


class FormalTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.project = Path(directory.name) / "formal-demo"
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(
                main(
                    ["init", str(self.project), "--package", "formal_demo", "--basic"]
                ),
                0,
            )
        self.workflow = self.project / "src/formal_demo/domain/workflow.py"

    def mutate(self, old: str, new: str) -> None:
        source = self.workflow.read_text(encoding="utf-8")
        self.assertIn(old, source)
        self.workflow.write_text(source.replace(old, new), encoding="utf-8")

    def invoke(self, command: str, expected_code: int, *options: str) -> str:
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(
                main([command, "--project", str(self.project), *options]),
                expected_code,
                output.getvalue(),
            )
        return output.getvalue()

    def test_exact_finite_relation_and_source_provenance(self) -> None:
        data = self.workflow.read_bytes()
        machines, issues = collect_machines(
            {"formal_demo.domain.workflow": ("workflow.py", data)}
        )
        self.assertEqual(issues, [])
        (machine,) = machines
        self.assertEqual(machine.valuation_count, 6)
        self.assertEqual(
            reachable_states(machine), {(0, 0), (0, 1), (0, 2), (1, 1), (1, 2)}
        )
        attempt, complete = machine.actions
        self.assertEqual(len(attempt.edges), 3)
        self.assertEqual(len(complete.edges), 2)
        self.assertEqual(len(machine.source_sha256), 64)
        self.assertEqual(coverage_diagnostics(machine, reachable_states(machine)), [])
        tla, config = render_model(machine)
        self.assertIn("WF_s(Action_1)", tla)
        self.assertIn("PROPERTY Termination", config)

    def test_effectful_expressions_fail_before_model_execution(self) -> None:
        self.mutate("self.attempts + amount)", "self.attempts.bit_length())")
        output = self.invoke("check", 1)
        self.assertIn("CA150", output)
        self.assertIn("finite expression", output)

    def test_infinite_or_oversized_input_domains_fail(self) -> None:
        self.mutate('bounds={"amount": (1, 2)}', 'bounds={"amount": (1, 999999)}')
        self.assertIn("dimension exceeds", self.invoke("check", 1))

    def test_direct_construction_fails_at_the_application_call_site(self) -> None:
        path = self.project / "src/formal_demo/application/add_task.py"
        source = path.read_text(encoding="utf-8").replace(
            "from ..domain.workflow import TaskWorkflow",
            "from ..domain.workflow import TaskWorkflow, WorkflowState",
        )
        path.write_text(
            source.replace(
                "TaskWorkflow.start()",
                "TaskWorkflow(state=WorkflowState.DONE, attempts=0)",
            ),
            encoding="utf-8",
        )
        self.assertIn("CA153", self.invoke("check", 1))

    def test_dropping_all_models_fails_when_required(self) -> None:
        path = self.project / "src/formal_demo"
        self.workflow.write_text("", encoding="utf-8")
        (path / "domain/task.py").write_text("", encoding="utf-8")
        for relative in (
            "application/add_task.py",
            "application/ports.py",
            "bootstrap/__main__.py",
            "adapters/console.py",
            "infrastructure/sqlite_tasks.py",
        ):
            (path / relative).write_text("", encoding="utf-8")
        config = self.project / "pyproject.toml"
        contents = config.read_text(encoding="utf-8")
        config.write_text(
            contents.partition("[tool.cleanarch.infrastructure.stdlib]")[0],
            encoding="utf-8",
        )
        output = self.invoke("check", 1)
        self.assertIn("Declare at least one finite @machine", output)

    @unittest.skipUnless(
        os.environ.get("CLEANARCH_TEST_TLC"),
        "Set CLEANARCH_TEST_TLC with Java on PATH.",
    )
    def test_tlc_safety_counterexample_is_exported_with_business_names(self) -> None:
        self.mutate(" or self.attempts == 0", "")
        output_dir = self.project / "failed-model"
        output = self.invoke("model", 1, "--emit", str(output_dir))
        self.assertIn("Invariant Predicate_1 is violated", output)
        self.assertIn("CA151", output)
        (files,) = output_dir.iterdir()
        trace = json.loads((files / "counterexample.json").read_text(encoding="utf-8"))
        self.assertEqual(trace[-1]["fields"], {"attempts": 0, "state": "DONE"})
        self.assertEqual(trace[-1]["via"][0]["method"], "complete")

    @unittest.skipUnless(
        os.environ.get("CLEANARCH_TEST_TLC"),
        "Set CLEANARCH_TEST_TLC with Java on PATH.",
    )
    def test_tlc_detects_stuttering_when_weak_fairness_is_omitted(self) -> None:
        self.mutate(
            '@transition(bounds={"amount": (1, 2)}, fair=True)',
            '@transition(bounds={"amount": (1, 2)})',
        )
        output = self.invoke("model", 1)
        self.assertIn("Temporal properties were violated", output)
        self.assertIn("Stuttering", output)

    @unittest.skipUnless(
        os.environ.get("CLEANARCH_TEST_TLC"),
        "Set CLEANARCH_TEST_TLC with Java on PATH.",
    )
    def test_tlc_explores_recurrent_and_response_properties(self) -> None:
        self.workflow.write_text(REACTIVE, encoding="utf-8")
        output = self.invoke("model", 0)
        self.assertIn("2 reachable states", output)
        self.mutate("return not self.flag", "return self.flag and not self.enabled")
        self.assertIn("Temporal properties were violated", self.invoke("model", 1))

    @unittest.skipUnless(
        os.environ.get("CLEANARCH_TEST_TLC"),
        "Set CLEANARCH_TEST_TLC with Java on PATH.",
    )
    def test_tlc_rejects_reachable_out_of_bounds_writes(self) -> None:
        self.mutate(
            "attempts=self.attempts + amount)", "attempts=self.attempts + amount + 2)"
        )
        self.assertIn("Invariant TypeOK is violated", self.invoke("model", 1))

    @unittest.skipUnless(
        os.environ.get("CLEANARCH_TEST_TLC"),
        "Set CLEANARCH_TEST_TLC with Java on PATH.",
    )
    def test_tlc_rejects_nonterminal_states_without_an_enabled_transition(self) -> None:
        self.mutate("self.attempts + amount > 2", "self.attempts + amount > 0")
        self.assertIn("Invariant NoDeadEnd is violated", self.invoke("model", 1))

    @unittest.skipUnless(
        os.environ.get("CLEANARCH_TEST_TLC"),
        "Set CLEANARCH_TEST_TLC with Java on PATH.",
    )
    def test_tlc_rejects_business_transitions_that_do_not_change_state(self) -> None:
        self.mutate("attempts=self.attempts + amount)", "attempts=self.attempts)")
        self.assertIn("Invariant NoIdleTransition is violated", self.invoke("model", 1))


REACTIVE = """\
from __future__ import annotations

from dataclasses import dataclass
from typing import final
from cleanarch_gate.domain.formal import (
    cover, initial, invariant, leads_to, machine, predicate, progress, transition,
)


@final
@machine(terminating=False)
@dataclass(frozen=True, slots=True, kw_only=True)
class TaskWorkflow:
    flag: bool
    enabled: bool

    @staticmethod
    @initial
    def start() -> TaskWorkflow:
        return TaskWorkflow(flag=False, enabled=True)

    @transition(fair=True)
    def toggle(self) -> TaskWorkflow:
        return TaskWorkflow(flag=not self.flag, enabled=self.enabled)

    @invariant
    def stays_enabled(self) -> bool:
        return self.enabled

    @progress
    def repeatedly_on(self) -> bool:
        return self.flag

    @leads_to(goal="off")
    def when_on(self) -> bool:
        return self.flag

    @predicate
    def off(self) -> bool:
        return not self.flag

    @cover
    def reachable_off(self) -> bool:
        return not self.flag and self.enabled
"""
