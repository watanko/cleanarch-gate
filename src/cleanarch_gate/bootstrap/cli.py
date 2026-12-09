import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path

from cleanarch_gate.adapters.formal_python import (
    Source,
    check_constructors,
    collect_machines,
)
from cleanarch_gate.adapters.python import parse_module
from cleanarch_gate.adapters.smt_python import collect_proofs
from cleanarch_gate.adapters.test_policy import check_test_policy
from cleanarch_gate.adapters.verification import check_verification_plan
from cleanarch_gate.application.check import check_dependencies
from cleanarch_gate.domain.model import Diagnostic, Location
from cleanarch_gate.domain.policy import PROOF_MARKERS, Role
from cleanarch_gate.infrastructure.alloy import relation_sources, verify_relations
from cleanarch_gate.infrastructure.mutation import DEFAULT_BUDGET, run_tests
from cleanarch_gate.infrastructure.project import ConfigError, inventory, load_project
from cleanarch_gate.infrastructure.scaffold import create_project
from cleanarch_gate.infrastructure.smt import verify_proofs
from cleanarch_gate.infrastructure.test_project import test_inventory
from cleanarch_gate.infrastructure.tlc import verify_models
from cleanarch_gate.infrastructure.verification import verify_source
from cleanarch_gate.infrastructure.verification_plan import load_verification_plan
from cleanarch_gate.infrastructure.verification_runtime import run_verification


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="cleanarch", description="Enforce Python layer dependencies."
    )
    commands = parser.add_subparsers(dest="command", required=True)

    check = commands.add_parser("check", help="Check all project source modules.")
    check.add_argument(
        "--project",
        type=Path,
        default=Path.cwd(),
        help="Directory with pyproject.toml.",
    )
    check.add_argument("--format", choices=("text", "json"), default="text")
    check.add_argument(
        "--require-strict",
        action="store_true",
        help="Require the strict policy in pyproject.toml.",
    )

    verify = commands.add_parser(
        "verify", help="Run the strict gate and isolated CI checks."
    )
    verify.add_argument("--project", type=Path, default=Path.cwd())
    verify.add_argument(
        "--require-models",
        action="store_true",
        help="Fail if domain declares no machine.",
    )
    verify.add_argument(
        "--emit-models",
        type=Path,
        help="New directory for formal verification artifacts.",
    )
    verify.add_argument(
        "--require-proofs",
        action="store_true",
        help="Require all additional proof families.",
    )
    verify.add_argument("--require-tests", action="store_true")
    verify.add_argument(
        "--mutate", action="store_true", help="Require a classified mutation result."
    )
    verify.add_argument("--test-report", type=Path)
    verify.add_argument("--require-verification", action="store_true")
    verify.add_argument("--verification-report", type=Path)
    verify.add_argument("--mutation-budget", type=int, default=DEFAULT_BUDGET)

    for name, help_text in (
        ("test", "Run the layer-owned unittest and Hypothesis suites."),
        ("mutate", "Run layer-owned tests against generated implementation mutations."),
    ):
        testing = commands.add_parser(name, help=help_text)
        testing.add_argument("--project", type=Path, default=Path.cwd())
        testing.add_argument("--test-report", type=Path)
        if name == "mutate":
            testing.add_argument("--mutation-budget", type=int, default=DEFAULT_BUDGET)

    model = commands.add_parser(
        "model", help="Extract and check the finite domain machines with TLC."
    )
    model.add_argument("--project", type=Path, default=Path.cwd())
    model.add_argument(
        "--emit",
        type=Path,
        help="New directory for TLA+, configuration, and counterexamples.",
    )

    prove = commands.add_parser(
        "prove", help="Run Z3 obligations and bounded Alloy checks."
    )
    prove.add_argument("--project", type=Path, default=Path.cwd())
    prove.add_argument(
        "--emit", type=Path, help="New directory for solver inputs and counterexamples."
    )
    prove.add_argument("--require-proofs", action="store_true")

    init = commands.add_parser(
        "init", help="Create a sample project in a new directory."
    )
    init.add_argument("directory", type=Path)
    init.add_argument("--package", required=True, help="Top-level Python package name.")
    init.add_argument(
        "--basic", action="store_true", help="Use the basic testing and formal example."
    )

    args = parser.parse_args(argv)
    try:
        if args.command == "init":
            create_project(args.directory, args.package, basic=args.basic)
            print(f"Created {args.directory} ({args.package}).")
            return 0
        if args.command == "verify":
            return _check(
                args.project,
                "text",
                require_strict=True,
                verify=True,
                require_models=args.require_models,
                require_proofs=args.require_proofs,
                emit=args.emit_models,
                require_tests=args.require_tests,
                mutation=args.mutate,
                test_report=args.test_report,
                require_verification=args.require_verification,
                verification_report=args.verification_report,
                mutation_budget=args.mutation_budget,
            )
        if args.command in {"test", "mutate"}:
            return _check(
                args.project,
                "text",
                require_strict=True,
                require_tests=True,
                run_test_suites=True,
                mutation=args.command == "mutate",
                test_report=args.test_report,
                mutation_budget=getattr(args, "mutation_budget", DEFAULT_BUDGET),
            )
        if args.command == "model":
            return _check(
                args.project,
                "text",
                require_strict=True,
                run_models=True,
                emit=args.emit,
            )
        if args.command == "prove":
            return _check(
                args.project,
                "text",
                require_strict=True,
                run_proofs=True,
                require_proofs=args.require_proofs,
                emit=args.emit,
            )
        return _check(args.project, args.format, require_strict=args.require_strict)
    except (ConfigError, OSError) as exc:
        print(f"cleanarch: {exc}", file=sys.stderr)
        return 2


def _check(
    root: Path,
    output_format: str,
    *,
    require_strict: bool,
    verify: bool = False,
    run_models: bool = False,
    emit: Path | None = None,
    require_models: bool = False,
    run_proofs: bool = False,
    require_proofs: bool = False,
    require_tests: bool = False,
    run_test_suites: bool = False,
    mutation: bool = False,
    test_report: Path | None = None,
    require_verification: bool = False,
    verification_report: Path | None = None,
    mutation_budget: int = DEFAULT_BUDGET,
) -> int:
    project = load_project(root)
    plan = (
        load_verification_plan(
            project.root, require_verification or verification_report is not None
        )
        if not (run_models or run_proofs)
        else None
    )
    if require_strict and not project.policy.strict:
        raise ConfigError("Set profile = 'strict' in [tool.cleanarch] for this check.")
    if (
        require_tests or mutation or test_report is not None
    ) and not project.layered_tests:
        raise ConfigError(
            "Set test-profile = 'layered' in [tool.cleanarch] for this check."
        )
    if mutation and mutation_budget < 1:
        raise ConfigError("--mutation-budget must be positive.")
    if plan is not None and (not project.policy.strict or not project.layered_tests):
        raise ConfigError(
            "Verification contracts require the strict source and layered test profiles."
        )
    if test_report is not None and (test_report.exists() or test_report.is_symlink()):
        raise ConfigError("--test-report requires a new file.")
    if verification_report is not None and (
        verification_report.exists()
        or verification_report.is_symlink()
        or (
            test_report is not None
            and test_report.resolve() == verification_report.resolve()
        )
    ):
        raise ConfigError("--verification-report requires a distinct new file.")
    sources, diagnostics = inventory(project)
    modules = []
    snapshot: dict[Path, bytes] = {}
    strict_sources: dict[str, Source] = {}
    for file in sources:
        path = file.path.relative_to(project.root).as_posix()
        try:
            content = file.path.read_bytes()
        except OSError as exc:
            diagnostics.append(
                Diagnostic(Location(path), "CA001", f"Read failed: {exc}")
            )
            continue
        module, errors = parse_module(
            file.module,
            path,
            file.is_package,
            content,
            policy=project.policy,
        )
        modules.append(module)
        diagnostics.extend(errors)
        if project.policy.strict:
            strict_sources[file.module] = (path, content)
        if verify or run_test_suites:
            snapshot[file.path.relative_to(project.source_root)] = content
    diagnostics.extend(
        check_dependencies(project.policy, modules, {file.module for file in sources})
    )
    machines = []
    proofs = []
    relations = []
    test_sources = []
    domain_sources = {}
    if project.policy.strict and not diagnostics:
        domain_sources = {
            module: source
            for module, source in strict_sources.items()
            if project.policy.role_of(module) == Role.DOMAIN
        }
        machines, model_diagnostics = collect_machines(domain_sources)
        proofs, proof_diagnostics = collect_proofs(domain_sources)
        relations = relation_sources(project.root)
        diagnostics.extend(proof_diagnostics)
        diagnostics.extend(model_diagnostics)
        if machines:
            diagnostics.extend(check_constructors(strict_sources, machines))
        if (
            (project.requires_models or require_models)
            and not machines
            and not model_diagnostics
        ):
            diagnostics.append(
                Diagnostic(
                    Location("pyproject.toml"),
                    "CA150",
                    "Declare at least one finite @machine in domain.",
                )
            )
        if require_proofs:
            missing = PROOF_MARKERS - {proof.family for proof in proofs}
            if not relations:
                missing = missing | {"Alloy relation"}
            if missing:
                diagnostics.append(
                    Diagnostic(
                        Location("pyproject.toml"),
                        "CA160",
                        f"Declare the required proof families: {', '.join(sorted(missing))}.",
                    )
                )
        if project.layered_tests and not (run_models or run_proofs):
            test_sources, test_diagnostics = test_inventory(project.root)
            diagnostics.extend(test_diagnostics)
            diagnostics.extend(
                check_test_policy(
                    project.policy, strict_sources, test_sources, project.test_external
                )
            )
            if plan is not None and not diagnostics:
                diagnostics.extend(
                    check_verification_plan(
                        plan,
                        project.policy,
                        strict_sources,
                        test_sources,
                        proofs,
                        machines,
                        {source.name for source in relations},
                    )
                )
    diagnostics.sort()

    if output_format == "json":
        print(
            json.dumps(
                {
                    "files_checked": len(modules),
                    "diagnostics": [asdict(item) for item in diagnostics],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    elif diagnostics:
        for item in diagnostics:
            loc = item.location
            print(f"{loc.path}:{loc.line}:{loc.column}: {item.code} {item.message}")
    else:
        print(f"Clean Architecture check passed ({len(modules)} Python files).")
        status = 0
        witnesses: dict[str, dict[str, object]] = {}
        if plan is not None:
            for entry in plan.conformance:
                witnesses.setdefault(entry.model, {}).update(
                    {case.command: None for case in entry.cases}
                )
        if verify or run_models:
            status = verify_models(machines, emit)
            if run_models:
                return status
        if verify or run_proofs:
            if emit is not None and not (verify and machines):
                emit.mkdir()
            smt_status = verify_proofs(proofs, emit / "smt" if emit else None)
            alloy_status = verify_relations(
                relations,
                emit / "relations" if emit else None,
                witnesses or None,
            )
            status = max(status, smt_status, alloy_status)
            if run_proofs or status:
                return status
        if verify:
            status = verify_source(
                snapshot, project.source_root.relative_to(project.root), test_sources
            )
            if status:
                return status
            if plan is not None:
                status = run_verification(
                    plan,
                    snapshot,
                    test_sources,
                    witnesses,
                    mutate=mutation,
                    report=verification_report,
                )
        if project.layered_tests and (verify or run_test_suites):
            test_status = run_tests(
                project.policy,
                snapshot,
                test_sources,
                domain_sources,
                proofs,
                machines,
                mutate=mutation,
                budget=mutation_budget,
                report=test_report,
            )
            return max(status, test_status)
    return int(bool(diagnostics))
