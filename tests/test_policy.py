import itertools
import unittest

from cleanarch_spec.application.check import check_dependencies
from cleanarch_spec.application.graph import cyclic_components
from cleanarch_spec.domain.model import ImportRef, Location, Module
from cleanarch_spec.domain.policy import Policy


class PolicyTest(unittest.TestCase):
    def test_all_role_pairs(self) -> None:
        expected = {
            "domain": {"domain"},
            "application.dto": {"application.dto"},
            "application.ports": {"domain", "application.dto", "application.ports"},
            "application.use_cases": {
                "domain",
                "application.dto",
                "application.ports",
                "application.use_cases",
            },
            "adapters": {"application.dto", "application.use_cases", "adapters"},
            "infrastructure": {
                "domain",
                "application.dto",
                "application.ports",
                "infrastructure",
            },
            "bootstrap": {
                "application.dto",
                "application.ports",
                "application.use_cases",
                "adapters",
                "infrastructure",
                "bootstrap",
            },
        }
        policy = Policy("orders", strict=True)
        for source, target in itertools.product(expected, repeat=2):
            with self.subTest(source=source, target=target):
                source_name = f"orders.{source}.a"
                target_name = f"orders.{target}.b"
                edge = ImportRef(Location("a.py"), target_name, "Symbol")
                modules = [
                    Module(source_name, False, (edge,)),
                    Module(target_name, False, (), frozenset({"Symbol"})),
                ]
                diagnostics = check_dependencies(
                    policy, modules, {source_name, target_name}
                )
                self.assertEqual(
                    not diagnostics, target in expected[source], diagnostics
                )

    def test_cycles_report_every_component_and_ignore_downstream_nodes(self) -> None:
        first = Location("a.py")
        second = Location("c.py")
        self_loop = Location("e.py")
        graph = {
            "a": {"b": first},
            "b": {"a": Location("b.py"), "c": Location("b.py", 2)},
            "c": {"d": second},
            "d": {"c": Location("d.py"), "x": Location("d.py", 2)},
            "e": {"e": self_loop},
        }
        self.assertEqual(
            cyclic_components(graph),
            [(("a", "b"), first), (("c", "d"), second), (("e",), self_loop)],
        )

    def test_cycle_discovery_is_iterative(self) -> None:
        location = Location("source.py")
        chain = {str(index): {str(index + 1): location} for index in range(3000)}
        self.assertEqual(cyclic_components(chain), [])
