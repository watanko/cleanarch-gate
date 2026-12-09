from collections import defaultdict, deque
from collections.abc import Iterable
from dataclasses import asdict

from cleanarch_gate.domain.formal_model import Dimension, Machine, Scalar, State
from cleanarch_gate.domain.model import Diagnostic


def render_model(machine: Machine) -> tuple[str, str]:
    lines = [
        "---- MODULE CleanArchModel ----",
        "EXTENDS Integers, Sequences",
        r"\* Generated from the validated Python domain methods.",
        f"\\* {machine.name} at {machine.location.path}:{machine.location.line}",
        "VARIABLE s",
        "",
        f"Init == s = {_tuple(machine.initial)}",
        "TypeOK ==",
        f"    /\\ Len(s) = {len(machine.fields)}",
    ]
    lines.extend(
        f"    /\\ s[{index}] \\in {_dimension(field)}"
        for index, field in enumerate(machine.fields, 1)
    )
    lines.append("")
    for index, action in enumerate(machine.actions, 1):
        lines.extend(
            [
                f"\\* {action.name} at line {action.location.line}; rows are <<from, event arguments, to>>.",
                f"Rows_{index} == "
                + _set(
                    f"<<{_tuple(edge.before)}, {_tuple(edge.arguments)}, {_tuple(edge.after)}>>"
                    for edge in action.edges
                ),
                f"Action_{index} == \\E row \\in Rows_{index}: s = row[1] /\\ s' = row[3]",
                "",
            ]
        )
    action_indexes = range(1, len(machine.actions) + 1)
    lines.append(
        "Rows == " + " \\cup ".join(f"Rows_{index}" for index in action_indexes)
    )
    lines.append(
        "Next == " + " \\/ ".join(f"Action_{index}" for index in action_indexes)
    )
    invariants = ["TypeOK", "NoDeadEnd", "NoIdleTransition", "ClosedTerminal"]
    properties = []
    temporal_definitions = []
    terminal = "FALSE"
    predicate_indexes = {
        predicate.name: index for index, predicate in enumerate(machine.predicates, 1)
    }
    for index, predicate in enumerate(machine.predicates, 1):
        lines.extend(
            [
                f"\\* {predicate.kind} {predicate.name} at line {predicate.location.line}",
                f"States_{index} == "
                + _set(_tuple(state) for state in predicate.accepts),
                f"Predicate_{index} == s \\in States_{index}",
            ]
        )
        if predicate.kind == "invariant":
            invariants.append(f"Predicate_{index}")
        elif predicate.kind == "terminal":
            terminal = f"Predicate_{index}"
            properties.append("Termination")
        elif predicate.kind == "progress":
            temporal_definitions.append(f"Progress_{index} == []<>Predicate_{index}")
            properties.append(f"Progress_{index}")
        elif predicate.goal is not None:
            goal = predicate_indexes[predicate.goal]
            temporal_definitions.append(
                f"Response_{index} == Predicate_{index} ~> Predicate_{goal}"
            )
            properties.append(f"Response_{index}")

    lines.extend(temporal_definitions)
    lines.extend(
        [
            f"Terminal == {terminal}",
            r"NoDeadEnd == Terminal \/ (\E row \in Rows: row[1] = s)",
            r"NoIdleTransition == \A row \in Rows: row[1] = s => row[3] /= s",
            r"ClosedTerminal == Terminal => (~(\E row \in Rows: row[1] = s))",
            "Termination == <>Terminal",
            r"Spec == Init /\ [][Next]_s",
        ]
    )
    lines.extend(
        f"    /\\ WF_s(Action_{index})"
        for index, action in enumerate(machine.actions, 1)
        if action.fair
    )
    lines.append("====")
    config = [
        "SPECIFICATION Spec",
        "CHECK_DEADLOCK FALSE",
        "INVARIANT " + " ".join(invariants),
        "PROPERTY " + " ".join(properties),
    ]
    return "\n".join(lines) + "\n", "\n".join(config) + "\n"


def reachable_states(machine: Machine) -> set[State]:
    graph: dict[State, set[State]] = defaultdict(set)
    for action in machine.actions:
        for edge in action.edges:
            graph[edge.before].add(edge.after)
    visited = {machine.initial}
    remaining = deque([machine.initial])
    while remaining:
        state = remaining.popleft()
        for successor in graph.get(state, ()):
            if successor not in visited:
                visited.add(successor)
                remaining.append(successor)
    return visited


def coverage_diagnostics(machine: Machine, reachable: set[State]) -> list[Diagnostic]:
    issues = []
    for action in machine.actions:
        if not any(edge.before in reachable for edge in action.edges):
            issues.append(
                Diagnostic(
                    action.location,
                    "CA152",
                    f"Transition {action.name} is never enabled in a reachable state.",
                )
            )
    for predicate in machine.predicates:
        if predicate.kind in {"cover", "leads_to"} and not reachable.intersection(
            predicate.accepts
        ):
            issues.append(
                Diagnostic(
                    predicate.location,
                    "CA152",
                    f"Predicate {predicate.name} is never true in a reachable state.",
                )
            )
        if len(predicate.accepts) == machine.valuation_count:
            issues.append(
                Diagnostic(
                    predicate.location,
                    "CA152",
                    f"Predicate {predicate.name} holds across the entire declared product; express a non-trivial property.",
                )
            )
    return issues


def source_map(machine: Machine) -> dict[str, object]:
    return {
        "machine": machine.name,
        "source": asdict(machine.location),
        "source_sha256": machine.source_sha256,
        "initializer": machine.initializer,
        "fields_in_tuple_order": [asdict(field) for field in machine.fields],
        "declared_state_count": machine.valuation_count,
        "action_operators": {
            f"Action_{index}": {
                "method": action.name,
                "source": asdict(action.location),
                "parameters": [asdict(parameter) for parameter in action.parameters],
                "weak_fairness": action.fair,
            }
            for index, action in enumerate(machine.actions, 1)
        },
        "predicate_operators": {
            f"Predicate_{index}": {
                "method": predicate.name,
                "kind": predicate.kind,
                "goal": predicate.goal,
                "source": asdict(predicate.location),
            }
            for index, predicate in enumerate(machine.predicates, 1)
        },
    }


def _scalar(value: Scalar) -> str:
    if isinstance(value, bool):
        return str(int(value))
    if isinstance(value, int) and -(2**31) < value < 2**31:
        return str(value)
    raise ValueError(
        "A generated value is outside TLC's representable integer/boolean domain."
    )


def _tuple(state: State) -> str:
    return "<<" + ", ".join(map(_scalar, state)) + ">>"


def _set(items: Iterable[str]) -> str:
    return "{\n    " + ",\n    ".join(items) + "\n}"


def _dimension(dimension: Dimension) -> str:
    return f"({_scalar(dimension.values[0])})..({_scalar(dimension.values[-1])})"
