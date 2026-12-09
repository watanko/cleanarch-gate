import ast
from collections.abc import Callable, Iterator
from dataclasses import dataclass, make_dataclass
from enum import StrEnum
from hashlib import sha256
from itertools import product
from math import prod
from types import CodeType, FunctionType
from typing import cast

from cleanarch_gate.domain.formal_model import (
    Action,
    Dimension,
    Edge,
    Machine,
    Predicate,
    State,
)
from cleanarch_gate.domain.model import Diagnostic, Location
from cleanarch_gate.domain.policy import FORMAL_API

LIMIT = 20_000
INTEGER_LIMIT = 1_000_000

Enums = dict[str, tuple[tuple[str, str], ...]]
Source = tuple[str, bytes]


class DeclarationError(ValueError):
    def __init__(self, node: ast.AST, message: str):
        super().__init__(message)
        self.node = node


@dataclass(frozen=True, slots=True)
class Rule:
    node: ast.FunctionDef
    kind: str
    parameters: tuple[Dimension, ...]
    fair: bool
    goal: str | None


def collect_machines(
    domain_sources: dict[str, Source],
) -> tuple[list[Machine], list[Diagnostic]]:
    trees = {
        module: ast.parse(source) for module, (_, source) in domain_sources.items()
    }
    enum_definitions = {module: local_enums(tree) for module, tree in trees.items()}
    machines = []
    diagnostics = []
    for module, tree in trees.items():
        path, content = domain_sources[module]
        digest = sha256(content).hexdigest()
        aliases = _symbol_imports(tree, FORMAL_API)
        enums = visible_enums(module, tree, enum_definitions)
        for node in tree.body:
            if not isinstance(node, ast.ClassDef):
                continue
            try:
                model = _class_model(module, path, node, aliases, enums, digest)
            except DeclarationError as exc:
                diagnostics.append(
                    Diagnostic(_location(path, exc.node), "CA150", str(exc))
                )
            else:
                if model is not None:
                    machines.append(model)
        # Applying markers to free functions would make their semantics easy to misread.
        for node in tree.body:
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and any(
                _marker(item, aliases) for item in node.decorator_list
            ):
                diagnostics.append(
                    Diagnostic(
                        _location(path, node),
                        "CA150",
                        "Declare formal rules inside a @machine class.",
                    )
                )
    return machines, diagnostics


def check_constructors(
    sources: dict[str, Source], machines: list[Machine]
) -> list[Diagnostic]:
    declared: dict[str, set[str]] = {}
    for machine in machines:
        module, _, name = machine.name.rpartition(".")
        declared.setdefault(module, set()).add(name)
    diagnostics = []
    for module, (path, source) in sources.items():
        tree = ast.parse(source)
        constructors = set(declared.get(module, ()))
        for item in tree.body:
            if isinstance(item, ast.ImportFrom):
                owner = _import_owner(module, item)
                constructors.update(
                    alias.asname or alias.name
                    for alias in item.names
                    if alias.name in declared.get(owner, ())
                )
        if not constructors:
            continue
        allowed = _modeled_method_calls(tree, declared.get(module, set()))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id in constructors
                and id(node) not in allowed
            ):
                diagnostics.append(
                    Diagnostic(
                        _location(path, node),
                        "CA153",
                        f"Create {node.func.id} through its initializer or a verified transition.",
                    )
                )
    return diagnostics


def _modeled_method_calls(tree: ast.Module, declared: set[str]) -> set[int]:
    markers = _symbol_imports(tree, FORMAL_API)
    return {
        id(call)
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name in declared
        for method in node.body
        if isinstance(method, ast.FunctionDef)
        and any(
            _marker(decorator, markers) in {"initial", "transition"}
            for decorator in method.decorator_list
        )
        for call in ast.walk(method)
        if isinstance(call, ast.Call)
    }


def _symbol_imports(tree: ast.Module, module: str) -> dict[str, str]:
    return {
        name.asname or name.name: name.name
        for item in tree.body
        if isinstance(item, ast.ImportFrom)
        and item.level == 0
        and item.module == module
        for name in item.names
    }


def local_enums(tree: ast.Module) -> Enums:
    names = _symbol_imports(tree, "enum")
    result = {}
    for node in tree.body:
        if not isinstance(node, ast.ClassDef) or len(node.bases) != 1:
            continue
        base = node.bases[0]
        if isinstance(base, ast.Name) and names.get(base.id) == "StrEnum":
            result[node.name] = tuple(
                (member.targets[0].id, cast(str, member.value.value))
                for member in node.body
                if isinstance(member, ast.Assign)
                and isinstance(member.targets[0], ast.Name)
                and isinstance(member.value, ast.Constant)
            )
    return result


def visible_enums(module: str, tree: ast.Module, declared: dict[str, Enums]) -> Enums:
    result = dict(declared[module])
    for item in tree.body:
        if not isinstance(item, ast.ImportFrom):
            continue
        owner = _import_owner(module, item)
        for name in item.names:
            if enum := declared.get(owner, {}).get(name.name):
                result[name.asname or name.name] = enum
    return result


def _import_owner(module: str, item: ast.ImportFrom) -> str:
    anchor = ".".join(module.split(".")[: -item.level]) if item.level else ""
    return ".".join(part for part in (anchor, item.module) if part)


def _marker(node: ast.expr, aliases: dict[str, str]) -> str | None:
    expression = node.func if isinstance(node, ast.Call) else node
    return aliases.get(expression.id) if isinstance(expression, ast.Name) else None


def _class_model(
    module: str,
    path: str,
    node: ast.ClassDef,
    aliases: dict[str, str],
    enums: Enums,
    digest: str,
) -> Machine | None:
    decorators = [
        item for item in node.decorator_list if _marker(item, aliases) == "machine"
    ]
    if not decorators:
        for item in node.body:
            if isinstance(item, ast.FunctionDef | ast.AsyncFunctionDef) and any(
                _marker(decorator, aliases) for decorator in item.decorator_list
            ):
                raise DeclarationError(
                    item, "Declare a @machine on the record owning formal rules."
                )
            if isinstance(item, ast.AnnAssign) and any(
                isinstance(part, ast.Name) and part.id in enums
                for part in ast.walk(item.annotation)
            ):
                raise DeclarationError(
                    item, "Declare a @machine for records with enum-valued state."
                )
        return None

    if len(decorators) != 1 or not isinstance(decorators[0], ast.Call):
        raise DeclarationError(
            node, "Declare exactly one @machine(...) with literal options."
        )
    options = _options(decorators[0], {"bounds", "terminating"})
    terminating = _boolean(options.pop("terminating", True), decorators[0])
    bounds = _bounds(options.get("bounds", {}), decorators[0])
    fields = []
    methods = []
    for item in node.body:
        if (
            isinstance(item, ast.AnnAssign)
            and isinstance(item.target, ast.Name)
            and item.value is None
        ):
            fields.append(
                _dimension(item.target, item.target.id, item.annotation, bounds, enums)
            )
        elif isinstance(item, ast.FunctionDef):
            methods.append(item)
        elif not (
            isinstance(item, ast.Expr)
            and isinstance(item.value, ast.Constant)
            and isinstance(item.value.value, str)
        ):
            raise DeclarationError(
                item, "Declare explicit finite fields and marked methods only."
            )
    if not fields or bounds:
        raise DeclarationError(
            node,
            "Declare finite fields and integer bounds for exactly the integer fields.",
        )
    field_sorts = {field.name: field.sort for field in fields}
    rules = [
        _rule(method, aliases, node.name, field_sorts, enums) for method in methods
    ]
    _validate_rules(node, rules, terminating)
    count = prod(len(field.values) for field in fields)
    trial_count = count * sum(
        prod(len(p.values) for p in rule.parameters) for rule in rules
    )
    if trial_count > LIMIT:
        raise DeclarationError(
            node, f"Finite model requires {trial_count} evaluations; limit is {LIMIT}."
        )
    return _evaluate_model(module, path, node, fields, rules, enums, count, digest)


def _validate_rules(node: ast.ClassDef, rules: list[Rule], terminating: bool) -> None:
    kinds = [rule.kind for rule in rules]
    if (
        kinds.count("initial") != 1
        or "transition" not in kinds
        or "invariant" not in kinds
    ):
        raise DeclarationError(
            node, "Declare one initializer, at least one transition and one invariant."
        )
    if kinds.count("terminal") != int(terminating):
        raise DeclarationError(
            node, "Declare one terminal predicate for terminating machines."
        )
    if not terminating and not {"progress", "leads_to"}.intersection(kinds):
        raise DeclarationError(
            node,
            "Declare a progress or response property for a non-terminating machine.",
        )

    predicates = {
        rule.node.name for rule in rules if rule.kind not in {"initial", "transition"}
    }
    for rule in rules:
        if rule.goal is not None and (
            rule.goal not in predicates or rule.goal == rule.node.name
        ):
            raise DeclarationError(
                rule.node,
                "Refer to a distinct declared state predicate for a response goal.",
            )


def _options(decorator: ast.Call, names: set[str]) -> dict[str, object]:
    values = {}
    if decorator.args:
        raise DeclarationError(decorator, "Use named literal decorator options.")
    for option in decorator.keywords:
        if option.arg is None or option.arg not in names or option.arg in values:
            raise DeclarationError(option, "Use the documented decorator options.")
        # A small literal grammar keeps nested/container expressions out of ast.literal_eval.
        if not all(
            isinstance(
                node,
                ast.Constant
                | ast.Dict
                | ast.Tuple
                | ast.UnaryOp
                | ast.USub
                | ast.UAdd
                | ast.Load,
            )
            for node in ast.walk(option.value)
        ):
            raise DeclarationError(option, "Use literal decorator options.")
        try:
            values[option.arg] = ast.literal_eval(option.value)
        except (ValueError, TypeError) as exc:
            raise DeclarationError(option, "Use literal decorator options.") from exc
    return values


def _boolean(value: object, node: ast.AST) -> bool:
    if not isinstance(value, bool):
        raise DeclarationError(node, "Use a boolean option.")
    return value


def _bounds(value: object, node: ast.AST) -> dict[str, tuple[int, int]]:
    result = {}
    if not isinstance(value, dict):
        raise DeclarationError(node, "Use bounds={'field': (minimum, maximum)}.")
    for key, pair in value.items():
        if (
            not isinstance(key, str)
            or not isinstance(pair, tuple)
            or len(pair) != 2
            or type(pair[0]) is not int
            or type(pair[1]) is not int
            or not -INTEGER_LIMIT <= pair[0] <= pair[1] <= INTEGER_LIMIT
        ):
            raise DeclarationError(
                node, "Use ordered inclusive integer bounds within ±1,000,000."
            )
        result[key] = pair
    return result


def _dimension(
    node: ast.AST,
    name: str,
    annotation: ast.expr | None,
    bounds: dict[str, tuple[int, int]],
    enums: Enums,
) -> Dimension:
    if isinstance(annotation, ast.Name):
        sort = annotation.id
        if sort == "bool":
            return Dimension(name, sort, (False, True))
        if sort == "int" and name in bounds:
            low, high = bounds.pop(name)
            if high - low >= LIMIT:
                raise DeclarationError(
                    node, f"Integer dimension exceeds {LIMIT} states."
                )
            return Dimension(name, sort, tuple(range(low, high + 1)))
        if sort in enums:
            entries = enums[sort]
            return Dimension(
                name, sort, tuple(range(len(entries))), tuple(key for key, _ in entries)
            )
    raise DeclarationError(
        node, "Use bool, an imported or local StrEnum, or an explicitly bounded int."
    )


def _rule(
    node: ast.FunctionDef,
    aliases: dict[str, str],
    owner: str,
    fields: dict[str, str],
    enums: Enums,
) -> Rule:
    decorations = node.decorator_list
    declaration = decorations[-1] if decorations else None
    kind = _marker(declaration, aliases) if declaration is not None else None
    if kind is None or kind == "machine":
        raise DeclarationError(
            node,
            "Mark each machine method as an initializer, transition, or state property.",
        )
    static = kind == "initial"
    if (
        static
        and (
            len(decorations) != 2
            or not isinstance(decorations[0], ast.Name)
            or decorations[0].id != "staticmethod"
        )
    ) or (not static and len(decorations) != 1):
        raise DeclarationError(
            node, "Use @staticmethod @initial or a single instance rule marker."
        )
    goal = None
    if kind == "transition":
        if not isinstance(declaration, ast.Call):
            raise DeclarationError(
                node, "Use @transition(...) with named literal options."
            )
        options = _options(declaration, {"bounds", "fair"})
    elif kind == "leads_to":
        if not isinstance(declaration, ast.Call):
            raise DeclarationError(node, "Use @leads_to(goal='predicate_name').")
        candidate = _options(declaration, {"goal"}).get("goal")
        if not isinstance(candidate, str) or not candidate.isidentifier():
            raise DeclarationError(
                node, "Supply the name of a state predicate as the response goal."
            )
        goal = candidate
        options = {}
    else:
        if not isinstance(declaration, ast.Name):
            raise DeclarationError(node, "Use bare predicate and initializer markers.")
        options = {}
    fair = _boolean(options.get("fair", False), node)
    bounds = _bounds(options.get("bounds", {}), node)
    positional = node.args.args
    if (
        node.args.posonlyargs
        or node.args.vararg
        or node.args.kwarg
        or node.args.kwonlyargs
        or node.args.defaults
        or (static and positional)
        or (not static and (not positional or positional[0].arg != "self"))
        or (kind != "transition" and not static and len(positional) != 1)
    ):
        raise DeclarationError(
            node,
            "Use explicitly typed event arguments; initializer takes none and predicates take self.",
        )
    parameters = tuple(
        _dimension(arg, arg.arg, arg.annotation, bounds, enums)
        for arg in positional[1:]
    )
    if bounds:
        raise DeclarationError(node, "Bind exactly the integer event parameters.")
    expected = owner if kind in {"initial", "transition"} else "bool"
    if not isinstance(node.returns, ast.Name) or node.returns.id != expected:
        raise DeclarationError(node, f"Annotate this rule's return type as {expected}.")
    names = {parameter.name: parameter.sort for parameter in parameters}
    if set(names) & (set(enums) | {owner, "ValueError"}):
        raise DeclarationError(
            node, "Use event names distinct from enum and constructor names."
        )
    body = node.body
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        body = body[1:]
    if not body or not isinstance(body[-1], ast.Return) or body[-1].value is None:
        raise DeclarationError(node, "End the rule with its declared return value.")
    for statement in body[:-1]:
        reject = (
            statement.body[0]
            if isinstance(statement, ast.If) and len(statement.body) == 1
            else None
        )
        error = (
            reject.exc
            if isinstance(reject, ast.Raise) and reject.cause is None
            else None
        )
        if not (
            kind == "transition"
            and isinstance(statement, ast.If)
            and not statement.orelse
            and isinstance(error, ast.Call)
            and isinstance(error.func, ast.Name)
            and error.func.id == "ValueError"
            and len(error.args) == 1
            and not error.keywords
            and isinstance(error.args[0], ast.Constant)
            and isinstance(error.args[0].value, str)
        ):
            raise DeclarationError(
                statement,
                "Use leading if guards that raise ValueError with a literal message.",
            )
        _require_sort(statement.test, "bool", fields, names, enums)
    result = body[-1].value
    if kind in {"initial", "transition"}:
        if not (
            isinstance(result, ast.Call)
            and isinstance(result.func, ast.Name)
            and result.func.id == owner
            and not result.args
            and len(result.keywords) == len(fields)
            and {item.arg for item in result.keywords} == fields.keys()
        ):
            raise DeclarationError(
                result, "Return the machine with every field named exactly once."
            )
        for item in result.keywords:
            _require_sort(
                item.value,
                fields[cast(str, item.arg)],
                fields if not static else {},
                names,
                enums,
            )
    else:
        _require_sort(result, "bool", fields, names, enums)
    return Rule(node, kind, parameters, fair, goal)


def _require_sort(
    node: ast.expr,
    expected: str,
    fields: dict[str, str],
    names: dict[str, str],
    enums: Enums,
) -> None:
    if (
        sum(1 for _ in ast.walk(node)) > 96
        or _sort(node, fields, names, enums) != expected
    ):
        raise DeclarationError(
            node, f"Use a finite expression of type {expected} in this rule."
        )


def _sort(
    node: ast.expr, fields: dict[str, str], names: dict[str, str], enums: Enums
) -> str | None:
    if isinstance(node, ast.Constant):
        if type(node.value) is bool:
            return "bool"
        if type(node.value) is int and abs(node.value) <= INTEGER_LIMIT:
            return "int"
    if isinstance(node, ast.Name):
        return names.get(node.id)
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
        if node.value.id == "self":
            return fields.get(node.attr)
        if any(key == node.attr for key, _ in enums.get(node.value.id, ())):
            return node.value.id
    if isinstance(node, ast.UnaryOp):
        operand = _sort(node.operand, fields, names, enums)
        if isinstance(node.op, ast.Not) and operand == "bool":
            return "bool"
        if isinstance(node.op, ast.UAdd | ast.USub) and operand == "int":
            return "int"
    if isinstance(node, ast.BoolOp) and all(
        _sort(item, fields, names, enums) == "bool" for item in node.values
    ):
        return "bool"
    if (
        isinstance(node, ast.BinOp)
        and isinstance(node.op, ast.Add | ast.Sub | ast.Mult)
        and all(
            _sort(item, fields, names, enums) == "int"
            for item in (node.left, node.right)
        )
    ):
        return "int"
    if isinstance(node, ast.Compare):
        operands = [
            _sort(item, fields, names, enums) for item in (node.left, *node.comparators)
        ]
        if (
            len(set(operands)) == 1
            and operands[0] is not None
            and all(
                isinstance(op, ast.Eq | ast.NotEq)
                or (
                    operands[0] == "int"
                    and isinstance(op, ast.Lt | ast.LtE | ast.Gt | ast.GtE)
                )
                for op in node.ops
            )
        ):
            return "bool"
    if isinstance(node, ast.IfExp) and _sort(node.test, fields, names, enums) == "bool":
        left = _sort(node.body, fields, names, enums)
        if left == _sort(node.orelse, fields, names, enums):
            return left
    return None


def _evaluate_model(
    module: str,
    path: str,
    node: ast.ClassDef,
    fields: list[Dimension],
    rules: list[Rule],
    definitions: Enums,
    count: int,
    digest: str,
) -> Machine:
    enums = {name: StrEnum(name, list(values)) for name, values in definitions.items()}
    sort_types: dict[str, type] = {"int": int, "bool": bool, **enums}
    record = make_dataclass(
        node.name,
        [(field.name, sort_types[field.sort]) for field in fields],
        frozen=True,
        slots=True,
        kw_only=True,
    )
    namespace: dict[str, object] = {
        "__builtins__": {"ValueError": ValueError},
        **enums,
        node.name: record,
    }
    functions = {
        rule.node.name: _compile_rule(rule.node, path, namespace) for rule in rules
    }
    initial = next(rule for rule in rules if rule.kind == "initial")
    initial_state = _encode(functions[initial.node.name](), fields)
    instances = [
        (
            state,
            record(
                **dict(
                    zip(
                        (field.name for field in fields),
                        _concrete(state, fields, enums),
                        strict=True,
                    )
                )
            ),
        )
        for state in _valuations(fields)
    ]
    actions = []
    predicates = []
    for rule in rules:
        function = functions[rule.node.name]
        location = _location(path, rule.node)
        if rule.kind == "transition":
            edges = []
            event_values = [
                (inputs, _concrete(inputs, rule.parameters, enums))
                for inputs in _valuations(rule.parameters)
            ]
            for before, instance in instances:
                for inputs, values in event_values:
                    try:
                        after = function(instance, *values)
                    except ValueError:
                        continue
                    edges.append(Edge(before, inputs, _encode(after, fields)))
            actions.append(
                Action(
                    rule.node.name, location, rule.parameters, rule.fair, tuple(edges)
                )
            )
        elif rule.kind != "initial":
            accepted = tuple(
                state for state, instance in instances if function(instance) is True
            )
            predicates.append(
                Predicate(rule.node.name, location, rule.kind, accepted, rule.goal)
            )
    return Machine(
        f"{module}.{node.name}",
        _location(path, node),
        tuple(fields),
        initial.node.name,
        initial_state,
        tuple(actions),
        tuple(predicates),
        count,
        digest,
    )


def _compile_rule(
    node: ast.FunctionDef, path: str, namespace: dict[str, object]
) -> Callable[..., object]:
    # Only the validated body is executed. The application module, decorators and
    # annotations are never evaluated by the extractor.
    args = ast.arguments(
        posonlyargs=[],
        args=[ast.arg(arg=arg.arg) for arg in node.args.args],
        kwonlyargs=[],
        kw_defaults=[],
        defaults=[],
    )
    function = ast.parse("def __cleanarch_body(): pass").body[0]
    if not isinstance(function, ast.FunctionDef):
        raise TypeError("Expected a function template.")
    function.args = args
    function.body = node.body
    compiled = ast.Module(body=[function], type_ignores=[])
    code = compile(ast.fix_missing_locations(compiled), path, "exec")
    body = next(item for item in code.co_consts if isinstance(item, CodeType))
    return FunctionType(body, namespace)


def _valuations(dimensions: list[Dimension] | tuple[Dimension, ...]) -> Iterator[State]:
    return product(*(dimension.values for dimension in dimensions))


def _concrete(
    state: State,
    dimensions: list[Dimension] | tuple[Dimension, ...],
    enums: dict[str, type[StrEnum]],
) -> tuple[object, ...]:
    return tuple(
        enums[dimension.sort][dimension.labels[int(value)]]
        if dimension.labels
        else value
        for value, dimension in zip(state, dimensions, strict=True)
    )


def _encode(instance: object, fields: list[Dimension]) -> State:
    return tuple(
        field.labels.index(value.name) if field.labels else value
        for field in fields
        for value in [getattr(instance, field.name)]
    )


def _location(path: str, node: ast.AST) -> Location:
    return Location(
        path, getattr(node, "lineno", 1), getattr(node, "col_offset", 0) + 1
    )
