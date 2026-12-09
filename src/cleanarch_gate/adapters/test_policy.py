import ast
import builtins
import tokenize
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

from cleanarch_gate.adapters.formal_python import Source
from cleanarch_gate.domain.model import Diagnostic, Location
from cleanarch_gate.domain.policy import LAYERS, Layer, Policy, Role

SUITES = (*LAYERS, "contracts", "verification")
TARGETS = {
    Layer.DOMAIN: {Role.DOMAIN},
    Layer.APPLICATION: {Role.DOMAIN, Role.USE_CASE, Role.PORT, Role.DTO},
    Layer.ADAPTERS: {Role.ADAPTER, Role.USE_CASE, Role.PORT, Role.DTO, Role.DOMAIN},
    Layer.INFRASTRUCTURE: {Role.INFRASTRUCTURE, Role.PORT, Role.DTO, Role.DOMAIN},
    Layer.BOOTSTRAP: {Role.BOOTSTRAP},
    "contracts": {Role.PORT, Role.DTO, Role.DOMAIN},
    "verification": set(Role),
}
COMMON = {
    "__future__": {"annotations"},
    "collections.abc": {"Callable", "Iterable", "Iterator", "Mapping", "Sequence"},
    "dataclasses": {"dataclass", "replace"},
    "enum": {"StrEnum"},
    "hypothesis": {"example", "given", "strategies"},
    "hypothesis.stateful": {
        "Bundle",
        "RuleBasedStateMachine",
        "initialize",
        "invariant",
        "precondition",
        "rule",
        "run_state_machine_as_test",
    },
    "typing": {"ClassVar", "Literal", "Protocol", "final"},
    "unittest": {"TestCase"},
}
OUTER = {
    "verification": {
        "contextlib": {"closing"},
        "sqlite3": {"connect"},
        "typing": {"Any"},
    },
    Layer.ADAPTERS: {
        "contextlib": {"redirect_stderr", "redirect_stdout"},
        "io": {"StringIO"},
    },
    Layer.INFRASTRUCTURE: {
        "contextlib": {"closing"},
        "pathlib": {"Path"},
        "sqlite3": {"IntegrityError", "OperationalError", "connect"},
        "tempfile": {"TemporaryDirectory"},
    },
    Layer.BOOTSTRAP: {
        "contextlib": {"closing"},
        "pathlib": {"Path"},
        "sqlite3": {"connect"},
        "subprocess": {"run"},
        "sys": {"executable"},
        "tempfile": {"TemporaryDirectory"},
    },
}
TEST_BUILTINS = {
    "abs",
    "all",
    "any",
    "bool",
    "bytes",
    "chr",
    "dict",
    "enumerate",
    "filter",
    "float",
    "frozenset",
    "int",
    "isinstance",
    "issubclass",
    "iter",
    "len",
    "list",
    "map",
    "max",
    "min",
    "next",
    "object",
    "range",
    "reversed",
    "round",
    "set",
    "sorted",
    "str",
    "sum",
    "super",
    "tuple",
    "zip",
    "AssertionError",
    "Exception",
    "KeyError",
    "NotImplementedError",
    "OSError",
    "RuntimeError",
    "StopIteration",
    "TypeError",
    "ValueError",
    "ZeroDivisionError",
}
RUNNER_HOOKS = {
    "debug",
    "defaultTestResult",
    "doCleanups",
    "doClassCleanups",
    "id",
    "load_tests",
    "run",
    "setUpModule",
    "tearDownModule",
    "skipTest",
    "__call__",
    "__getattribute__",
    "__getattr__",
    "__setattr__",
    "__init_subclass__",
}


@dataclass(frozen=True, slots=True)
class TestSource:
    role: str
    module: str
    path: Path
    content: bytes


def check_test_policy(
    policy: Policy,
    sources: dict[str, Source],
    files: list[TestSource],
    allow_external: dict[str, frozenset[tuple[str, str]]],
) -> list[Diagnostic]:
    exports = {
        module: _exports(ast.parse(body)) for module, (_, body) in sources.items()
    }
    parsed: dict[str, tuple[TestSource, ast.Module]] = {}
    diagnostics = []
    for file in files:
        try:
            tree = ast.parse(file.content, filename=str(file.path))
            compile(tree, str(file.path), "exec")
        except (SyntaxError, UnicodeError, ValueError) as exc:
            line = exc.lineno if isinstance(exc, SyntaxError) else None
            diagnostics.append(
                Diagnostic(Location(file.path.as_posix(), line or 1), "CA171", str(exc))
            )
            continue
        parsed[file.module] = file, tree
        exports[file.module] = _exports(tree)
    for file, tree in parsed.values():
        diagnostics.extend(
            _check_module(
                policy, file, tree, exports, allow_external.get(file.role, frozenset())
            )
        )
        if file.role == "contracts" and not any(
            isinstance(node, ast.FunctionDef) and node.name.startswith("assert_")
            for node in tree.body
        ):
            diagnostics.append(
                Diagnostic(
                    Location(file.path.as_posix()),
                    "CA171",
                    "Declare reusable port contracts as assert_* functions.",
                )
            )
    return diagnostics


def _exports(tree: ast.Module) -> set[str]:
    names = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names.update(
                target.id for target in targets if isinstance(target, ast.Name)
            )
    return {name for name in names if not name.startswith("_")}


def _check_module(
    policy: Policy,
    file: TestSource,
    tree: ast.Module,
    exports: dict[str, set[str]],
    approved: frozenset[tuple[str, str]],
) -> list[Diagnostic]:
    diagnostics = [
        Diagnostic(
            Location(file.path.as_posix(), token.start[0], token.start[1] + 1),
            "CA171",
            "Keep test explanations in docstrings and use the gate's fixed checks.",
        )
        for token in tokenize.tokenize(BytesIO(file.content).readline)
        if token.type == tokenize.COMMENT
    ]
    for node in ast.walk(tree):
        message = None
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            message = _check_import(policy, file, node, tree, exports, approved)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            if node.id.startswith("__") or (
                node.id in vars(builtins) and node.id not in TEST_BUILTINS
            ):
                message = f"{node.id!r} is outside the test builtin allowlist."
        elif (
            isinstance(node, ast.Attribute)
            and node.attr.startswith("_")
            and not (
                node.attr == "__init__"
                and isinstance(node.value, ast.Call)
                and isinstance(node.value.func, ast.Name)
                and node.value.func.id == "super"
                and not (node.value.args or node.value.keywords)
            )
        ):
            message = "Observe behavior through public attributes or the declared port."
        elif isinstance(node, ast.Name) and node.id == "__path__":
            message = "Package import paths are controlled by the test runner."
        elif (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name in RUNNER_HOOKS
        ):
            message = "Unittest discovery and execution hooks are managed by the gate."
        if message and isinstance(node, (ast.stmt, ast.expr)):
            diagnostics.append(
                Diagnostic(
                    Location(file.path.as_posix(), node.lineno, node.col_offset + 1),
                    "CA171",
                    message,
                )
            )
    return diagnostics


def _check_import(
    policy: Policy,
    file: TestSource,
    node: ast.Import | ast.ImportFrom,
    tree: ast.Module,
    exports: dict[str, set[str]],
    approved: frozenset[tuple[str, str]],
) -> str | None:
    if not isinstance(node, ast.ImportFrom) or node.level or node not in tree.body:
        return "Use module-level absolute 'from module import name' declarations in layered tests."
    module = node.module or ""
    role = policy.role_of(module)
    if policy.contains(module):
        permitted = exports.get(module, set()) if role in TARGETS[file.role] else set()
    elif module.startswith("tests."):
        target = module.split(".")[1]
        allowed = target == file.role or (
            target == "contracts"
            and file.role in {Layer.APPLICATION, Layer.INFRASTRUCTURE}
        )
        permitted = exports.get(module, set()) if allowed else set()
    else:
        permitted = COMMON.get(module, set()) | OUTER.get(file.role, {}).get(
            module, set()
        )
        permitted |= {symbol for owner, symbol in approved if owner == module}
    rejected = [
        name.name
        for name in node.names
        if name.name not in permitted or (name.asname or "").startswith("_")
    ]
    if rejected:
        return f"{file.role} tests cannot import {', '.join(rejected)} from {module}."
    return None
