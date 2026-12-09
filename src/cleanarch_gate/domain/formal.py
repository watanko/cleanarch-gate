"""Declaration markers and runtime boundaries for finite domain machines."""

from collections.abc import Callable
from contextvars import ContextVar
from functools import wraps
from inspect import Signature, signature
from typing import TypeVar, get_type_hints

F = TypeVar("F", bound=Callable[..., object])
T = TypeVar("T")
Bounds = dict[str, tuple[int, int]]
_MARKER = "_cleanarch_rule"
_INIT = "__init__"
_CONSTRUCTION: ContextVar[type | None] = ContextVar(
    "domain_machine_construction", default=None
)


def _mark(function: F, kind: str, bounds: Bounds | None = None) -> F:
    setattr(function, _MARKER, (kind, dict(bounds or {})))
    return function


def initial(function: F) -> F:
    return _mark(function, "initial")


def invariant(function: F) -> F:
    return _mark(function, "invariant")


def terminal(function: F) -> F:
    return _mark(function, "terminal")


def progress(function: F) -> F:
    return _mark(function, "progress")


def cover(function: F) -> F:
    return _mark(function, "cover")


def predicate(function: F) -> F:
    return _mark(function, "predicate")


def leads_to(*, goal: str) -> Callable[[F], F]:
    return lambda function: _mark(function, "leads_to")


def transition(*, bounds: Bounds | None = None, fair: bool = False) -> Callable[[F], F]:
    """Mark a transition. Fairness is a scheduling assumption checked by TLC."""
    return lambda function: _mark(function, "transition", bounds)


def machine(
    *, bounds: Bounds | None = None, terminating: bool = True
) -> Callable[[type[T]], type[T]]:
    """Close construction around the initializer and declared transition methods."""
    limits = dict(bounds or {})

    def decorate(cls: type[T]) -> type[T]:
        constructor: Callable[..., None] = getattr(cls, _INIT)
        constructor_signature = signature(constructor)
        hints = get_type_hints(cls, localns={cls.__name__: cls})
        field_types = _parameters(constructor_signature, hints)

        @wraps(constructor)
        def guarded_init(self: T, *args: object, **kwargs: object) -> None:
            if _CONSTRUCTION.get() is not cls:
                raise TypeError(
                    "Use the domain machine's initializer or a declared transition."
                )
            bound = constructor_signature.bind(self, *args, **kwargs)
            for name, expected in field_types.items():
                _validate_value(name, bound.arguments[name], expected, limits.get(name))
            constructor(self, *args, **kwargs)

        setattr(cls, _INIT, guarded_init)
        for name, item in tuple(vars(cls).items()):
            is_static = isinstance(item, staticmethod)
            function = item.__func__ if is_static else item
            rule = getattr(function, _MARKER, None)
            if rule is not None and rule[0] in {"initial", "transition"}:
                wrapper = _operation(cls, function, rule[1])
                setattr(cls, name, staticmethod(wrapper) if is_static else wrapper)
        return cls

    return decorate


def _operation(
    owner: type, function: Callable[..., object], bounds: Bounds
) -> Callable[..., object]:
    function_signature = signature(function)
    hints = get_type_hints(function, localns={owner.__name__: owner})
    parameters = _parameters(function_signature, hints)

    @wraps(function)
    def execute(*args: object, **kwargs: object) -> object:
        bound = function_signature.bind(*args, **kwargs)
        for name, expected in parameters.items():
            _validate_value(name, bound.arguments[name], expected, bounds.get(name))
        token = _CONSTRUCTION.set(owner)
        try:
            return function(*args, **kwargs)
        finally:
            _CONSTRUCTION.reset(token)

    return execute


def _parameters(function: Signature, hints: dict[str, type]) -> dict[str, type]:
    return {name: hints[name] for name in function.parameters if name != "self"}


def _validate_value(
    name: str, value: object, expected: type, limits: tuple[int, int] | None
) -> None:
    if type(value) is not expected:
        raise ValueError(f"{name} must be exactly {expected.__name__}.")
    if limits is not None and (
        not isinstance(value, int) or not limits[0] <= value <= limits[1]
    ):
        raise ValueError(f"{name} is outside its verified domain {limits}.")
