import ast
import builtins
import sys
import tokenize
from io import BytesIO

from cleanarch_spec.adapters.domain_dsl import (
    PURE_CALLS,
    PURE_METHODS,
    SCALAR_TYPES,
    domain_body,
    domain_recursion,
    immutable_annotation,
    immutable_literal,
)
from cleanarch_spec.domain.model import Diagnostic, Location
from cleanarch_spec.domain.policy import (
    FORMAL_API,
    FORMAL_MARKERS,
    PROOF_API,
    PROOF_MARKERS,
    Layer,
    Policy,
    Role,
)

BUILTIN_NAMES = frozenset(vars(builtins))
BOUNDARY_BUILTINS = frozenset(
    {
        "ArithmeticError",
        "Exception",
        "IndexError",
        "KeyError",
        "LookupError",
        "OSError",
        "RuntimeError",
        "StopIteration",
        "TimeoutError",
        "TypeError",
        "ValueError",
        "abs",
        "all",
        "any",
        "bool",
        "bytes",
        "dict",
        "enumerate",
        "filter",
        "float",
        "frozenset",
        "int",
        "isinstance",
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
        "tuple",
        "zip",
    }
)
ROLE_BUILTINS = {
    Role.DOMAIN: PURE_CALLS | {"ValueError", "TypeError", "staticmethod"},
    Role.DTO: SCALAR_TYPES | {"tuple"},
    Role.PORT: SCALAR_TYPES | {"tuple"},
    Role.USE_CASE: BOUNDARY_BUILTINS | {"classmethod", "property", "staticmethod"},
    Role.ADAPTER: BOUNDARY_BUILTINS
    | {"classmethod", "input", "print", "property", "staticmethod"},
    Role.INFRASTRUCTURE: BOUNDARY_BUILTINS
    | {"classmethod", "property", "staticmethod"},
    Role.BOOTSTRAP: BOUNDARY_BUILTINS
    | {"SystemExit", "__name__", "classmethod", "property", "staticmethod"},
}
METHODS = frozenset(
    {
        "__init__",
        "__post_init__",
        "__call__",
        "__enter__",
        "__exit__",
        "__aenter__",
        "__aexit__",
    }
)
FUNCTION_DECORATORS = frozenset({"classmethod", "property", "staticmethod"})


def validate_strict(
    tree: ast.Module,
    name: str,
    path: str,
    source: bytes,
    policy: Policy,
    is_package: bool,
) -> tuple[frozenset[str], list[Diagnostic]]:
    layer = policy.layer_of(name)
    if layer is None:
        # Root initializer statements are already checked by the standard parser.
        errors = (
            [
                Diagnostic(
                    Location(path), "CA107", "Use a single runtime package initializer."
                )
            ]
            if path.endswith(".pyi")
            else []
        )
        return frozenset(), [*errors, *_source_comments(source, path)]
    validator = StrictPython(tree, name, path, policy, layer)
    if is_package:
        for node in tree.body:
            if not isinstance(node, ast.Pass) and not _docstring(node):
                validator.report(node, "CA107", "Keep package initializers inert.")
    else:
        validator.check_module()
    if path.endswith(".pyi"):
        validator.report(
            tree,
            "CA107",
            "Keep production types and implementation together in .py files.",
        )
    return frozenset(validator.exports), [
        *validator.diagnostics,
        *_source_comments(source, path),
    ]


class StrictPython:
    def __init__(
        self, tree: ast.Module, module: str, path: str, policy: Policy, layer: Layer
    ) -> None:
        self.tree = tree
        self.module = module
        self.path = path
        self.policy = policy
        self.layer = layer
        self.role = policy.role_of(module)
        role = self.role
        self.builtins = ROLE_BUILTINS[role] if role is not None else frozenset()
        self.domain = layer == Layer.DOMAIN
        self.core = layer in {Layer.DOMAIN, Layer.APPLICATION}
        self.ports = role == Role.PORT
        self.dto = role == Role.DTO
        self.service = role == Role.USE_CASE
        self.aliases: dict[str, str] = {}
        self.annotation_only: set[str] = set()
        self.dto_types: set[str] = set()
        self.port_types: set[str] = set()
        self.exports: set[str] = set()
        self.domain_symbols: set[str] = set()
        self.domain_types: set[str] = set()
        self.receiver_args: set[int] = set()
        self.private_attributes: set[int] = set()
        self.diagnostics: list[Diagnostic] = []

    def report(self, node: ast.AST, code: str, message: str) -> None:
        location = Location(
            self.path, getattr(node, "lineno", 1), getattr(node, "col_offset", 0) + 1
        )
        self.diagnostics.append(Diagnostic(location, code, message))

    def check_module(self) -> None:
        postponed = False
        for node in self.tree.body:
            if isinstance(node, ast.Import | ast.ImportFrom):
                self._import(node)
                postponed |= (
                    isinstance(node, ast.ImportFrom)
                    and node.level == 0
                    and node.module == "__future__"
                    and any(alias.name == "annotations" for alias in node.names)
                )
            elif isinstance(
                node, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef
            ):
                if node.name in self.domain_symbols:
                    self.report(node, "CA109", "Declare each module binding once.")
                if not node.name.startswith("_"):
                    self.exports.add(node.name)
                if isinstance(node, ast.ClassDef):
                    self.domain_types.add(node.name)
                self.domain_symbols.add(node.name)
            elif (
                isinstance(node, ast.AnnAssign)
                and isinstance(node.target, ast.Name)
                and not node.target.id.startswith("_")
                and node.target.id.isupper()
            ):
                if node.target.id in self.domain_symbols:
                    self.report(node, "CA109", "Declare each module binding once.")
                self.exports.add(node.target.id)
                self.domain_symbols.add(node.target.id)

        if self.domain_symbols and not postponed:
            self.report(
                self.tree,
                "CA109",
                "Put from __future__ import annotations above declarations.",
            )
        declarations = {id(node) for node in self.tree.body}
        for node in self.tree.body:
            self._statement(node)
            if isinstance(node, ast.ClassDef):
                declarations.update(id(item) for item in node.body)
        top_level = {id(node) for node in self.tree.body}
        annotations = _annotation_nodes(self.tree)
        for node in ast.walk(self.tree):
            self._binding_and_effect(node, top_level, declarations, annotations)
        if self.domain:
            self.diagnostics.extend(domain_recursion(self.tree, self.path))

    def _import(self, node: ast.Import | ast.ImportFrom) -> None:
        if isinstance(node, ast.Import):
            code = "CA120" if self.domain else "CA108"
            self.report(
                node, code, "Import approved symbols with from module import name."
            )
            return
        module = node.module or ""
        internal = node.level > 0 or self.policy.contains(module)
        is_stdlib = module.partition(".")[0] in sys.stdlib_module_names
        for alias in node.names:
            if alias.name == "*":
                self.report(alias, "CA108", "List imported names explicitly.")
                continue
            binding = alias.asname or alias.name
            target = f"{'.' * node.level}{module}.{alias.name}"
            if internal:
                self._application_import(node, module, binding)
                if self.domain:
                    self.domain_symbols.add(binding)
                    self.domain_types.add(binding)
                if alias.asname is not None:
                    self.report(
                        alias, "CA108", "Use the declared name for project symbols."
                    )
            elif not self.policy.permits_external_symbol(
                self.module, module, alias.name, is_stdlib=is_stdlib
            ):
                code = "CA120" if self.domain else "CA116"
                if is_stdlib:
                    message = f"Standard-library symbol {target!r} is outside the {self.role} policy."
                else:
                    message = (
                        f"Third-party symbol {target!r} belongs in infrastructure."
                    )
                self.report(alias, code, message)
            if binding in {"self", "cls", "type", "__name__"}:
                self.report(
                    alias, "CA108", f"Keep {binding!r} bound to its declared meaning."
                )
            if binding in self.aliases and self.aliases[binding] != target:
                self.report(alias, "CA108", f"Give {binding!r} a single import origin.")
            self.aliases[binding] = target

    def _application_import(
        self, node: ast.ImportFrom, module: str, binding: str
    ) -> None:
        base = ".".join(self.module.split(".")[: -node.level]) if node.level else ""
        qualified = ".".join(part for part in (base, module) if part)
        role = self.policy.role_of(qualified)
        if role == Role.DTO:
            self.dto_types.add(binding)
        elif role == Role.PORT:
            self.port_types.add(binding)
        elif role == Role.DOMAIN and self.ports:
            self.domain_types.add(binding)
        elif role == Role.USE_CASE and self.layer in {
            Layer.ADAPTERS,
            Layer.INFRASTRUCTURE,
        }:
            self.annotation_only.add(binding)

    def _statement(self, node: ast.stmt) -> None:
        if isinstance(node, ast.Import | ast.ImportFrom) or _docstring(node):
            return
        if isinstance(node, ast.ClassDef):
            self._class(node)
        elif not (self.ports or self.dto) and isinstance(
            node, ast.FunctionDef | ast.AsyncFunctionDef
        ):
            self._function(node)
        elif not (self.ports or self.dto) and isinstance(node, ast.AnnAssign):
            self._constant(node)
        elif self.module == f"{self.policy.package}.bootstrap.__main__" and _main_guard(
            node
        ):
            return
        else:
            self.report(
                node,
                "CA109",
                "Use declarations at module scope and place execution in a function.",
            )

    def _constant(self, node: ast.AnnAssign) -> None:
        if not (
            isinstance(node.target, ast.Name)
            and node.target.id.isupper()
            and node.value is not None
            and immutable_literal(node.value)
        ):
            self.report(
                node, "CA109", "Use an annotated immutable UPPER_CASE module constant."
            )
        self._annotation(node.annotation)

    def _class(self, node: ast.ClassDef) -> None:
        base = self._qualified(node.bases[0]) if len(node.bases) == 1 else ""
        if self.ports:
            if base != "typing.Protocol" or node.keywords or node.decorator_list:
                self.report(
                    node,
                    "CA110",
                    "Declare a port as a direct, undecorated typing.Protocol.",
                )
        else:
            self._concrete_class(node, base)
        if self.domain and base == "enum.StrEnum":
            self._enum(node)
            return

        methods = []
        names: set[str] = set()
        for item in node.body:
            if _docstring(item):
                continue
            name = _member_name(item)
            if name is not None:
                if name in names:
                    self.report(
                        item, "CA111", "Declare each class field or method once."
                    )
                names.add(name)
            if (
                isinstance(item, ast.FunctionDef | ast.AsyncFunctionDef)
                and not self.dto
            ):
                methods.append(item)
                self._function(item, method=True)
                continue
            if isinstance(item, ast.AnnAssign) and not self.ports:
                self._field(item)
                continue
            if isinstance(item, ast.Pass) and not (
                self.domain or self.dto or self.ports
            ):
                continue
            self.report(
                item, "CA111", "Use typed fields and methods owned by this layer."
            )
        if self.ports and not methods:
            self.report(
                node, "CA112", "Declare at least one typed method on each port."
            )
        if (self.domain or self.dto) and not any(
            isinstance(item, ast.AnnAssign) for item in node.body
        ):
            self.report(node, "CA121", "Declare at least one immutable record field.")

    def _concrete_class(self, node: ast.ClassDef, base: str) -> None:
        enum = self.domain and base == "enum.StrEnum"
        if (node.bases and not enum) or node.keywords:
            self.report(
                node,
                "CA110",
                "Prefer composition and use structural ports for implementations.",
            )
        record = self.core
        needs_dataclass = not enum and record
        decorators = node.decorator_list
        if not decorators or self._qualified(decorators[0]) != "typing.final":
            self.report(
                node, "CA110", "Mark concrete classes @final using typing.final."
            )
            return
        if len(decorators) == 1 and not needs_dataclass:
            return
        if (
            self.domain
            and not enum
            and len(decorators) == 3
            and self._decorator_name(decorators[1]) == f"{FORMAL_API}.machine"
            and self._dataclass(decorators[2], kw_only=True)
        ):
            return
        if (
            enum
            or len(decorators) != 2
            or not self._dataclass(decorators[1], kw_only=record)
        ):
            self.report(
                node,
                "CA110",
                "Use @final and a frozen, slotted dataclass for core records.",
            )

    def _dataclass(self, node: ast.expr, *, kw_only: bool) -> bool:
        if (
            not isinstance(node, ast.Call)
            or node.args
            or self._qualified(node.func) != "dataclasses.dataclass"
        ):
            return False
        required = {"frozen", "slots", "kw_only"} if kw_only else {"frozen", "slots"}
        keys = {option.arg for option in node.keywords}
        return (
            required <= keys
            and keys <= {"frozen", "slots", "kw_only"}
            and all(
                isinstance(option.value, ast.Constant) and option.value.value is True
                for option in node.keywords
            )
        )

    def _enum(self, node: ast.ClassDef) -> None:
        members: set[str] = set()
        names: set[str] = set()
        for item in node.body:
            if _docstring(item):
                continue
            if (
                isinstance(item, ast.Assign)
                and len(item.targets) == 1
                and isinstance(item.targets[0], ast.Name)
                and item.targets[0].id.isupper()
                and not item.targets[0].id.startswith("_")
                and item.targets[0].id not in names
                and isinstance(item.value, ast.Constant)
                and isinstance(item.value.value, str)
                and item.value.value not in members
            ):
                members.add(item.value.value)
                names.add(item.targets[0].id)
            else:
                self.report(
                    item,
                    "CA121",
                    "Use unique UPPER_CASE StrEnum members with string literals.",
                )
        if not members:
            self.report(node, "CA121", "Declare at least one enum member.")

    def _field(self, node: ast.AnnAssign) -> None:
        name = node.target.id if isinstance(node.target, ast.Name) else ""
        if self.service:
            port = (
                isinstance(node.annotation, ast.Name)
                and node.annotation.id in self.port_types
            )
            if (
                not name.startswith("_")
                or name.startswith("__")
                or not (
                    port
                    or immutable_annotation(
                        node.annotation, self.dto_types, self.aliases
                    )
                )
            ):
                self.report(
                    node,
                    "CA119",
                    "Keep injected ports and immutable options in private use-case fields.",
                )
        elif not name or name.startswith("_"):
            self.report(node, "CA111", "Declare fields as public annotated names.")
        if node.value is not None and not immutable_literal(node.value):
            self.report(
                node,
                "CA111",
                "Use an immutable literal or require the value at construction.",
            )
        self._annotation(node.annotation)

    def _function(
        self, node: ast.FunctionDef | ast.AsyncFunctionDef, *, method: bool = False
    ) -> None:
        decorators = [self._decorator_name(item) for item in node.decorator_list]
        formal = (
            self.domain
            and method
            and any(
                decorator.startswith(FORMAL_API + ".")
                and decorator.rpartition(".")[2] in FORMAL_MARKERS - {"machine"}
                for decorator in decorators
            )
        )
        proof = (
            self.domain
            and not method
            and len(decorators) == 1
            and decorators[0].startswith(PROOF_API + ".")
            and decorators[0].rpartition(".")[2] in PROOF_MARKERS
        )
        fold = proof and decorators[0] == f"{PROOF_API}.fold_contract"
        if not (formal or proof) and (
            ((self.ports or self.domain or not method) and decorators)
            or any(decorator not in FUNCTION_DECORATORS for decorator in decorators)
        ):
            self.report(
                node, "CA114", "Use explicit functions and approved method decorators."
            )
        if node.name.startswith("__") and node.name not in METHODS:
            self.report(
                node, "CA114", "Use explicit methods in place of interpreter hooks."
            )
        if self.core and node.name == "__init__":
            self.report(
                node, "CA114", "Use the dataclass constructor for core records."
            )
        if (
            self.core
            and node.name == "__post_init__"
            and not (
                method
                and isinstance(node, ast.FunctionDef)
                and [arg.arg for arg in node.args.args] == ["self"]
                and not (
                    node.args.posonlyargs
                    or node.args.kwonlyargs
                    or node.args.vararg
                    or node.args.kwarg
                    or node.args.defaults
                    or decorators
                )
                and isinstance(node.returns, ast.Constant)
                and node.returns.value is None
            )
        ):
            self.report(
                node,
                "CA114",
                "Declare the invariant hook as __post_init__(self) -> None.",
            )
        args = [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]
        if method and "staticmethod" not in decorators:
            receiver = "cls" if "classmethod" in decorators else "self"
            if (
                args
                and args[0].arg == receiver
                and (node.args.posonlyargs or node.args.args)
            ):
                self.receiver_args.add(id(args.pop(0)))
                self.private_attributes.update(
                    id(child)
                    for statement in node.body
                    for child in ast.walk(statement)
                    if isinstance(child, ast.Attribute)
                    and isinstance(child.value, ast.Name)
                    and child.value.id == receiver
                )
            else:
                self.report(
                    node,
                    "CA114",
                    f"Declare {receiver!r} as the first positional parameter.",
                )
        for variadic in (node.args.vararg, node.args.kwarg):
            if variadic is not None:
                if self.ports or self.domain:
                    self.report(
                        variadic,
                        "CA114",
                        "Declare explicit parameters for ports and domain operations.",
                    )
                args.append(variadic)
        for arg in args:
            if arg.annotation is None:
                self.report(arg, "CA115", "Annotate this parameter.")
            else:
                self._signature_type(arg.annotation, node)
        if node.returns is None:
            self.report(node, "CA115", "Annotate the return type.")
        else:
            self._signature_type(node.returns, node, self_type=method)
        for default in (*node.args.defaults, *node.args.kw_defaults):
            if default is not None and not immutable_literal(default):
                self.report(
                    default, "CA114", "Use an immutable literal for the default value."
                )
        if self.ports and (node.name.startswith("_") or not _ellipsis_body(node)):
            self.report(
                node, "CA112", "Declare public port signatures with an ellipsis body."
            )
        if self.domain:
            if method and node.name in PURE_METHODS:
                self.report(
                    node, "CA130", "Use a domain-specific name for the operation."
                )
            if not isinstance(node, ast.FunctionDef) or (
                node.name.startswith("__")
                and (not method or node.name != "__post_init__")
            ):
                self.report(
                    node,
                    "CA124",
                    "Use synchronous domain operations and constructor invariants.",
                )
            elif not (formal or fold):
                self.diagnostics.extend(
                    domain_body(
                        node,
                        self.path,
                        self.domain_symbols,
                        is_method=method,
                    )
                )

    def _signature_type(
        self,
        annotation: ast.expr,
        node: ast.FunctionDef | ast.AsyncFunctionDef,
        *,
        self_type: bool = False,
    ) -> None:
        if self.ports:
            if not immutable_annotation(
                annotation, self.domain_types | self.dto_types, self.aliases
            ):
                self.report(
                    annotation,
                    "CA126",
                    "Use immutable values, domain types, or DTOs in port signatures.",
                )
        elif self.service and not node.name.startswith("_"):
            if not immutable_annotation(annotation, self.dto_types, self.aliases):
                self.report(
                    annotation,
                    "CA119",
                    "Expose only immutable values and application DTOs at use-case boundaries.",
                )
        else:
            self._annotation(annotation, self_type=self_type)

    def _annotation(self, node: ast.expr, *, self_type: bool = False) -> None:
        if self.domain or self.dto:
            if not immutable_annotation(
                node,
                self.domain_types | self.dto_types,
                self.aliases,
                self_type=self_type,
            ):
                self.report(
                    node,
                    "CA122",
                    "Use an immutable scalar, tuple, union, Literal, or named record.",
                )
        elif not self._type_expression(node):
            self.report(
                node,
                "CA115",
                "Use declarative type expressions in signatures and fields.",
            )

    def _type_expression(self, node: ast.expr) -> bool:
        if isinstance(node, ast.Name):
            return True
        if isinstance(node, ast.Attribute):
            return not node.attr.startswith("_") and self._type_expression(node.value)
        if isinstance(node, ast.Constant):
            return node.value is None or node.value is Ellipsis
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
            return self._type_expression(node.left) and self._type_expression(
                node.right
            )
        if isinstance(node, ast.Subscript):
            if self._qualified(node.value) == "typing.Literal":
                return immutable_literal(node.slice)
            arguments = (
                node.slice.elts if isinstance(node.slice, ast.Tuple) else [node.slice]
            )
            return self._type_expression(node.value) and all(
                all(self._type_expression(item) for item in arg.elts)
                if isinstance(arg, ast.List)
                else self._type_expression(arg)
                for arg in arguments
            )
        return False

    def _qualified(self, node: ast.expr) -> str:
        names = []
        while isinstance(node, ast.Attribute):
            names.append(node.attr)
            node = node.value
        if isinstance(node, ast.Name):
            return ".".join([self.aliases.get(node.id, node.id), *reversed(names)])
        return ""

    def _decorator_name(self, node: ast.expr) -> str:
        if isinstance(node, ast.Call):
            name = self._qualified(node.func)
            return name if name.startswith((FORMAL_API + ".", PROOF_API + ".")) else ""
        return self._qualified(node)

    def _binding_and_effect(
        self,
        node: ast.AST,
        top_level: set[int],
        declarations: set[int],
        annotations: set[int],
    ) -> None:
        if isinstance(node, ast.Import | ast.ImportFrom) and id(node) not in top_level:
            self.report(node, "CA108", "Put imports at module scope.")
        if isinstance(node, ast.Global | ast.Nonlocal):
            self.report(
                node,
                "CA113",
                "Pass state explicitly in place of rebinding outer state.",
            )
        if isinstance(node, ast.ClassDef) and id(node) not in top_level:
            self.report(node, "CA110", "Declare classes statically at module scope.")
        if (
            isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
            and id(node) not in declarations
        ):
            self.report(
                node, "CA115", "Declare typed functions at module or class scope."
            )
        if isinstance(node, ast.Lambda):
            self.report(node, "CA115", "Use a named typed function for the callable.")
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            self._builtin(node, annotations)
        if isinstance(node, ast.Attribute) and node.attr.startswith("__"):
            self.report(
                node,
                "CA113",
                "Use the public interface in place of interpreter internals.",
            )
        elif (
            isinstance(node, ast.Attribute)
            and node.attr.startswith("_")
            and id(node) not in self.private_attributes
        ):
            self.report(
                node, "CA119", "Use the public interface across object boundaries."
            )
        if isinstance(node, ast.Attribute | ast.Subscript) and isinstance(
            node.ctx, ast.Store | ast.Del
        ):
            root = _root_name(node)
            if self.core:
                self.report(
                    node,
                    "CA128",
                    "Build a new value or call a declared port instead of mutating object state.",
                )
            elif root in self.aliases or root in self.domain_symbols or root == "cls":
                self.report(
                    node, "CA113", "Keep imported and declared symbols read-only."
                )
        if (
            isinstance(node, ast.Name)
            and isinstance(node.ctx, ast.Load)
            and node.id in self.annotation_only
            and id(node) not in annotations
        ):
            self.report(
                node,
                "CA118",
                "Receive application operations through an argument wired in bootstrap.",
            )
        binding = _bound_name(node)
        reserved = FUNCTION_DECORATORS | {"__name__", "type"}
        if self.domain:
            reserved |= SCALAR_TYPES | PURE_CALLS | {"ValueError", "TypeError"}
        if binding and (binding in self.aliases or binding in reserved):
            self.report(
                node, "CA108", f"Keep {binding!r} bound to its declared meaning."
            )
        if binding in {"self", "cls"} and id(node) not in self.receiver_args:
            self.report(
                node, "CA127", "Use self and cls only as the original method receiver."
            )

    def _builtin(self, node: ast.Name, annotations: set[int]) -> None:
        name = node.id
        if name == "type":
            if id(node) not in annotations:
                self.report(
                    node,
                    "CA110",
                    "Use declaration syntax for classes and explicit narrowing for values.",
                )
            return
        if (
            name in BUILTIN_NAMES or name.startswith("__")
        ) and name not in self.builtins:
            self.report(
                node,
                "CA113",
                f"Use a builtin approved for {self.role}: {name!r} is outside the allowlist.",
            )


def _source_comments(source: bytes, path: str) -> list[Diagnostic]:
    return [
        Diagnostic(
            Location(path, token.start[0], token.start[1] + 1),
            "CA117",
            "Put prose in docstrings. Keep production source free of tool directives.",
        )
        for token in tokenize.tokenize(BytesIO(source).readline)
        if token.type == tokenize.COMMENT
    ]


def _annotation_nodes(tree: ast.Module) -> set[int]:
    nodes = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.arg | ast.AnnAssign):
            annotation = node.annotation
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            annotation = node.returns
        else:
            continue
        if annotation is not None:
            nodes.update(id(item) for item in ast.walk(annotation))
    return nodes


def _member_name(node: ast.stmt) -> str | None:
    if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
        return node.target.id
    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
        return node.name
    return None


def _bound_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store | ast.Del):
        return node.id
    if isinstance(
        node, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef | ast.ExceptHandler
    ):
        return node.name
    if isinstance(node, ast.arg):
        return node.arg
    if isinstance(node, ast.MatchAs | ast.MatchStar):
        return node.name
    if isinstance(node, ast.MatchMapping):
        return node.rest
    return None


def _root_name(node: ast.expr) -> str:
    while isinstance(node, ast.Attribute | ast.Subscript):
        node = node.value
    return node.id if isinstance(node, ast.Name) else ""


def _docstring(node: ast.stmt) -> bool:
    return (
        isinstance(node, ast.Expr)
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
    )


def _main_guard(node: ast.stmt) -> bool:
    if not isinstance(node, ast.If) or node.orelse:
        return False
    return ast.dump(node.test) == ast.dump(
        ast.parse('__name__ == "__main__"', mode="eval").body
    )


def _ellipsis_body(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    body = node.body[1:] if node.body and _docstring(node.body[0]) else node.body
    if len(body) != 1:
        return False
    only = body[0]
    return (
        isinstance(only, ast.Expr)
        and isinstance(only.value, ast.Constant)
        and only.value.value is Ellipsis
    )
