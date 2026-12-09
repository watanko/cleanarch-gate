import hashlib
import io
import json
from contextlib import redirect_stdout
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from tempfile import TemporaryDirectory

from cleanarch_spec.adapters.formal_python import Source, collect_machines
from cleanarch_spec.adapters.mutation import Mutation, plan_mutations
from cleanarch_spec.adapters.smt_python import collect_proofs, mutation_equivalence
from cleanarch_spec.adapters.test_policy import TestSource
from cleanarch_spec.application.tla import reachable_states
from cleanarch_spec.domain.formal_model import Machine
from cleanarch_spec.domain.policy import LAYERS, Layer, Policy
from cleanarch_spec.domain.proof_model import Proof, Query, Variable
from cleanarch_spec.infrastructure.project import ConfigError
from cleanarch_spec.infrastructure.smt import check_obligation, solver_executable
from cleanarch_spec.infrastructure.test_runner import (
    prepare_tests,
    require_hypothesis,
    run_suite,
)
from cleanarch_spec.infrastructure.tlc import verify_models

DEFAULT_BUDGET = 200
CLASSIFIED = {"test-detected", "proof-detected", "equivalent"}


@dataclass(frozen=True, slots=True)
class Finding:
    status: str
    detail: str = ""
    counterexample: dict[str, int | bool | str] = field(default_factory=dict)
    other_layers: tuple[str, ...] = ()


def run_tests(
    policy: Policy,
    snapshot: dict[Path, bytes],
    tests: list[TestSource],
    domain: dict[str, Source],
    proofs: list[Proof],
    machines: list[Machine],
    *,
    mutate: bool,
    budget: int,
    report: Path | None,
) -> int:
    require_hypothesis()
    results = {}
    for role in LAYERS:
        with TemporaryDirectory(prefix="cleanarch-test-") as directory:
            root = Path(directory)
            prepare_tests(root, snapshot, tests)
            result = run_suite(
                root, role, tests, tuple(machines) if role == Layer.DOMAIN else ()
            )
        results[role] = asdict(result)
        print(
            f"{role}: {result.status} ({result.executed} tests, "
            f"{result.properties} Hypothesis entry points, {result.model_checks} replay checks, "
            f"{result.contracts} port contracts).",
            flush=True,
        )
        if result.status != "passed":
            print(result.output, flush=True)

    passed = all(result["status"] == "passed" for result in results.values())
    evidence: dict[str, object] = {
        "tests": results,
        "source_sha256": {
            path.as_posix(): hashlib.sha256(content).hexdigest()
            for path, content in sorted(snapshot.items())
        },
        "tests_sha256": {
            test.path.as_posix(): hashlib.sha256(test.content).hexdigest()
            for test in tests
        },
    }
    status = int(not passed)
    if mutate:
        if passed:
            findings = _analyze(
                policy,
                snapshot,
                tests,
                SymbolicTriage(domain, proofs, machines),
                budget,
            )
            evidence["mutations"] = findings
            status = int(
                not findings
                or any(item["status"] not in CLASSIFIED for item in findings)
            )
        else:
            evidence["mutation_status"] = "baseline-failed"
    if report is not None:
        with report.open("x", encoding="utf-8") as output:
            json.dump(evidence, output, indent=2, ensure_ascii=False)
            output.write("\n")
    return status


def _analyze(
    policy: Policy,
    snapshot: dict[Path, bytes],
    tests: list[TestSource],
    formal: "SymbolicTriage",
    budget: int,
) -> list[dict[str, object]]:
    try:
        plan = plan_mutations(policy, snapshot)
    except (ValueError, SyntaxError) as exc:
        raise ConfigError(str(exc)) from exc
    records = []
    for index, mutation in enumerate(plan):
        original = snapshot[mutation.path]
        changed = mutation.apply(original)
        if index >= budget:
            finding = Finding("unexecuted", "Mutation budget reached.")
        else:
            finding = _exercise(mutation, changed, snapshot, tests, formal)
        path, line = mutation.path.as_posix(), mutation.line
        evidence = f" {finding.counterexample}" if finding.counterexample else ""
        other = (
            f" (detected by other layers: {', '.join(finding.other_layers)})"
            if finding.other_layers
            else ""
        )
        print(
            f"{path}:{line}: {mutation.role} {mutation.operator} "
            f"{mutation.id}: {finding.status}{evidence}{other}.",
            flush=True,
        )
        records.append(
            {
                "id": mutation.id,
                "path": path,
                "line": line,
                "role": mutation.role,
                "operator": mutation.operator,
                "function": mutation.function,
                "mutant_sha256": hashlib.sha256(changed).hexdigest(),
                "edits": [asdict(edit) for edit in mutation.edits],
                **asdict(finding),
            }
        )
    if not records:
        print("No supported mutation sites were found.")
    for layer in LAYERS:
        counts: dict[str, int] = {}
        for record in records:
            if record["role"] == layer:
                key = str(record["status"])
                counts[key] = counts.get(key, 0) + 1
        print(f"Mutation results for {layer}: {json.dumps(counts, sort_keys=True)}")
    return records


def _exercise(
    mutation: Mutation,
    changed: bytes,
    snapshot: dict[Path, bytes],
    tests: list[TestSource],
    formal: "SymbolicTriage",
) -> Finding:
    altered = {**snapshot, mutation.path: changed}
    with TemporaryDirectory(prefix="cleanarch-mutant-") as directory:
        root = Path(directory)
        prepare_tests(root, altered, tests)
        result = run_suite(root, mutation.role, tests)
    if result.status == "failed":
        return Finding("test-detected", result.output)
    if result.status != "passed":
        return Finding(result.status, result.output)
    finding = (
        formal.analyze(mutation, changed)
        if mutation.role == Layer.DOMAIN
        else Finding("survived", "The owning test suite passed.")
    )
    if finding.status != "survived":
        return finding

    other_layers = []
    for role in LAYERS[LAYERS.index(mutation.role) + 1 :]:
        with TemporaryDirectory(prefix="cleanarch-mutant-") as directory:
            root = Path(directory)
            prepare_tests(root, altered, tests)
            other_result = run_suite(root, role, tests)
        if other_result.status == "failed":
            other_layers.append(role)
    return replace(finding, other_layers=tuple(other_layers))


class SymbolicTriage:
    def __init__(
        self, sources: dict[str, Source], proofs: list[Proof], machines: list[Machine]
    ) -> None:
        self.sources = sources
        self.proofs = {proof.name: proof for proof in proofs}
        self.machines = {machine.name: machine for machine in machines}
        self.baseline_models: dict[str, int] = {}
        self.exe: str | None = None
        self.cache: dict[tuple[tuple[Variable, ...], Query], str] = {}

    def analyze(self, mutation: Mutation, changed: bytes) -> Finding:
        original = self.sources.get(mutation.module)
        if original is None:
            return Finding("survived")
        sources = {**self.sources, mutation.module: (original[0], changed)}
        try:
            owner, dot, method = mutation.function.partition(".")
            machine = self.machines.get(f"{mutation.module}.{owner}") if dot else None
            if machine is not None:
                return self._check_machine(machine, sources, method)
            proofs, diagnostics = collect_proofs(sources)
            proof_finding = self._compare_obligations(proofs)
            if proof_finding is not None:
                return proof_finding
            if diagnostics:
                return Finding(
                    "survived", "The mutant exceeded the supported proof language."
                )
            model = mutation_equivalence(
                self.sources, mutation.module, changed, mutation.function
            )
            if model is not None:
                variables, query = model
                status, counterexample = self._check(variables, query)
                if status == "unsat":
                    return Finding(
                        "equivalent",
                        "Z3 proved equal results and totality on all typed inputs.",
                    )
                if status == "sat":
                    return Finding(
                        "survived",
                        "A typed input distinguishes behavior or encounters rejection.",
                        counterexample,
                    )
                return Finding("inconclusive", f"Z3 returned {status}.")
        except ConfigError as exc:
            return Finding("inconclusive", str(exc))
        return Finding("survived")

    def _check_machine(
        self, original: Machine, sources: dict[str, Source], method: str
    ) -> Finding:
        models, diagnostics = collect_machines(sources)
        if diagnostics:
            return Finding(
                "survived", "The mutant exceeded the supported machine language."
            )
        mutant = next((model for model in models if model.name == original.name), None)
        if mutant is None:
            return Finding("inconclusive", "The mutant machine could not be extracted.")
        # This operator changes only a predicate body. Its observations are
        # derived from the fixed transition graph and closed machine constructors.
        reachable = reachable_states(original)
        before = next(
            (
                predicate
                for predicate in original.predicates
                if predicate.name == method
            ),
            None,
        )
        after = next(
            (predicate for predicate in mutant.predicates if predicate.name == method),
            None,
        )
        if (
            before is not None
            and after is not None
            and (
                reachable.intersection(before.accepts)
                == reachable.intersection(after.accepts)
            )
        ):
            return Finding(
                "equivalent",
                "Finite-model comparison proved the predicate equal on reachable states.",
            )
        with redirect_stdout(io.StringIO()) as output:
            if original.name not in self.baseline_models:
                self.baseline_models[original.name] = verify_models([original], None)
        if self.baseline_models[original.name]:
            return Finding(
                "inconclusive", output.getvalue() or "Original TLC model failed."
            )
        with redirect_stdout(io.StringIO()) as output:
            status = verify_models([mutant], None)
        if status:
            return Finding("proof-detected", output.getvalue())
        return Finding(
            "survived", "TLC and the owning tests accepted the changed behavior."
        )

    def _compare_obligations(self, proofs: list[Proof]) -> Finding | None:
        for proof in proofs:
            original = self.proofs.get(proof.name)
            if original is None or original.variables != proof.variables:
                continue
            old_queries = {query.title: query for query in original.queries}
            for query in proof.queries:
                old = old_queries.get(query.title)
                if old is None or old == query:
                    continue
                key = (original.variables, old)
                if key not in self.cache:
                    self.cache[key] = self._check(*key, evidence=False)[0]
                if self.cache[key] != old.expected:
                    return Finding(
                        "inconclusive",
                        f"Original obligation unresolved or violated: {proof.name} / {old.title}.",
                    )
                status, evidence = self._check(proof.variables, query)
                if status not in {"sat", "unsat"}:
                    return Finding(
                        "inconclusive",
                        f"Z3 returned {status} for {proof.name} / {query.title}.",
                    )
                if status != query.expected:
                    return Finding(
                        "proof-detected", f"{proof.name} / {query.title}", evidence
                    )
        return None

    def _check(
        self,
        variables: tuple[Variable, ...],
        query: Query,
        *,
        evidence: bool = True,
    ) -> tuple[str, dict[str, int | bool | str]]:
        if self.exe is None:
            self.exe = solver_executable()
        return check_obligation(self.exe, variables, query, evidence=evidence)
