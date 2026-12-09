from cleanarch_spec.application.graph import cyclic_components
from cleanarch_spec.domain.model import Diagnostic, ImportRef, Location, Module
from cleanarch_spec.domain.policy import ROLE_DEPENDENCIES, Policy


def check_dependencies(
    policy: Policy, modules: list[Module], names: set[str]
) -> list[Diagnostic]:
    diagnostics = []
    by_name = {module.name: module for module in modules}
    graph: dict[str, dict[str, Location]] = {}
    for module in modules:
        origin = policy.layer_of(module.name)
        if origin is None:
            # The inventory and parser validate the root and unclassified sources.
            continue

        for ref in module.imports:
            base = _import_base(module, ref)
            if base is None:
                diagnostics.append(
                    Diagnostic(
                        ref.location,
                        "CA103",
                        "Relative import goes beyond the project package.",
                    )
                )
                continue
            target, error = _resolve(base, ref, policy, names)
            if error:
                diagnostics.append(Diagnostic(ref.location, "CA103", error))
                continue
            if policy.strict and policy.contains(target):
                if issue := _strict_local_import(base, ref, by_name):
                    diagnostics.append(Diagnostic(ref.location, "CA105", issue))
                if target in by_name:
                    graph.setdefault(module.name, {}).setdefault(target, ref.location)

            layer = policy.layer_of(target)
            if layer is not None and not policy.allows_layer(origin, layer):
                diagnostics.append(
                    Diagnostic(
                        ref.location,
                        "CA101",
                        f"{module.name} ({origin}) imports {target} ({layer}). "
                        "Move the contract inward and wire the implementation in bootstrap.",
                    )
                )
            elif policy.strict and (
                issue := _role_dependency(policy, module.name, target)
            ):
                diagnostics.append(Diagnostic(ref.location, "CA125", issue))
            elif (
                not policy.strict
                and not policy.contains(target)
                and not policy.allows_external(origin, target)
            ):
                diagnostics.append(
                    Diagnostic(
                        ref.location,
                        "CA102",
                        f"{origin} imports {target}. "
                        "Put the dependency behind an adapter or approve its package in pyproject.toml.",
                    )
                )
    if policy.strict:
        diagnostics.extend(_check_cycle(graph))
    return diagnostics


def _role_dependency(policy: Policy, source: str, target: str) -> str | None:
    origin = policy.role_of(source)
    destination = policy.role_of(target)
    if (
        origin is not None
        and destination is not None
        and destination not in ROLE_DEPENDENCIES[origin]
    ):
        return f"{origin} cannot depend on {destination}. Keep types and effects in their declared roles."
    return None


def _import_base(origin: Module, ref: ImportRef) -> str | None:
    base = ref.module
    if ref.level:
        package = origin.name.split(".")
        if not origin.is_package:
            package.pop()
        if ref.level > len(package):
            return None
        anchor = ".".join(package[: len(package) - ref.level + 1])
        base = f"{anchor}.{base}" if base else anchor

    return base


def _resolve(
    base: str, ref: ImportRef, policy: Policy, names: set[str]
) -> tuple[str, str | None]:
    if not policy.contains(base):
        return base, None
    if base not in names:
        return base, f"Local module {base!r} is missing from the source inventory."
    if base == policy.package and ref.member == "*":
        return (
            base,
            "Import layer packages explicitly when importing from the project root.",
        )
    if ref.member and ref.member != "*":
        member = f"{base}.{ref.member}"
        if member in names:
            return member, None
        if base == policy.package:
            return (
                member,
                f"Local module {member!r} is missing from the source inventory.",
            )
    return base, None


def _strict_local_import(
    base: str, ref: ImportRef, modules: dict[str, Module]
) -> str | None:
    source = modules.get(base)
    if source is None:
        return None  # The source parser already reports syntax or read errors.
    if source.is_package or ref.member is None:
        return "Import a named symbol directly from its defining module."
    if ref.member not in source.exports:
        return f"{base} must define public symbol {ref.member!r} directly."
    return None


def _check_cycle(graph: dict[str, dict[str, Location]]) -> list[Diagnostic]:
    return [
        Diagnostic(location, "CA106", f"Import cycle involving {', '.join(members)}.")
        for members, location in cyclic_components(graph)
    ]
