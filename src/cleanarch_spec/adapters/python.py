import ast
from collections import defaultdict

from cleanarch_spec.adapters.strict_python import validate_strict
from cleanarch_spec.domain.model import Diagnostic, ImportRef, Location, Module
from cleanarch_spec.domain.policy import LAYERS, Policy

DYNAMIC_IMPORTS = frozenset(
    {
        "builtins.__import__",
        "importlib.__import__",
        "importlib.import_module",
    }
)
DYNAMIC_WILDCARDS = frozenset({"builtins.*", "importlib.*"})


def parse_module(
    name: str, path: str, is_package: bool, source: bytes, *, policy: Policy
) -> tuple[Module, list[Diagnostic]]:
    package = policy.package
    try:
        grammar = (3, 11) if policy.strict else None
        tree = ast.parse(source, filename=path, feature_version=grammar)
        # Compilation checks scope errors (such as a top-level return).
        compile(tree, path, "exec", dont_inherit=True)
    except (SyntaxError, ValueError, RecursionError) as exc:
        line = getattr(exc, "lineno", None) or 1
        column = max(1, getattr(exc, "offset", None) or 1)
        message = exc.msg if isinstance(exc, SyntaxError) else str(exc)
        error = Diagnostic(Location(path, line, column), "CA002", message)
        return Module(name, is_package, ()), [error]

    diagnostics = []
    if name == package:
        for node in tree.body:
            if not _inert_statement(node):
                diagnostics.append(
                    Diagnostic(
                        _location(path, node),
                        "CA001",
                        "Keep the package initializer inert. Move imports and definitions to a layer.",
                    )
                )

    nodes = list(ast.walk(tree))
    imports = [
        ImportRef(
            _location(path, alias),
            alias.name if isinstance(node, ast.Import) else node.module or "",
            None if isinstance(node, ast.Import) else alias.name,
            0 if isinstance(node, ast.Import) else node.level,
        )
        for node in nodes
        if isinstance(node, ast.Import | ast.ImportFrom)
        for alias in node.names
    ]
    if policy.strict:
        exports, strict_errors = validate_strict(
            tree, name, path, source, policy, is_package
        )
        diagnostics.extend(strict_errors)
        return Module(name, is_package, tuple(imports), exports), diagnostics

    inferred, legacy_errors = _inspect_import_bindings(nodes, imports, path, package)
    return Module(name, is_package, (*imports, *inferred)), [
        *diagnostics,
        *legacy_errors,
    ]


def _inspect_import_bindings(
    nodes: list[ast.AST],
    imports: list[ImportRef],
    path: str,
    package: str,
) -> tuple[list[ImportRef], list[Diagnostic]]:
    # Compatibility inspection for projects that use the imports-only profile.
    aliases: dict[str, set[str]] = defaultdict(set)
    aliases["__import__"].add("builtins.__import__")
    diagnostics = []
    for node in nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                head = alias.name.partition(".")[0]
                aliases[alias.asname or head].add(alias.name if alias.asname else head)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            for alias in node.names:
                qualified = f"{node.module}.{alias.name}"
                if qualified in DYNAMIC_IMPORTS | DYNAMIC_WILDCARDS:
                    diagnostics.append(_dynamic(_location(path, alias), qualified))
                else:
                    aliases[alias.asname or alias.name].add(qualified)
    declared = {ref.module for ref in imports if ref.member is None}
    inferred_layers = {f"{package}.{layer}" for layer in LAYERS} - declared
    inferred = []
    for node in nodes:
        if isinstance(node, ast.Name | ast.Attribute) and isinstance(
            node.ctx, ast.Load
        ):
            qualified_names = _qualified_names(node, aliases)
            for qualified in sorted(qualified_names & DYNAMIC_IMPORTS):
                diagnostics.append(_dynamic(_location(path, node), qualified))
            if isinstance(node, ast.Attribute):
                for qualified in sorted(qualified_names & inferred_layers):
                    inferred.append(ImportRef(_location(path, node), qualified))
    return inferred, diagnostics


def _inert_statement(node: ast.stmt) -> bool:
    return (
        isinstance(node, ast.Pass)
        or (
            isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        )
        or (
            isinstance(node, ast.ImportFrom)
            and node.level == 0
            and node.module == "__future__"
        )
    )


def _location(path: str, node: ast.alias | ast.stmt | ast.expr) -> Location:
    return Location(path, node.lineno, node.col_offset + 1)


def _qualified_names(node: ast.expr, aliases: dict[str, set[str]]) -> set[str]:
    attributes = []
    while isinstance(node, ast.Attribute):
        attributes.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        return {
            ".".join([base, *reversed(attributes)]) for base in aliases.get(node.id, ())
        }
    return set()


def _dynamic(location: Location, name: str) -> Diagnostic:
    return Diagnostic(
        location,
        "CA104",
        f"Dynamic loader {name} bypasses the import graph. Use static imports.",
    )
