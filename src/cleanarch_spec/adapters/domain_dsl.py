import ast

from cleanarch_spec.application.graph import cyclic_components
from cleanarch_spec.domain.model import Diagnostic, Location

SCALAR_TYPES = frozenset({"bool", "bytes", "int", "str"})
PURE_CALLS = frozenset(
    {"abs", "all", "any", "bool", "int", "len", "max", "min", "str", "sum", "tuple"}
)
PURE_METHODS = frozenset(
    {
        "casefold",
        "count",
        "endswith",
        "find",
        "index",
        "isalnum",
        "isdigit",
        "join",
        "lower",
        "removeprefix",
        "removesuffix",
        "replace",
        "startswith",
        "strip",
        "upper",
    }
)
PURE_NODES = (
    ast.Assign,
    ast.Add,
    ast.And,
    ast.Attribute,
    ast.BinOp,
    ast.BitAnd,
    ast.BitOr,
    ast.BitXor,
    ast.BoolOp,
    ast.Call,
    ast.Compare,
    ast.Constant,
    ast.Eq,
    ast.FloorDiv,
    ast.Gt,
    ast.GtE,
    ast.If,
    ast.IfExp,
    ast.In,
    ast.Invert,
    ast.Is,
    ast.IsNot,
    ast.LShift,
    ast.Lt,
    ast.LtE,
    ast.Mod,
    ast.Mult,
    ast.Name,
    ast.Not,
    ast.NotEq,
    ast.NotIn,
    ast.Or,
    ast.RShift,
    ast.Raise,
    ast.Return,
    ast.Slice,
    ast.Subscript,
    ast.Sub,
    ast.Tuple,
    ast.UnaryOp,
    ast.UAdd,
    ast.USub,
    ast.expr_context,
    ast.keyword,
)


def immutable_literal(node: ast.expr) -> bool:
    if isinstance(node, ast.Constant):
        return node.value is None or type(node.value) in {bool, bytes, int, str}
    if isinstance(node, ast.Tuple):
        return all(immutable_literal(item) for item in node.elts)
    return (
        isinstance(node, ast.UnaryOp)
        and isinstance(node.op, ast.UAdd | ast.USub)
        and isinstance(node.operand, ast.Constant)
        and type(node.operand.value) is int
    )


def immutable_annotation(
    node: ast.expr,
    types: set[str],
    aliases: dict[str, str],
    *,
    self_type: bool = False,
) -> bool:
    if isinstance(node, ast.Name):
        return (
            node.id in SCALAR_TYPES
            or node.id in types
            or (self_type and aliases.get(node.id) == "typing.Self")
        )
    if isinstance(node, ast.Constant):
        return node.value is None
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        return all(
            immutable_annotation(item, types, aliases, self_type=self_type)
            for item in (node.left, node.right)
        )
    if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name):
        items = node.slice.elts if isinstance(node.slice, ast.Tuple) else [node.slice]
        if aliases.get(node.value.id) == "typing.Literal":
            return bool(items) and all(immutable_literal(item) for item in items)
        if node.value.id == "tuple":
            if (
                len(items) == 2
                and isinstance(items[1], ast.Constant)
                and items[1].value is Ellipsis
            ):
                items = items[:1]
            return all(immutable_annotation(item, types, aliases) for item in items)
    return False


def domain_body(
    function: ast.FunctionDef, path: str, symbols: set[str], *, is_method: bool
) -> list[Diagnostic]:
    local = {
        arg.arg
        for arg in (
            *function.args.posonlyargs,
            *function.args.args,
            *function.args.kwonlyargs,
        )
    }
    local.update(
        node.id
        for statement in function.body
        for node in ast.walk(statement)
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)
    )
    diagnostics = []
    body = function.body
    if body and _docstring(body[0]):
        body = body[1:]
    if not body:
        return [
            Diagnostic(
                Location(path, function.lineno),
                "CA124",
                "Write an explicit domain operation.",
            )
        ]
    for statement in body:
        for node in ast.walk(statement):
            if message := _unsupported(node, symbols, local, is_method):
                diagnostics.append(
                    Diagnostic(
                        Location(
                            path,
                            getattr(node, "lineno", statement.lineno),
                            getattr(node, "col_offset", statement.col_offset) + 1,
                        ),
                        "CA124",
                        message,
                    )
                )
    return diagnostics


def domain_recursion(tree: ast.Module, path: str) -> list[Diagnostic]:
    """Follow statically named operations and constructor invariant hooks."""
    functions: dict[str, ast.FunctionDef] = {}
    constructors: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.FunctionDef):
            functions[node.name] = node
        elif isinstance(node, ast.ClassDef):
            for method in node.body:
                if isinstance(method, ast.FunctionDef):
                    name = f"{node.name}.{method.name}"
                    functions[name] = method
                    if method.name == "__post_init__":
                        constructors[node.name] = name
    edges: dict[str, dict[str, Location]] = {}
    for name, node in functions.items():
        for statement in node.body:
            for call in ast.walk(statement):
                if isinstance(call, ast.Call) and isinstance(call.func, ast.Name):
                    target = constructors.get(call.func.id, call.func.id)
                    if target in functions:
                        edges.setdefault(name, {}).setdefault(
                            target, Location(path, call.lineno, call.col_offset + 1)
                        )
    return [
        Diagnostic(
            location, "CA130", f"Recursive domain operations: {', '.join(members)}."
        )
        for members, location in cyclic_components(edges)
    ]


def _unsupported(
    node: ast.AST, symbols: set[str], local: set[str], is_method: bool
) -> str | None:
    if not isinstance(node, PURE_NODES):
        return f"{type(node).__name__} is outside the domain language."
    if isinstance(node, ast.Assign) and (
        len(node.targets) != 1 or not isinstance(node.targets[0], ast.Name)
    ):
        return "Assign only to a single local name."
    if (
        isinstance(node, ast.Name)
        and isinstance(node.ctx, ast.Load)
        and node.id not in local | symbols | PURE_CALLS | {"ValueError", "TypeError"}
    ):
        return f"Domain name {node.id!r} has no allowed binding."
    if isinstance(node, ast.Call):
        target = node.func
        if isinstance(target, ast.Name):
            if target.id in local or target.id not in symbols | PURE_CALLS | {
                "ValueError",
                "TypeError",
            }:
                return "Call a declared domain operation, value constructor, or approved pure builtin."
        elif not isinstance(target, ast.Attribute) or target.attr not in PURE_METHODS:
            return "Call only approved immutable-value methods."
    if isinstance(node, ast.keyword) and node.arg is None:
        return "Pass domain keyword arguments explicitly."
    if isinstance(node, ast.Attribute) and node.attr.startswith("_"):
        return "Read public domain fields or enum members."
    if isinstance(node, ast.Constant) and not immutable_literal(node):
        return "Use scalar literals in domain operations."
    if isinstance(node, ast.Raise) and (
        node.cause is not None
        or not isinstance(node.exc, ast.Call)
        or not isinstance(node.exc.func, ast.Name)
        or node.exc.func.id not in {"ValueError", "TypeError"}
        or node.exc.func.id in local
    ):
        return "Raise a ValueError or TypeError for a domain invariant."
    if (
        is_method
        and isinstance(node, ast.Name)
        and node.id == "self"
        and isinstance(node.ctx, ast.Store)
    ):
        return "Keep the domain receiver immutable."
    return None


def _docstring(node: ast.stmt) -> bool:
    return (
        isinstance(node, ast.Expr)
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
    )
