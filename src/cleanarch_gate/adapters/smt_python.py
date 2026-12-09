import ast
import hashlib
from dataclasses import dataclass
from itertools import combinations

from cleanarch_gate.adapters.formal_python import (
    Enums,
    Source,
    local_enums,
    visible_enums,
)
from cleanarch_gate.domain.model import Diagnostic, Location
from cleanarch_gate.domain.policy import PROOF_API, PROOF_MARKERS
from cleanarch_gate.domain.proof_model import Proof, Query, Variable

OPTIONS = {
    "contract": {"requires", "ensures"},
    "decision_table": {"requires"},
    "law": {"requires"},
    "equivalent": {"requires", "other"},
    "fold_contract": {"each", "invariant", "ensures"},
}
MAX_STEPS = 1024
MAX_TERM_LENGTH = 100_000


class ProofError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class Value:
    sort: str
    term: str
    defined: str = "true"


@dataclass(frozen=True, slots=True)
class Function:
    node: ast.FunctionDef
    parameters: tuple[tuple[str, str], ...]
    result: str


@dataclass(frozen=True, slots=True)
class Outcome:
    guard: str
    result: Value


def collect_proofs(
    sources: dict[str, Source],
) -> tuple[list[Proof], list[Diagnostic]]:
    trees = {module: ast.parse(source) for module, (_, source) in sources.items()}
    enum_sets = {module: local_enums(tree) for module, tree in trees.items()}
    proofs = []
    diagnostics = []
    for module, tree in trees.items():
        path, source = sources[module]
        aliases = {
            name.asname or name.name: name.name
            for node in tree.body
            if isinstance(node, ast.ImportFrom)
            and node.module == PROOF_API
            and node.level == 0
            for name in node.names
            if name.name in PROOF_MARKERS
        }
        compiler = Compiler(tree, visible_enums(module, tree, enum_sets))
        for node in tree.body:
            if not isinstance(node, ast.FunctionDef) or not node.decorator_list:
                continue
            marker = node.decorator_list[0]
            name = marker.func if isinstance(marker, ast.Call) else marker
            kind = aliases.get(name.id) if isinstance(name, ast.Name) else None
            if kind is None:
                continue
            location = Location(path, node.lineno, node.col_offset + 1)
            try:
                if not isinstance(marker, ast.Call) or len(node.decorator_list) != 1:
                    raise ProofError(
                        "Use a single proof decorator with literal keyword arguments."
                    )
                options = _options(kind, marker)
                variables, checks = compiler.obligations(node, kind, options)
            except (ProofError, RecursionError) as exc:
                diagnostics.append(Diagnostic(location, "CA160", str(exc)))
            else:
                proofs.append(
                    Proof(
                        f"{module}.{node.name}",
                        kind,
                        location,
                        hashlib.sha256(source).hexdigest(),
                        variables,
                        tuple(checks),
                    )
                )
    return proofs, diagnostics


def mutation_equivalence(
    sources: dict[str, Source], module: str, changed: bytes, function: str
) -> tuple[tuple[Variable, ...], Query] | None:
    trees = {name: ast.parse(source) for name, (_, source) in sources.items()}
    tree = trees[module]
    if not any(
        isinstance(node, ast.FunctionDef) and node.name == function
        for node in tree.body
    ):
        return None
    enum_sets = {name: local_enums(original) for name, original in trees.items()}
    enums = visible_enums(module, tree, enum_sets)
    original = Compiler(tree, enums)
    mutant = Compiler(ast.parse(changed), enums)
    try:
        left = original._signature(original.functions[function])
        right = mutant._signature(mutant.functions[function])
        if left.parameters != right.parameters or left.result != right.result:
            return None
        variables = tuple(
            Variable(
                f"v{index}",
                name,
                sort,
                tuple(member for member, _ in enums.get(sort, ())),
            )
            for index, (name, sort) in enumerate(left.parameters)
        )
        args = tuple(Value(var.sort, var.symbol) for var in variables)
        before = original._execute(left, args, ())
        after = mutant._execute(right, args, ())
        # Prove equivalence only for total functions. Rejecting paths can have
        # different Python exceptions whose details the compiler does not model.
        distinction = _or(
            _not(before.defined),
            _not(after.defined),
            _not(_op("=", before.term, after.term)),
        )
    except (KeyError, ProofError, RecursionError):
        return None
    return variables, Query("total functions have equal results", distinction)


def _options(kind: str, marker: ast.Call) -> dict[str, str]:
    result = {}
    if marker.args:
        raise ProofError("Use named proof options.")
    for option in marker.keywords:
        if (
            option.arg not in OPTIONS[kind]
            or option.arg in result
            or not isinstance(option.value, ast.Constant)
            or not isinstance(option.value.value, str)
        ):
            raise ProofError("Use the documented proof options and string literals.")
        result[option.arg] = option.value.value
    return result


def _op(operator: str, *terms: str) -> str:
    output = "(" + " ".join((operator, *terms)) + ")"
    if len(output) > MAX_TERM_LENGTH:
        raise ProofError("The symbolic expression exceeds the verification budget.")
    return output


def _and(*terms: str) -> str:
    active = tuple(term for term in terms if term != "true")
    if len(active) <= 1:
        return active[0] if active else "true"
    return _op("and", *active)


def _or(*terms: str) -> str:
    if len(terms) <= 1:
        return terms[0] if terms else "false"
    return _op("or", *terms)


def _not(term: str) -> str:
    return _op("not", term)


def _integer(value: int) -> str:
    return str(value) if value >= 0 else _op("-", str(-value))


def _literal_int(node: ast.expr) -> int | None:
    if isinstance(node, ast.Constant) and type(node.value) is int:
        return node.value
    if (
        isinstance(node, ast.UnaryOp)
        and isinstance(node.op, ast.USub | ast.UAdd)
        and isinstance(node.operand, ast.Constant)
        and type(node.operand.value) is int
    ):
        return (
            -node.operand.value if isinstance(node.op, ast.USub) else node.operand.value
        )
    return None


def _condition(value: Value) -> str:
    if value.sort != "bool":
        raise ProofError("Conditions and proof predicates must have type bool.")
    return _and(value.defined, value.term)


class Compiler:
    def __init__(self, tree: ast.Module, enums: Enums) -> None:
        self.functions = {
            node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)
        }
        self.enums = enums
        self.steps = 0

    def obligations(
        self, node: ast.FunctionDef, kind: str, options: dict[str, str]
    ) -> tuple[tuple[Variable, ...], list[Query]]:
        self.steps = 0
        if kind == "fold_contract":
            return self._fold(node, options)
        function = self._signature(node)
        if any(name == "result" for name, _ in function.parameters):
            raise ProofError("Reserve 'result' for the postcondition's return value.")
        variables = tuple(
            Variable(
                f"v{index}",
                name,
                sort,
                tuple(member for member, _ in self.enums.get(sort, ())),
            )
            for index, (name, sort) in enumerate(function.parameters)
        )
        env = {var.name: Value(var.sort, var.symbol) for var in variables}
        assumptions = self._spec(options.get("requires", "True"), env)
        valid = _condition(assumptions)
        checks = [
            Query("precondition is defined", _not(assumptions.defined)),
            Query("precondition has an input", valid, "sat"),
        ]
        if kind == "decision_table":
            checks.extend(self._decision(function, env, valid))
            return variables, checks
        actual = self._execute(function, tuple(env.values()), ())
        checks.append(
            Query("implementation returns normally", _and(valid, _not(actual.defined)))
        )
        if kind == "contract":
            ensures = _required_option(options, "ensures")
            if not any(
                isinstance(term, ast.Name) and term.id == "result"
                for term in ast.walk(_expression_tree(ensures))
            ):
                raise ProofError("Reference 'result' in the postcondition.")
            property_value = self._spec(ensures, {**env, "result": actual})
            checks.append(
                Query(
                    "postcondition",
                    _and(valid, actual.defined, _not(_condition(property_value))),
                )
            )
        elif kind == "law":
            checks.append(Query("law holds", _and(valid, _not(_condition(actual)))))
        elif kind == "equivalent":
            other_name = _required_option(options, "other")
            other_node = self.functions.get(other_name)
            if other_node is None or other_node is node:
                raise ProofError(
                    "Name a distinct function in this module for equivalence."
                )
            other = self._execute(self._signature(other_node), tuple(env.values()), ())
            if other.sort != actual.sort:
                raise ProofError(
                    "Equivalent implementations must return the same type."
                )
            checks.extend(
                [
                    Query(
                        "reference returns normally", _and(valid, _not(other.defined))
                    ),
                    Query(
                        "results are equal",
                        _and(
                            valid,
                            actual.defined,
                            other.defined,
                            _not(_op("=", actual.term, other.term)),
                        ),
                    ),
                ]
            )
        return variables, checks

    def _signature(self, node: ast.FunctionDef) -> Function:
        args = node.args
        reserved = self.functions.keys() | self.enums.keys() | {"ValueError"}
        locals_ = {arg.arg for arg in args.args} | {
            item.id
            for item in ast.walk(node)
            if isinstance(item, ast.Name) and isinstance(item.ctx, ast.Store)
        }
        if reserved.intersection(locals_):
            raise ProofError(
                "Keep local names distinct from function, enum, and rejection names."
            )
        if (
            args.posonlyargs
            or args.vararg
            or args.kwarg
            or args.kwonlyargs
            or args.defaults
        ):
            raise ProofError(
                "Declare positional parameters with explicit types and no defaults."
            )
        return Function(
            node,
            tuple((arg.arg, self._type(arg.annotation)) for arg in args.args),
            self._type(node.returns),
        )

    def _type(self, annotation: ast.expr | None) -> str:
        if isinstance(annotation, ast.Name) and (
            annotation.id in {"int", "bool"} or annotation.id in self.enums
        ):
            return annotation.id
        raise ProofError(
            "Use int, bool, or a declared StrEnum in symbolic function signatures."
        )

    def _spec(self, expression: str, env: dict[str, Value]) -> Value:
        return self._expression(_expression_tree(expression), env, ())

    def _execute(
        self, function: Function, arguments: tuple[Value, ...], stack: tuple[str, ...]
    ) -> Value:
        name = function.node.name
        if name in stack or len(stack) >= 16:
            raise ProofError("Use acyclic symbolic helper calls with depth at most 16.")
        if tuple(value.sort for value in arguments) != tuple(
            sort for _, sort in function.parameters
        ):
            raise ProofError(
                f"Arguments do not match the symbolic signature of {name}."
            )
        env = {
            key: value
            for (key, _), value in zip(function.parameters, arguments, strict=True)
        }
        paths = self._paths(
            _body(function.node),
            env,
            _and(*(value.defined for value in arguments)),
            (*stack, name),
        )
        if any(outcome.result.sort != function.result for outcome in paths):
            raise ProofError(
                f"A return path of {name} violates its declared return type."
            )
        term = "false" if function.result == "bool" else "0"
        for outcome in reversed(paths):
            term = _op("ite", outcome.guard, outcome.result.term, term)
        return Value(function.result, term, _or(*(outcome.guard for outcome in paths)))

    def _paths(
        self,
        statements: list[ast.stmt],
        env: dict[str, Value],
        guard: str,
        stack: tuple[str, ...],
    ) -> list[Outcome]:
        if not statements:
            return []
        self._step()
        first, *rest = statements
        if isinstance(first, ast.Return) and first.value is not None:
            value = self._expression(first.value, env, stack)
            return [Outcome(_and(guard, value.defined), value)]
        if _is_rejection(first):
            return []
        if (
            isinstance(first, ast.Assign)
            and len(first.targets) == 1
            and isinstance(first.targets[0], ast.Name)
        ):
            value = self._expression(first.value, env, stack)
            return self._paths(
                rest,
                {**env, first.targets[0].id: value},
                _and(guard, value.defined),
                stack,
            )
        if isinstance(first, ast.If):
            condition = self._expression(first.test, env, stack)
            taken = _condition(condition)
            other = _and(condition.defined, _not(condition.term))
            return [
                *self._paths([*first.body, *rest], env, _and(guard, taken), stack),
                *self._paths([*first.orelse, *rest], env, _and(guard, other), stack),
            ]
        raise ProofError(
            "Use assignment, if/else, typed return, or a literal ValueError rejection."
        )

    def _step(self) -> None:
        self.steps += 1
        if self.steps > MAX_STEPS:
            raise ProofError("The declaration exceeds the symbolic evaluation budget.")

    def _expression(
        self, node: ast.expr, env: dict[str, Value], stack: tuple[str, ...]
    ) -> Value:
        self._step()
        if isinstance(node, ast.Name) and node.id in env:
            return env[node.id]
        if isinstance(node, ast.Constant) and type(node.value) is bool:
            return Value("bool", "true" if node.value else "false")
        if (number := _literal_int(node)) is not None:
            if abs(number) > 10**18:
                raise ProofError("Use integer literals from −10^18 to 10^18.")
            return Value("int", _integer(number))
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            enum = node.value.id
            for index, (name, _) in enumerate(
                self.enums.get(enum, ()) if enum not in env else ()
            ):
                if name == node.attr:
                    return Value(enum, str(index))
        if isinstance(node, ast.UnaryOp):
            operand = self._expression(node.operand, env, stack)
            if isinstance(node.op, ast.Not) and operand.sort == "bool":
                return Value("bool", _not(operand.term), operand.defined)
            if isinstance(node.op, ast.UAdd | ast.USub) and operand.sort == "int":
                term = (
                    _op("-", operand.term)
                    if isinstance(node.op, ast.USub)
                    else operand.term
                )
                return Value("int", term, operand.defined)
        if isinstance(node, ast.BinOp):
            return self._arithmetic(node, env, stack)
        if isinstance(node, ast.BoolOp):
            return self._boolean_expression(node, env, stack)
        if isinstance(node, ast.Compare):
            return self._comparison(node, env, stack)
        if isinstance(node, ast.IfExp):
            condition = self._expression(node.test, env, stack)
            _condition(condition)
            left = self._expression(node.body, env, stack)
            right = self._expression(node.orelse, env, stack)
            if left.sort == right.sort:
                return Value(
                    left.sort,
                    _op("ite", condition.term, left.term, right.term),
                    _and(
                        condition.defined,
                        _op("ite", condition.term, left.defined, right.defined),
                    ),
                )
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and not node.keywords
        ):
            callee = self.functions.get(node.func.id)
            if callee is not None and node.func.id not in env:
                return self._execute(
                    self._signature(callee),
                    tuple(self._expression(item, env, stack) for item in node.args),
                    stack,
                )
        raise ProofError(f"Unsupported symbolic expression {type(node).__name__}.")

    def _arithmetic(
        self, node: ast.BinOp, env: dict[str, Value], stack: tuple[str, ...]
    ) -> Value:
        left = self._expression(node.left, env, stack)
        right = self._expression(node.right, env, stack)
        operator = {
            ast.Add: "+",
            ast.Sub: "-",
            ast.Mult: "*",
            ast.FloorDiv: "div",
            ast.Mod: "mod",
        }.get(type(node.op))
        if left.sort != "int" or right.sort != "int" or operator is None:
            raise ProofError(
                "Use integer arithmetic from the supported symbolic subset."
            )
        if (
            operator == "*"
            and _literal_int(node.left) is None
            and _literal_int(node.right) is None
        ):
            raise ProofError("Use a literal multiplier for linear integer arithmetic.")
        if operator in {"div", "mod"} and (_literal_int(node.right) or 0) <= 0:
            raise ProofError(
                "Use a positive literal divisor for Python-compatible floor division and modulo."
            )
        return Value(
            "int",
            _op(operator, left.term, right.term),
            _and(left.defined, right.defined),
        )

    def _boolean_expression(
        self, node: ast.BoolOp, env: dict[str, Value], stack: tuple[str, ...]
    ) -> Value:
        values = [self._expression(item, env, stack) for item in node.values]
        if any(value.sort != "bool" for value in values):
            raise ProofError("Use boolean operands for and/or.")
        result = values[0]
        for value in values[1:]:
            is_and = isinstance(node.op, ast.And)
            gate = result.term if is_and else _not(result.term)
            result = Value(
                "bool",
                _op("and" if is_and else "or", result.term, value.term),
                _and(result.defined, _op("=>", gate, value.defined)),
            )
        return result

    def _comparison(
        self, node: ast.Compare, env: dict[str, Value], stack: tuple[str, ...]
    ) -> Value:
        left = self._expression(node.left, env, stack)
        guard = "true"
        defined = left.defined
        for comparison, expression in zip(node.ops, node.comparators, strict=True):
            right = self._expression(expression, env, stack)
            operator = {
                ast.Eq: "=",
                ast.NotEq: "distinct",
                ast.Lt: "<",
                ast.LtE: "<=",
                ast.Gt: ">",
                ast.GtE: ">=",
            }.get(type(comparison))
            if (
                operator is None
                or left.sort != right.sort
                or (operator not in {"=", "distinct"} and left.sort != "int")
            ):
                raise ProofError(
                    "Compare equal types and use ordered comparisons only for integers."
                )
            defined = _and(defined, _op("=>", guard, right.defined))
            guard = _and(guard, _op(operator, left.term, right.term))
            left = right
        return Value("bool", guard, defined)

    def _decision(
        self, function: Function, env: dict[str, Value], valid: str
    ) -> list[Query]:
        body = _body(function.node)
        if len(body) < 2 or not _is_rejection(body[-1]):
            raise ProofError(
                "Write decision rows as if condition: return value, followed by ValueError."
            )
        guards = []
        checks = []
        for index, row in enumerate(body[:-1], 1):
            if not isinstance(row, ast.If) or row.orelse or len(row.body) != 1:
                raise ProofError("Write one flat if/return per decision row.")
            returned = row.body[0]
            if not isinstance(returned, ast.Return) or returned.value is None:
                raise ProofError("Write one return per decision row.")
            guard = self._expression(row.test, env, (function.node.name,))
            active = _condition(guard)
            result = self._expression(returned.value, env, (function.node.name,))
            if result.sort != function.result:
                raise ProofError("Decision rows must return the declared result type.")
            guards.append(active)
            checks.extend(
                [
                    Query(
                        f"row {index} guard is defined",
                        _and(valid, _not(guard.defined)),
                    ),
                    Query(f"row {index} is reachable", _and(valid, active), "sat"),
                    Query(
                        f"row {index} result is defined",
                        _and(valid, active, _not(result.defined)),
                    ),
                ]
            )
        checks.extend(
            [
                Query(
                    "decision table covers the input domain",
                    _and(valid, _not(_or(*guards))),
                ),
                Query(
                    "decision rows are mutually exclusive",
                    _and(valid, _or(*(_and(a, b) for a, b in combinations(guards, 2)))),
                ),
            ]
        )
        return checks

    def _fold(
        self, node: ast.FunctionDef, options: dict[str, str]
    ) -> tuple[tuple[Variable, ...], list[Query]]:
        items = _fold_parameter(node)
        body = _body(node)
        if (
            len(body) != 3
            or not isinstance(body[1], ast.For)
            or not isinstance(body[2], ast.Return)
        ):
            raise ProofError(
                "Write a tuple fold as initialization, one for loop, and return."
            )
        accumulator, initial = _assignment(body[0])
        loop = body[1]
        if (
            not isinstance(loop.target, ast.Name)
            or not isinstance(loop.iter, ast.Name)
            or loop.iter.id != items
            or loop.orelse
            or len(loop.body) != 1
            or not isinstance(body[2].value, ast.Name)
            or body[2].value.id != accumulator
        ):
            raise ProofError(
                "Iterate over the declared tuple and return the accumulator."
            )
        target, step = _assignment(loop.body[0])
        item = loop.target.id
        if {accumulator, item, items}.intersection(
            self.functions.keys() | self.enums.keys()
        ):
            raise ProofError(
                "Keep fold bindings distinct from function and enum names."
            )
        if (
            target != accumulator
            or len({accumulator, item, items, "prefix_sum", "count", "result"}) != 6
        ):
            raise ProofError(
                "Use distinct accumulator and item names and reserve prefix_sum, count, and result."
            )
        spec = _required_option(options, "invariant")
        ensures = _required_option(options, "ensures")
        variables = tuple(
            Variable(f"v{index}", name, "int")
            for index, name in enumerate((accumulator, item, "prefix_sum", "count"))
        )
        full = {variable.name: Value("int", variable.symbol) for variable in variables}
        context = {name: full[name] for name in (accumulator, "prefix_sum", "count")}
        zero = Value("int", "0")
        base = self._expression(initial, {}, (node.name,))
        updated = self._expression(
            step, {accumulator: context[accumulator], item: full[item]}, (node.name,)
        )
        if base.sort != "int" or updated.sort != "int":
            raise ProofError("Use an integer accumulator for inductive tuple folds.")
        each = self._spec(options.get("each", "True"), {item: full[item]})
        condition = _condition(each)
        before = _condition(self._spec(spec, context))
        base_condition = _condition(
            self._spec(spec, {accumulator: base, "prefix_sum": zero, "count": zero})
        )
        total = context["prefix_sum"].term
        count = context["count"].term
        after = _condition(
            self._spec(
                spec,
                {
                    accumulator: updated,
                    "prefix_sum": Value("int", _op("+", total, full[item].term)),
                    "count": Value("int", _op("+", count, "1")),
                },
            )
        )
        valid_count = _op(">=", count, "0")
        post = _condition(
            self._spec(
                ensures,
                {
                    "result": context[accumulator],
                    "prefix_sum": context["prefix_sum"],
                    "count": context["count"],
                },
            )
        )
        return variables, [
            Query("item precondition is defined", _not(each.defined)),
            Query("item precondition has a witness", condition, "sat"),
            Query("induction base", _not(_and(base.defined, base_condition))),
            Query(
                "inductive step",
                _and(
                    valid_count, before, condition, _not(_and(updated.defined, after))
                ),
            ),
            Query(
                "postcondition for arbitrary tuple length",
                _and(valid_count, before, _not(post)),
            ),
        ]


def _expression_tree(expression: str) -> ast.expr:
    try:
        result = ast.parse(expression, mode="eval").body
    except SyntaxError as exc:
        raise ProofError(f"Invalid proof predicate: {exc.msg}.") from exc
    if sum(1 for _ in ast.walk(result)) > 128:
        raise ProofError("The predicate exceeds the supported expression size.")
    return result


def _required_option(options: dict[str, str], name: str) -> str:
    if name not in options or not options[name].strip():
        raise ProofError(f"Declare the {name!r} proof option.")
    return options[name]


def _body(node: ast.FunctionDef) -> list[ast.stmt]:
    first = node.body[0]
    if (
        isinstance(first, ast.Expr)
        and isinstance(first.value, ast.Constant)
        and isinstance(first.value.value, str)
    ):
        return node.body[1:]
    return node.body


def _is_rejection(statement: ast.stmt) -> bool:
    return (
        isinstance(statement, ast.Raise)
        and statement.cause is None
        and isinstance(statement.exc, ast.Call)
        and isinstance(statement.exc.func, ast.Name)
        and statement.exc.func.id == "ValueError"
        and not statement.exc.keywords
        and len(statement.exc.args) == 1
        and isinstance(statement.exc.args[0], ast.Constant)
        and isinstance(statement.exc.args[0].value, str)
    )


def _assignment(statement: ast.stmt) -> tuple[str, ast.expr]:
    if (
        isinstance(statement, ast.Assign)
        and len(statement.targets) == 1
        and isinstance(statement.targets[0], ast.Name)
    ):
        return statement.targets[0].id, statement.value
    raise ProofError("Assign the initial and next values directly to the accumulator.")


def _fold_parameter(node: ast.FunctionDef) -> str:
    args = node.args
    if (
        len(args.args) == 1
        and not (
            args.posonlyargs
            or args.kwonlyargs
            or args.vararg
            or args.kwarg
            or args.defaults
        )
        and isinstance(node.returns, ast.Name)
        and node.returns.id == "int"
    ):
        parameter = args.args[0]
        annotation = parameter.annotation
        if (
            isinstance(annotation, ast.Subscript)
            and isinstance(annotation.value, ast.Name)
            and annotation.value.id == "tuple"
            and isinstance(annotation.slice, ast.Tuple)
            and len(annotation.slice.elts) == 2
            and isinstance(annotation.slice.elts[0], ast.Name)
            and annotation.slice.elts[0].id == "int"
            and isinstance(annotation.slice.elts[1], ast.Constant)
            and annotation.slice.elts[1].value is Ellipsis
        ):
            return parameter.arg
    raise ProofError("Use a single tuple[int, ...] parameter and an int return type.")
