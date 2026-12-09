import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path

from cleanarch_gate.domain.proof_model import Proof, Query, Variable
from cleanarch_gate.infrastructure.project import ConfigError

Z3_VERSION = "4.15.0"
Z3_PACKAGE = "4.15.0.0"
VALUE = re.compile(r"\((v\d+)\s+(\(-\s+\d+\)|-?\d+|true|false)\)")


def verify_proofs(proofs: list[Proof], emit: Path | None) -> int:
    if not proofs:
        return 0
    exe = solver_executable()
    failed = False
    if emit is not None:
        emit.mkdir()
    for index, proof in enumerate(proofs, 1):
        folder = emit / f"{index:03d}-{proof.name}" if emit is not None else None
        if folder is not None:
            folder.mkdir()
        failed |= _verify_one(exe, proof, folder)
    return int(failed)


def solver_executable() -> str:
    override = os.environ.get("CLEANARCH_Z3")
    exe = (
        shutil.which(override)
        if override
        else shutil.which("z3", path=str(Path(sys.executable).parent))
    )
    if not exe:
        raise ConfigError(
            f"Install z3-solver=={Z3_PACKAGE} in the uv environment or set CLEANARCH_Z3."
        )
    version = _invoke([exe, "--version"])
    if not re.match(rf"Z3 version {re.escape(Z3_VERSION)}(?:\s|$)", version):
        raise ConfigError(
            f"Verification requires Z3 {Z3_VERSION}; got {version.strip()}."
        )
    return exe


def check_obligation(
    exe: str, variables: tuple[Variable, ...], query: Query, *, evidence: bool = True
) -> tuple[str, dict[str, int | bool | str]]:
    script = _script(variables, query)
    status = _invoke([exe, "-in", "-smt2"], script).strip()
    if evidence and status == "sat" and status != query.expected and variables:
        names = " ".join(variable.symbol for variable in variables)
        report = _invoke([exe, "-in", "-smt2"], script + f"(get-value ({names}))\n")
        return status, _counterexample(variables, report)
    return status, {}


def _verify_one(exe: str, proof: Proof, folder: Path | None) -> bool:
    results = []
    any_failure = False
    for index, query in enumerate(proof.queries, 1):
        script = _script(proof.variables, query)
        if folder is not None:
            (folder / f"{index:03d}.smt2").write_text(script, encoding="utf-8")
        status, evidence = check_obligation(exe, proof.variables, query)
        if status not in {"sat", "unsat"}:
            raise ConfigError(
                f"Z3 did not resolve {proof.name} / {query.title}: {status}"
            )
        if status != query.expected:
            any_failure = True
            explanation = (
                f"counterexample {json.dumps(evidence, ensure_ascii=False)}"
                if status == "sat"
                else "no witness exists"
            )
            print(
                f"{proof.location.path}:{proof.location.line}: CA161 {proof.name} / "
                f"{query.title}: {explanation}."
            )
        results.append(
            {
                "obligation": query.title,
                "expected": query.expected,
                "actual": status,
                "counterexample": evidence,
            }
        )
    if folder is not None:
        (folder / "report.json").write_text(
            json.dumps(
                {
                    "family": proof.family,
                    "source": asdict(proof.location),
                    "source_sha256": proof.source_sha256,
                    "obligations": results,
                },
                indent=2,
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
    if not any_failure:
        print(
            f"Z3 verified {proof.name} ({proof.family}, {len(proof.queries)} obligations)."
        )
    return any_failure


def _script(variables: tuple[Variable, ...], query: Query) -> str:
    statements = [
        "(set-logic QF_LIA)",
        "(set-option :produce-models true)",
        "(set-option :timeout 10000)",
    ]
    for variable in variables:
        sort = "Bool" if variable.sort == "bool" else "Int"
        statements.append(f"(declare-const {variable.symbol} {sort})")
        if variable.labels:
            statements.append(
                f"(assert (and (<= 0 {variable.symbol}) (< {variable.symbol} {len(variable.labels)})))"
            )
    statements.extend([f"(assert {query.assertion})", "(check-sat)"])
    return "\n".join(statements) + "\n"


def _counterexample(
    variables: tuple[Variable, ...], report: str
) -> dict[str, int | bool | str]:
    values = dict(VALUE.findall(report))
    if values.keys() != {variable.symbol for variable in variables}:
        raise ConfigError("Z3 returned an incomplete symbolic counterexample.")
    result: dict[str, int | bool | str] = {}
    for variable in variables:
        raw = values[variable.symbol]
        if raw in {"true", "false"}:
            result[variable.name] = raw == "true"
        else:
            number = -int(raw[2:-1]) if raw.startswith("(-") else int(raw)
            result[variable.name] = (
                variable.labels[number] if variable.labels else number
            )
    return result


def _invoke(command: list[str], script: str | None = None) -> str:
    try:
        result = subprocess.run(
            command,
            input=script,
            text=True,
            capture_output=True,
            check=False,
            timeout=20,
        )
    except subprocess.TimeoutExpired as exc:
        raise ConfigError("Z3 timed out while checking a proof obligation.") from exc
    if result.returncode or result.stderr:
        raise ConfigError(
            f"Z3 failed: {result.stderr.strip() or result.stdout.strip()}"
        )
    return result.stdout
