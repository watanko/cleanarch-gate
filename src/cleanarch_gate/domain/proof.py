"""Declarations consumed by the strict domain proof checker."""

from collections.abc import Callable
from typing import TypeVar

F = TypeVar("F", bound=Callable[..., object])


def _identity(function: F) -> F:
    return function


def contract(*, requires: str = "True", ensures: str) -> Callable[[F], F]:
    """Verify that valid inputs return a value satisfying the postcondition."""
    return _identity


def decision_table(*, requires: str = "True") -> Callable[[F], F]:
    """Verify coverage, exclusivity, reachability, and defined results of rules."""
    return _identity


def law(*, requires: str = "True") -> Callable[[F], F]:
    """Verify that a boolean property of declared functions always holds."""
    return _identity


def equivalent(*, other: str, requires: str = "True") -> Callable[[F], F]:
    """Verify that two implementations return the same result."""
    return _identity


def fold_contract(
    *, each: str = "True", invariant: str, ensures: str
) -> Callable[[F], F]:
    """Verify a tuple fold by base case, inductive step, and postcondition."""
    return _identity
