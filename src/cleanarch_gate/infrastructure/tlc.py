import hashlib
import json
import os
import re
import shutil
import subprocess
from importlib.resources import as_file, files
from pathlib import Path
from tempfile import TemporaryDirectory

from cleanarch_gate.application.tla import (
    coverage_diagnostics,
    reachable_states,
    render_model,
    source_map,
)
from cleanarch_gate.domain.formal_model import Dimension, Machine, State
from cleanarch_gate.infrastructure.project import ConfigError

TLC_SHA256 = "936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88"
DISTINCT_STATES = re.compile(r"([\d,]+) distinct states found")
FAILED_INVARIANT = re.compile(r"Invariant Predicate_(\d+) is violated")
TRACE_STATE = re.compile(r"(?m)^\s*(?:/\\\s*)?s = <<([-\d, ]*)>>")
TLC_VIOLATIONS = {10, 11, 12, 13, 14}


def verify_models(machines: list[Machine], emit: Path | None) -> int:
    if not machines:
        print("No finite domain machines declared.")
        return 0
    java_home = os.environ.get("JAVA_HOME")
    default_java = str(Path(java_home) / "bin" / "java") if java_home else "java"
    java = shutil.which(os.environ.get("CLEANARCH_JAVA", default_java))
    if not java:
        raise ConfigError("Install Java 11+ or point CLEANARCH_JAVA to its executable.")
    if emit is not None:
        emit.mkdir()
    bundle = files("cleanarch_gate.infrastructure").joinpath("tla2tools.jar")
    statuses = []
    with (
        as_file(bundle) as jar,
        TemporaryDirectory(prefix="cleanarch-tlc-") as directory,
    ):
        if hashlib.sha256(jar.read_bytes()).hexdigest() != TLC_SHA256:
            raise ConfigError("Bundled TLC archive failed its checksum.")
        for index, machine in enumerate(machines, 1):
            workspace = Path(directory) / str(index)
            workspace.mkdir()
            destination = emit / machine.name if emit is not None else None
            if destination is not None:
                destination.mkdir()
            statuses.append(_verify(java, jar, machine, workspace, destination))
    return max(statuses)


def _verify(
    java: str, jar: Path, machine: Machine, workspace: Path, destination: Path | None
) -> int:
    try:
        tla, config = render_model(machine)
    except ValueError as exc:
        print(f"{machine.location.path}:{machine.location.line}: CA150 {exc}")
        return 1
    artifacts = {
        "CleanArchModel.tla": tla,
        "CleanArchModel.cfg": config,
        "source-map.json": json.dumps(source_map(machine), ensure_ascii=False, indent=2)
        + "\n",
    }
    for name, content in artifacts.items():
        (workspace / name).write_text(content, encoding="utf-8")
        if destination is not None:
            (destination / name).write_text(content, encoding="utf-8")
    print(
        f"Checking TLA+ model {machine.name} ({machine.valuation_count} declared states).",
        flush=True,
    )
    try:
        run = subprocess.run(
            [
                java,
                "-Xmx512m",
                "-XX:+UseParallelGC",
                "-cp",
                str(jar),
                "tlc2.TLC",
                "-workers",
                "1",
                "-config",
                "CleanArchModel.cfg",
                "CleanArchModel.tla",
            ],
            cwd=workspace,
            check=False,
            capture_output=True,
            text=True,
            timeout=120,
        )
    except subprocess.TimeoutExpired as exc:
        raise ConfigError(f"TLC timed out while checking {machine.name}.") from exc
    log = run.stdout + run.stderr
    if destination is not None:
        (destination / "tlc.txt").write_text(log, encoding="utf-8")
    if run.returncode in TLC_VIOLATIONS:
        location = machine.location
        if match := FAILED_INVARIANT.search(log):
            index = int(match[1]) - 1
            if 0 <= index < len(machine.predicates):
                location = machine.predicates[index].location
        trace = _trace(machine, log)
        if destination is not None:
            (destination / "counterexample.json").write_text(
                json.dumps(trace, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
        print(f"{location.path}:{location.line}: CA151 TLC found a counterexample.")
        for index, step in enumerate(trace[:20], 1):
            print(f"  State {index}: {json.dumps(step, ensure_ascii=False)}")
        print(log.rstrip())
        return 1
    if run.returncode:
        raise ConfigError(
            f"TLC failed for {machine.name} (exit code {run.returncode}).\n{log.rstrip()}"
        )
    counts = DISTINCT_STATES.findall(log)
    reachable = reachable_states(machine)
    if (
        not counts
        or "Model checking completed. No error has been found." not in log
        or int(counts[-1].replace(",", "")) != len(reachable)
    ):
        raise ConfigError(
            f"TLC completion or independent state-count agreement failed for {machine.name}.\n{log.rstrip()}"
        )
    diagnostics = coverage_diagnostics(machine, reachable)
    for item in diagnostics:
        print(f"{item.location.path}:{item.location.line}: {item.code} {item.message}")
    if diagnostics:
        return 1
    print(
        f"TLC verified the declared properties for {len(reachable)} reachable states of {machine.name}."
    )
    return 0


def _trace(machine: Machine, log: str) -> list[dict[str, object]]:
    states: list[State] = [
        tuple(int(value) for value in match.split(","))
        for match in TRACE_STATE.findall(log)
        if match.strip()
    ]
    transitions: dict[tuple[State, State], list[dict[str, object]]] = {}
    for action in machine.actions:
        for edge in action.edges:
            transitions.setdefault((edge.before, edge.after), []).append(
                {
                    "method": action.name,
                    "line": action.location.line,
                    "arguments": _decode(edge.arguments, action.parameters),
                }
            )
    trace: list[dict[str, object]] = []
    previous = None
    for state in states:
        trace.append(
            {
                "fields": _decode(state, machine.fields),
                "via": transitions.get((previous, state), [])
                if previous is not None
                else [],
            }
        )
        previous = state
    return trace


def _decode(
    state: State,
    dimensions: tuple[Dimension, ...],
) -> dict[str, int | bool | str]:
    result = {}
    for value, dimension in zip(state, dimensions, strict=True):
        if isinstance(value, int) and 0 <= value < len(dimension.labels):
            result[dimension.name] = dimension.labels[value]
        elif dimension.sort == "bool":
            result[dimension.name] = bool(value)
        else:
            result[dimension.name] = value
    return result
