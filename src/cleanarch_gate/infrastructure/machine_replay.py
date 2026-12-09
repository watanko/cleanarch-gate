from collections import deque
from itertools import product
from typing import Any, get_type_hints

from cleanarch_gate.domain.formal_model import Scalar, State


def replay_machine(spec: dict[str, Any], owner: type) -> int:
    name = owner.__name__
    fields = spec["fields"]
    field_types = get_type_hints(owner)
    initial = getattr(owner, spec["initializer"])()

    def identify(instance: object) -> State:
        if type(instance) is not owner:
            raise AssertionError(
                f"{name} must return a value of its declared record type."
            )
        values: list[Scalar] = []
        for field in fields:
            value = getattr(instance, field["name"])
            if type(value) is not field_types[field["name"]]:
                raise AssertionError(
                    f"{name}.{field['name']} has an unexpected runtime type."
                )
            values.append(
                field["labels"].index(value.name) if field["labels"] else value
            )
        return tuple(values)

    before = tuple(spec["initial"])
    if identify(initial) != before:
        raise AssertionError(f"{name}.{spec['initializer']} diverged from {before!r}.")
    pending = deque([(before, initial)])
    visited = {before}
    checked = 1
    routes = [
        {
            (tuple(edge["before"]), tuple(edge["arguments"])): tuple(edge["after"])
            for edge in action["edges"]
        }
        for action in spec["actions"]
    ]
    accepted = [
        {tuple(state) for state in predicate["accepts"]}
        for predicate in spec["predicates"]
    ]
    while pending:
        state, instance = pending.popleft()
        for predicate, values in zip(spec["predicates"], accepted, strict=True):
            if getattr(instance, predicate["name"])() is not (state in values):
                raise AssertionError(
                    f"{name}.{predicate['name']} diverged at {state!r}."
                )
            checked += 1
        for action, edges in zip(spec["actions"], routes, strict=True):
            method = getattr(instance, action["name"])
            hints = get_type_hints(method)
            dimensions = action["parameters"]
            for inputs in product(*(dimension["values"] for dimension in dimensions)):
                expected = edges.get((state, inputs))
                values = [
                    hints[dimension["name"]][dimension["labels"][value]]
                    if dimension["labels"]
                    else value
                    for dimension, value in zip(dimensions, inputs, strict=True)
                ]
                label = f"{name}.{action['name']}{tuple(values)!r} at {state!r}"
                try:
                    result = method(*values)
                except ValueError:
                    if expected is not None:
                        raise AssertionError(
                            f"{label} rejected a modeled transition."
                        ) from None
                else:
                    actual = identify(result)
                    if actual != expected:
                        raise AssertionError(
                            f"{label} returned {actual!r}, expected {expected!r}."
                        )
                    if expected is not None and actual not in visited:
                        pending.append((actual, result))
                        visited.add(actual)
                if identify(instance) != state:
                    raise AssertionError(f"{label} modified the original state.")
                checked += 1
    return checked
