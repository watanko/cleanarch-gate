import ast
import hashlib
import tokenize
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

from cleanarch_spec.adapters.formal_python import Enums, local_enums
from cleanarch_spec.domain.policy import Layer, Policy

COMPARISONS = {
    ast.Gt: ast.GtE,
    ast.GtE: ast.Gt,
    ast.Lt: ast.LtE,
    ast.LtE: ast.Lt,
    ast.Eq: ast.NotEq,
    ast.NotEq: ast.Eq,
}
THRESHOLDS = ({ast.GtE, ast.Lt}, {ast.Gt, ast.LtE})
SQL_WRITES = ("DELETE ", "INSERT ", "REPLACE ", "UPDATE ")


@dataclass(frozen=True, slots=True)
class Edit:
    start: int
    end: int
    replacement: str


@dataclass(frozen=True, slots=True)
class Mutation:
    id: str
    path: Path
    module: str
    function: str
    role: Layer
    operator: str
    line: int
    edits: tuple[Edit, ...]

    def apply(self, source: bytes) -> bytes:
        for edit in sorted(self.edits, key=lambda item: item.start, reverse=True):
            source = (
                source[: edit.start] + edit.replacement.encode() + source[edit.end :]
            )
        return source


def plan_mutations(policy: Policy, snapshot: dict[Path, bytes]) -> list[Mutation]:
    mutations = []
    for path, contents in sorted(snapshot.items()):
        if path.name == "__init__.py" or path.suffix != ".py":
            continue
        module = ".".join(path.with_suffix("").parts)
        role = policy.layer_of(module)
        if role is None:
            continue
        encoding, _ = tokenize.detect_encoding(BytesIO(contents).readline)
        if encoding != "utf-8":
            raise ValueError(f"{path}: use UTF-8 without a BOM for mutation testing.")
        tree = ast.parse(contents)
        offsets = [0]
        for line in contents.splitlines(keepends=True):
            offsets.append(offsets[-1] + len(line))
        enums = local_enums(tree) if role == Layer.DOMAIN else {}
        for function, definition in _definitions(tree):
            for operator, changes in _changes(role, definition, enums):
                edits = tuple(
                    Edit(
                        offsets[node.lineno - 1] + node.col_offset,
                        offsets[(node.end_lineno or node.lineno) - 1]
                        + (node.end_col_offset or node.col_offset),
                        substitute,
                    )
                    for node, substitute in changes
                )
                line = changes[0][0].lineno
                key = repr((path.as_posix(), function, operator, edits)).encode()
                mutations.append(
                    Mutation(
                        hashlib.sha256(key).hexdigest()[:16],
                        path,
                        module,
                        function,
                        role,
                        operator,
                        line,
                        edits,
                    )
                )
    return mutations


def _definitions(
    tree: ast.Module,
) -> list[tuple[str, ast.FunctionDef | ast.AsyncFunctionDef]]:
    definitions = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            definitions.append((node.name, node))
        elif isinstance(node, ast.ClassDef):
            definitions.extend(
                (f"{node.name}.{method.name}", method)
                for method in node.body
                if isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef))
            )
    return definitions


def _changes(
    layer: Layer,
    definition: ast.FunctionDef | ast.AsyncFunctionDef,
    enums: Enums,
) -> list[tuple[str, list[tuple[ast.expr | ast.Expr, str]]]]:
    changes: list[tuple[str, list[tuple[ast.expr | ast.Expr, str]]]] = []
    thresholds: dict[tuple[str, int], list[ast.Compare]] = {}
    for statement in definition.body:
        for node in ast.walk(statement):
            if isinstance(node, ast.Compare) and len(node.ops) == 1:
                op = COMPARISONS.get(type(node.ops[0]))
                if op is not None and layer in {Layer.DOMAIN, Layer.APPLICATION}:
                    substitute = ast.Compare(
                        left=node.left, ops=[op()], comparators=node.comparators
                    )
                    changes.append(
                        ("comparison", [(node, f"({ast.unparse(substitute)})")])
                    )
                threshold = node.comparators[0]
                if (
                    layer is Layer.DOMAIN
                    and isinstance(threshold, ast.Constant)
                    and type(threshold.value) is int
                ):
                    thresholds.setdefault(
                        (ast.unparse(node.left), threshold.value),
                        [],
                    ).append(node)
            elif isinstance(node, ast.BoolOp) and layer is Layer.DOMAIN:
                op_bool = ast.Or() if isinstance(node.op, ast.And) else ast.And()
                substitute_bool = ast.BoolOp(op=op_bool, values=node.values)
                changes.append(
                    ("boolean", [(node, f"({ast.unparse(substitute_bool)})")])
                )
            elif (
                isinstance(node, ast.BinOp)
                and layer is Layer.DOMAIN
                and isinstance(node.op, ast.Add)
            ):
                substitute_bin = ast.BinOp(
                    left=node.left, op=ast.Sub(), right=node.right
                )
                changes.append(
                    ("arithmetic", [(node, f"({ast.unparse(substitute_bin)})")])
                )
            elif isinstance(node, ast.Return) and isinstance(node.value, ast.Constant):
                value = node.value.value
                if layer in {Layer.ADAPTERS, Layer.BOOTSTRAP} and type(value) is int:
                    changes.append(("exit-code", [(node.value, str(value + 1))]))
            elif (
                isinstance(node, ast.Return)
                and isinstance(node.value, ast.Attribute)
                and isinstance(node.value.value, ast.Name)
            ):
                enum_name = node.value.value.id
                replacement = next(
                    (
                        member
                        for member, _ in enums.get(enum_name, ())
                        if member != node.value.attr
                    ),
                    None,
                )
                if replacement:
                    changes.append(
                        ("enum-result", [(node.value, f"{enum_name}.{replacement}")])
                    )
            elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
                operator = _side_effect(layer, node.value)
                if operator:
                    changes.append((operator, [(node, "pass")]))
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                func = node.func
                if (
                    layer is Layer.DOMAIN
                    and func.attr == "strip"
                    and not (node.args or node.keywords)
                ):
                    changes.append(
                        ("omit-normalization", [(node, f"({ast.unparse(func.value)})")])
                    )
                if layer is Layer.ADAPTERS and func.attr == "add_argument":
                    for keyword in node.keywords:
                        if (
                            keyword.arg == "default"
                            and isinstance(keyword.value, ast.Constant)
                            and isinstance(keyword.value.value, str)
                        ):
                            changes.append(
                                (
                                    "default-option",
                                    [
                                        (
                                            keyword.value,
                                            repr(keyword.value.value + ".mutated"),
                                        )
                                    ],
                                )
                            )
            elif (
                isinstance(node, ast.Attribute)
                and layer is Layer.BOOTSTRAP
                and node.attr == "database"
            ):
                changes.append(("resource-wiring", [(node, repr(":memory:"))]))
    for (_, threshold_value), group in thresholds.items():
        if {type(expr.ops[0]) for expr in group} in THRESHOLDS:
            changes.append(
                (
                    "shift-matched-threshold",
                    [(expr.comparators[0], str(threshold_value + 1)) for expr in group],
                )
            )
    return changes


def _side_effect(layer: Layer, call: ast.Call) -> str | None:
    func = call.func
    if not isinstance(func, ast.Attribute):
        return None
    owner = func.value
    if (
        layer is Layer.APPLICATION
        and isinstance(owner, ast.Attribute)
        and owner.attr.startswith("_")
        and isinstance(owner.value, ast.Name)
        and owner.value.id == "self"
    ):
        return "omit-port-command"
    if (
        layer is Layer.INFRASTRUCTURE
        and func.attr in {"execute", "executemany"}
        and call.args
        and isinstance(call.args[0], ast.Constant)
        and isinstance(call.args[0].value, str)
        and call.args[0].value.strip().upper().startswith(SQL_WRITES)
    ):
        return "omit-sql-write"
    return None
