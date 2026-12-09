import ast
from collections import Counter, defaultdict
from dataclasses import dataclass

from cleanarch_spec.adapters.formal_python import Source
from cleanarch_spec.adapters.test_policy import TestSource
from cleanarch_spec.domain.formal_model import Machine
from cleanarch_spec.domain.model import Diagnostic, Location
from cleanarch_spec.domain.policy import Policy, Role
from cleanarch_spec.domain.proof_model import Proof
from cleanarch_spec.domain.verification import Operation, VerificationPlan

Function = ast.FunctionDef | ast.AsyncFunctionDef


@dataclass(frozen=True, slots=True)
class Definition:
    module: str
    location: Location
    node: Function
    fields: dict[str, str]
    imports: dict[str, str]


def check_verification_plan(
    plan: VerificationPlan,
    policy: Policy,
    sources: dict[str, Source],
    tests: list[TestSource],
    proofs: list[Proof],
    machines: list[Machine],
    relations: set[str],
) -> list[Diagnostic]:
    definitions = _definitions(sources)
    test_defs = _definitions(
        {test.module: (test.path.as_posix(), test.content) for test in tests}
    )
    fixtures = {test.module for test in tests if test.role == "verification"}
    operations = {item.target: item for item in plan.operations}
    transactions = {item.target for item in plan.transactions}
    conformity = {item.target for item in plan.conformance}
    required_ports = {
        name
        for name, definition in definitions.items()
        if policy.role_of(definition.module) == Role.PORT
    }
    required_operations = {
        name
        for name, definition in definitions.items()
        if policy.role_of(definition.module) == Role.USE_CASE
        and all(
            not part.startswith("_")
            for part in name[len(definition.module) + 1 :].split(".")
        )
    }
    diagnostics: list[Diagnostic] = []

    def report(message: str, location: Location | None = None) -> None:
        diagnostics.append(
            Diagnostic(location or Location("verification.toml"), "CA180", message)
        )

    def same_scope(description: str, expected: set[str], found: set[str]) -> None:
        for name in sorted(expected - found):
            report(
                f"Declare {description} for {name}.",
                definitions[name].location if name in definitions else None,
            )
        for name in sorted(found - expected):
            report(f"Resolve {description} {name} to its declared role and target.")

    def fixture(name: str) -> None:
        definition = test_defs.get(name)
        if (
            definition is None
            or definition.module not in fixtures
            or name.rsplit(".", 1)[0] != definition.module
            or isinstance(definition.node, ast.AsyncFunctionDef)
        ):
            report(
                f"{name} must be a synchronous module-level fixture in tests/verification."
            )

    duplicates = (
        len(operations) != len(plan.operations)
        or len(transactions) != len(plan.transactions)
        or len(conformity) != len(plan.conformance)
        or len({rule.name for rule in plan.rules}) != len(plan.rules)
    )
    if duplicates:
        report(
            "Declare each operation, transaction, conformance target and rule ID once."
        )
    same_scope("port effect", required_ports, set(plan.ports))
    same_scope("operation", required_operations, set(operations))
    same_scope(
        "transaction contract",
        {item.target for item in plan.operations if item.mode == "transactional"},
        transactions,
    )
    if not conformity <= set(operations):
        report("Bind Alloy conformance to registered operations.")
    operation_methods: dict[str, set[str]] = defaultdict(set)
    for name in required_operations:
        owner, _, member = name.rpartition(".")
        operation_methods[owner].add(member)
    for name, definition in definitions.items():
        if policy.role_of(definition.module) == Role.USE_CASE:
            for error in _check_effects(
                definition,
                operations.get(name),
                plan.ports,
                policy,
                operation_methods[name.rsplit(".", 1)[0]],
            ):
                report(error, definition.location)

    for item in plan.transactions:
        fixture(item.invoke)
        implementation = definitions.get(item.implementation)
        if (
            implementation is None
            or policy.role_of(implementation.module) != Role.INFRASTRUCTURE
        ):
            report(
                f"Bind {item.target} to a concrete infrastructure transaction method."
            )
        elif item.target in operations:
            atomic = [
                port
                for port in operations[item.target].ports
                if plan.ports.get(port) == "atomic"
            ]
            if (
                len(atomic) == 1
                and atomic[0].rsplit(".", 1)[1] != implementation.node.name
            ):
                report(
                    f"{item.implementation} must implement the atomic port method {atomic[0]}."
                )
    for item in plan.conformance:
        fixture(item.seed)
        fixture(item.invoke)
        if item.model not in relations:
            report(f"Use an inventoried Alloy model for {item.target}: {item.model}.")
    fixture(plan.migration.legacy_write)
    fixture(plan.migration.current_write)
    fixture(plan.migration.read)

    covered = set()
    for rule in plan.rules:
        definition = definitions.get(rule.target)
        bindings = {
            "transaction": rule.target in transactions and rule.reference == "atomic",
            "conformance": rule.target in conformity and rule.reference == "alloy",
            "migration": rule.target in operations and rule.reference == "sqlite",
            "model": any(
                model.name == rule.reference
                and rule.target == f"{model.name}.{predicate.name}"
                and predicate.kind
                in {"invariant", "terminal", "progress", "leads_to", "cover"}
                for model in machines
                for predicate in model.predicates
            ),
            "proof": any(
                p.name == rule.target and p.family == rule.reference for p in proofs
            ),
        }
        if rule.evidence == "test":
            test = test_defs.get(rule.reference)
            layer = policy.layer_of(definition.module) if definition else None
            expected_module = f"tests.{layer}."
            if (
                test is None
                or not test.node.name.startswith("test_")
                or not test.module.startswith(expected_module)
                or rule.reference.rsplit(".", 2)[0] != test.module
                or not test.location.path.rsplit("/", 1)[-1].startswith("test_")
            ):
                report(f"{rule.name} must bind a concrete test in the owning layer.")
                continue
        elif not bindings[rule.evidence]:
            report(f"{rule.name} has no {rule.evidence} evidence for {rule.target}.")
            continue
        if definition is None:
            report(f"{rule.name} names an unknown target {rule.target}.")
        else:
            covered.add(rule.target)
    for target in sorted(
        (required_operations | {proof.name for proof in proofs}) - covered
    ):
        report(
            f"Bind {target} to at least one verification rule.",
            definitions[target].location,
        )
    return diagnostics


def _definitions(sources: dict[str, Source]) -> dict[str, Definition]:
    definitions = {}
    for module, (path, body) in sources.items():
        tree = ast.parse(body)
        imports = {}
        for item in tree.body:
            if isinstance(item, ast.ImportFrom):
                base = module.split(".")[: -item.level] if item.level else []
                owner = ".".join([*base, *([item.module] if item.module else [])])
                imports.update(
                    {
                        alias.asname or alias.name: f"{owner}.{alias.name}"
                        for alias in item.names
                    }
                )
        for item in tree.body:
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                definitions[f"{module}.{item.name}"] = Definition(
                    module, Location(path, item.lineno), item, {}, imports
                )
            elif isinstance(item, ast.ClassDef):
                fields = {
                    stmt.target.id: imports[stmt.annotation.id]
                    for stmt in item.body
                    if isinstance(stmt, ast.AnnAssign)
                    and isinstance(stmt.target, ast.Name)
                    and isinstance(stmt.annotation, ast.Name)
                    and stmt.annotation.id in imports
                }
                for method in item.body:
                    if isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        definitions[f"{module}.{item.name}.{method.name}"] = Definition(
                            module,
                            Location(path, method.lineno),
                            method,
                            fields,
                            imports,
                        )
    return definitions


def _check_effects(
    definition: Definition,
    operation: Operation | None,
    ports: dict[str, str],
    policy: Policy,
    siblings: set[str],
) -> list[str]:
    if definition.node.name.startswith("_") and operation is not None:
        return ["Only public application entry points can declare a port contract."]
    fields = {
        name: port
        for name, port in definition.fields.items()
        if policy.role_of(port.rsplit(".", 1)[0]) == Role.PORT
    }
    calls: dict[int, str] = {}
    uses = []
    delegates = False
    body = ast.Module(body=definition.node.body, type_ignores=[])
    for node in ast.walk(body):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            imported = definition.imports.get(node.id)
            delegates |= (
                imported is not None
                and policy.role_of(imported.rsplit(".", 1)[0]) == Role.USE_CASE
            )
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            delegates |= node.value.id == "self" and node.attr in siblings
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            receiver = node.func.value
            if (
                isinstance(receiver, ast.Attribute)
                and isinstance(receiver.value, ast.Name)
                and receiver.value.id == "self"
                and receiver.attr in fields
            ):
                calls[id(receiver)] = f"{fields[receiver.attr]}.{node.func.attr}"
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "self"
            and node.attr in fields
        ):
            uses.append(node)
    errors = (
        ["Keep application operation effects within their declared entry point."]
        if delegates
        else []
    )
    if any(id(node) not in calls for node in uses):
        errors.append(
            "Invoke port methods directly on self; keep port capabilities scoped to the declared operation."
        )
    if operation is None:
        if calls:
            errors.append("Call application ports from a declared public operation.")
        return errors
    if set(calls.values()) != set(operation.ports):
        errors.append(
            f"{operation.target} port calls must match its declaration. Found {sorted(set(calls.values()))}."
        )
    effects = Counter(ports.get(call) for call in calls.values())
    required = {"read-only": (0, 0), "single-write": (1, 0), "transactional": (0, 1)}
    if (
        effects[None]
        or (effects["write"], effects["atomic"]) != required[operation.mode]
    ):
        errors.append(f"{operation.target} violates its {operation.mode} write budget.")
    if operation.mode != "read-only":
        # An atomic or one-shot port command has one syntactic call and cannot
        # be repeated by a loop or deferred inside a nested expression.
        writes = {
            identity
            for identity, name in calls.items()
            if ports.get(name) in {"atomic", "write"}
        }
        for node in ast.walk(definition.node):
            if isinstance(
                node,
                (
                    ast.For,
                    ast.AsyncFor,
                    ast.While,
                    ast.Lambda,
                    ast.ListComp,
                    ast.SetComp,
                    ast.DictComp,
                    ast.GeneratorExp,
                ),
            ) and any(id(item) in writes for item in ast.walk(node)):
                errors.append(
                    "Perform the single write directly, outside loops and deferred expressions."
                )
                break
    return errors
