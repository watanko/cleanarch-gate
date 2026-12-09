import ast
import json
import os
import subprocess
import sys
from dataclasses import asdict, dataclass
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from cleanarch_gate.adapters.test_policy import TestSource
from cleanarch_gate.domain.formal_model import Machine
from cleanarch_gate.domain.policy import Layer
from cleanarch_gate.infrastructure.project import ConfigError

HYPOTHESIS_VERSION = "6.170.35"
TEST_TIMEOUT = 45


@dataclass(frozen=True, slots=True)
class TestResult:
    status: str
    executed: int = 0
    properties: int = 0
    output: str = ""
    model_checks: int = 0
    contracts: int = 0


def prepare_tests(
    root: Path, snapshot: dict[Path, bytes], tests: list[TestSource]
) -> None:
    for path, content in snapshot.items():
        _write(root / "src" / path, content)
    for test in tests:
        _write(root / test.path, test.content)
        for parent in test.path.parents:
            if parent == Path("."):
                break
            _write(root / parent / "__init__.py", b"")


def _write(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


def require_hypothesis() -> None:
    try:
        installed = version("hypothesis")
    except PackageNotFoundError:
        installed = None
    if installed != HYPOTHESIS_VERSION:
        raise ConfigError(
            f"Install hypothesis=={HYPOTHESIS_VERSION} in the uv project environment."
        )


def run_suite(
    root: Path, role: str, tests: list[TestSource], machines: tuple[Machine, ...] = ()
) -> TestResult:
    modules = [
        test.module
        for test in tests
        if test.role == role and test.path.name.startswith("test_")
    ]
    report = root / "test-result.json"
    report.unlink(missing_ok=True)
    if machines:
        (root / "machine-replay.json").write_text(
            json.dumps([asdict(machine) for machine in machines]), encoding="utf-8"
        )
    if role in {Layer.APPLICATION, Layer.INFRASTRUCTURE}:
        expected = [
            f"{case.path.as_posix()}:{definition.name}"
            for case in tests
            if case.role == "contracts"
            for definition in ast.parse(case.content).body
            if isinstance(definition, ast.FunctionDef)
            and definition.name.startswith("assert_")
        ]
        (root / "contract-cases.json").write_text(
            json.dumps(expected), encoding="utf-8"
        )
    env = {
        name: value
        for name, value in os.environ.items()
        if name
        in {"PATH", "SYSTEMROOT", "WINDIR", "LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH"}
    }
    env.update({"PYTHONPATH": str(root / "src"), "HOME": str(root), "PYTHONUTF8": "1"})
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-B", "-X", "utf8", "-c", CHILD, role, *modules],
            cwd=root,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=TEST_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return TestResult("timeout", output=f"{role} exceeded {TEST_TIMEOUT}s.")
    output = "\n".join(
        item.strip() for item in (result.stdout, result.stderr) if item.strip()
    )
    try:
        payload = json.loads(report.read_text(encoding="utf-8"))
        status = payload["status"]
        executed = payload["executed"]
        properties = payload["properties"]
        model_checks = payload["model_checks"]
        contracts = payload["contracts"]
        if result.returncode != 0 or status not in {"passed", "failed", "error"}:
            raise ValueError("runner exit or status")
        if any(
            type(value) is not int
            for value in (executed, properties, model_checks, contracts)
        ):
            raise ValueError("runner counts")
    except (OSError, ValueError, KeyError, TypeError):
        return TestResult(
            "error", output=output or "Test runner exited without a result."
        )
    return TestResult(status, executed, properties, output, model_checks, contracts)


CHILD = """
import io
import json
import sys
import traceback
import unittest
from importlib import import_module
from pathlib import Path

from hypothesis import is_hypothesis_test, settings, stateful
from cleanarch_gate.infrastructure.machine_replay import replay_machine

settings.register_profile(
    "cleanarch", derandomize=True, database=None, deadline=None, print_blob=True,
    max_examples=64, stateful_step_count=20,
)
settings.load_profile("cleanarch")
root = Path.cwd()
sys.path[:0] = [str(root / "src"), str(root)]
property_tests = set()
contract_calls = set()
contract_directory = Path(root / "tests" / "contracts")
active_test = None
run_state_machine = stateful.run_state_machine_as_test


def track_state_machine(*args, **kwargs):
    if active_test is not None:
        property_tests.add(active_test)
    return run_state_machine(*args, **kwargs)


stateful.run_state_machine_as_test = track_state_machine


def track_contract(frame, event, arg):
    if event == "call" and active_test is not None:
        code = frame.f_code
        if code.co_name.startswith("assert_"):
            path = Path(code.co_filename)
            if path.is_relative_to(contract_directory):
                contract_calls.add(f"{path.relative_to(root).as_posix()}:{code.co_name}")


def replay(model):
    module, _, name = model["name"].rpartition(".")
    return replay_machine(model, getattr(import_module(module), name))


class Result(unittest.TextTestResult):
    phase_errors = 0

    def startTest(self, test):
        global active_test
        active_test = test.id()
        super().startTest(test)

    def stopTest(self, test):
        global active_test
        active_test = None
        super().stopTest(test)

    def _check_phase(self, err):
        trace = err[2]
        while trace is not None and trace.tb_frame.f_code.co_name != "_callTestMethod":
            trace = trace.tb_next
        self.phase_errors += trace is None

    def addError(self, test, err):
        self._check_phase(err)
        super().addError(test, err)

    def addFailure(self, test, err):
        self._check_phase(err)
        super().addFailure(test, err)


role, *modules = sys.argv[1:]
suite = unittest.TestSuite()
loader = unittest.TestLoader()
problems = []
for module in modules:
    discovered = loader.loadTestsFromName(module)
    selected = [
        test for group in discovered if isinstance(group, unittest.TestSuite)
        for test in group if type(test).__module__ == module
    ]
    if loader.errors:
        problems.extend(loader.errors)
        loader.errors.clear()
    if not selected:
        problems.append(f"{module} has no concrete unittest methods.")
    for test in selected:
        if is_hypothesis_test(getattr(test, test._testMethodName)):
            property_tests.add(test.id())
    suite.addTests(selected)

output = io.StringIO()
executed = 0
model_checks = 0
status = "error"
if not problems:
    contracts_file = root / "contract-cases.json"
    expected = set(json.loads(contracts_file.read_text())) if contracts_file.is_file() else set()
    if expected:
        sys.setprofile(track_contract)
    try:
        result = unittest.TextTestRunner(stream=output, resultclass=Result, verbosity=2).run(suite)
    finally:
        if expected:
            sys.setprofile(None)
    executed = result.testsRun
    if result.skipped or result.expectedFailures or result.unexpectedSuccesses:
        problems.append("Layered tests must all execute and assert their promised behavior.")
    elif result.phase_errors:
        problems.append("A test fixture or suite failed to execute.")
    elif role == "domain" and not property_tests:
        problems.append("Domain tests must execute a Hypothesis property or state machine.")
    elif result.failures or result.errors:
        status = "failed"
    elif expected - contract_calls:
        problems.append(f"Run each port contract in {role}: {sorted(expected - contract_calls)}")
    elif result.wasSuccessful() and executed:
        status = "passed"
if status == "passed":
    model_file = root / "machine-replay.json"
    if model_file.is_file():
        try:
            model_checks = sum(replay(model) for model in json.loads(model_file.read_text()))
        except Exception:
            traceback.print_exc()
            status = "error"
if problems:
    print("\\n".join(problems), file=sys.stderr)
print(output.getvalue(), end="", file=sys.stderr)
(root / "test-result.json").write_text(
    json.dumps({
        "status": status, "executed": executed, "properties": len(property_tests),
        "model_checks": model_checks,
        "contracts": len(contract_calls),
    }),
    encoding="utf-8",
)
"""
