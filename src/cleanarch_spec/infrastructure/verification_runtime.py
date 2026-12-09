import hashlib
import json
import os
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory

from cleanarch_spec.adapters.test_policy import TestSource
from cleanarch_spec.adapters.transaction_mutation import transaction_mutations
from cleanarch_spec.domain.verification import VerificationPlan
from cleanarch_spec.infrastructure.test_runner import prepare_tests
from cleanarch_spec.infrastructure.verification_plan import migration_digest

CHILD = """
from importlib import import_module
from cleanarch_spec.infrastructure.verification_worker import main
main(import_module)
"""


def run_verification(
    plan: VerificationPlan,
    snapshot: dict[Path, bytes],
    tests: list[TestSource],
    witnesses: dict[str, dict[str, object]],
    *,
    mutate: bool,
    report: Path | None,
) -> int:
    phases: list[dict[str, object]] = []

    def run(phase: str, spec: dict, **options: object) -> dict:
        return _run(snapshot, tests, phase, spec, plan.scripts, witnesses, options)

    for entry in plan.transactions:
        result = run("transaction", asdict(entry))
        phases.append({"phase": "transaction", "target": entry.target, **result})
        if not mutate or result.get("status") != "passed":
            continue
        try:
            path, variants = transaction_mutations(snapshot, entry.implementation)
        except (KeyError, ValueError, StopIteration) as exc:
            phases.append(
                {
                    "phase": "transaction-mutation",
                    "target": entry.target,
                    "status": "error",
                    "message": str(exc),
                }
            )
            continue
        for operator, replacement in variants.items():
            outcome = _run(
                {**snapshot, path: replacement},
                tests,
                "transaction",
                asdict(entry),
                plan.scripts,
                witnesses,
                {},
            )
            detector = outcome.get("status")
            # Constraint errors and SQLite transaction errors are observed by the
            # original fixture after the mutant has reached the bound operation.
            detected = detector == "failed" or (
                detector == "error"
                and str(outcome.get("message", "")).startswith("IntegrityError:")
            )
            phases.append(
                {
                    "phase": "transaction-mutation",
                    "target": entry.target,
                    "operator": operator,
                    "status": "passed" if detected else "failed",
                    "outcome": outcome,
                    "mutant_sha256": hashlib.sha256(replacement).hexdigest(),
                }
            )
    for entry in plan.conformance:
        phases.append(
            {
                "phase": "conformance",
                "target": entry.target,
                **run("conformance", asdict(entry)),
            }
        )
    migration_targets = sorted(
        {rule.target for rule in plan.rules if rule.evidence == "migration"}
    )
    phases.append(
        {
            "phase": "migration",
            **run("migration", asdict(plan.migration), targets=migration_targets),
        }
    )
    for rule in plan.rules:
        if rule.evidence == "test":
            phases.append(
                {
                    "phase": "test",
                    "target": rule.target,
                    "reference": rule.reference,
                    **run("test", asdict(rule)),
                }
            )
    rules = []
    for rule in plan.rules:
        if rule.evidence in {"proof", "model"}:
            status = "passed"
        else:
            matched = [
                result
                for result in phases
                if result["phase"] == rule.evidence
                and (
                    rule.evidence == "migration" or result.get("target") == rule.target
                )
                and (
                    rule.evidence != "test" or result.get("reference") == rule.reference
                )
            ]
            status = (
                "passed"
                if matched and all(result["status"] == "passed" for result in matched)
                else "failed"
            )
        rules.append({**asdict(rule), "status": status})
    for phase in phases:
        tag = phase.get("operator", phase.get("target", "SQLite"))
        print(f"{phase['phase']} {tag}: {phase['status']}", flush=True)
        if phase["status"] != "passed":
            print(
                f"CA181 {phase.get('message', phase.get('outcome', 'Verification failed.'))}",
                flush=True,
            )
    if report is not None:
        with report.open("x", encoding="utf-8") as output:
            json.dump(
                {
                    "scripts_sha256": migration_digest(plan.scripts),
                    "source_sha256": {
                        path.as_posix(): hashlib.sha256(contents).hexdigest()
                        for path, contents in sorted(snapshot.items())
                    },
                    "fixtures_sha256": {
                        test.path.as_posix(): hashlib.sha256(test.content).hexdigest()
                        for test in tests
                        if test.role == "verification"
                    },
                    "alloy_witness_sha256": hashlib.sha256(
                        json.dumps(witnesses, sort_keys=True).encode()
                    ).hexdigest(),
                    "phases": phases,
                    "rules": rules,
                },
                output,
                ensure_ascii=False,
                indent=2,
            )
            output.write("\n")
    return int(any(record["status"] != "passed" for record in (*phases, *rules)))


def _run(
    snapshot: dict[Path, bytes],
    tests: list[TestSource],
    phase: str,
    spec: dict,
    scripts: tuple[str, ...],
    witnesses: dict[str, dict[str, object]],
    options: dict[str, object],
) -> dict:
    with TemporaryDirectory(prefix="cleanarch-verification-") as directory:
        root = Path(directory)
        prepare_tests(root, snapshot, tests)
        (root / "verification-input.json").write_text(
            json.dumps(
                {
                    "phase": phase,
                    "spec": spec,
                    "scripts": scripts,
                    "witnesses": witnesses,
                    **options,
                }
            ),
            encoding="utf-8",
        )
        env = {
            name: value
            for name, value in os.environ.items()
            if name
            in {"PATH", "SYSTEMROOT", "WINDIR", "LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH"}
        }
        env.update({"HOME": directory, "PYTHONPATH": str(root / "src")})
        try:
            process = subprocess.run(
                [sys.executable, "-I", "-B", "-X", "utf8", "-c", CHILD],
                cwd=root,
                env=env,
                capture_output=True,
                text=True,
                timeout=40,
                check=False,
            )
            if process.returncode:
                return {
                    "status": "error",
                    "message": process.stderr.strip() or process.stdout.strip(),
                }
            return json.loads(
                (root / "verification-result.json").read_text(encoding="utf-8")
            )
        except (subprocess.TimeoutExpired, ValueError, OSError) as exc:
            return {"status": "error", "message": str(exc)}
