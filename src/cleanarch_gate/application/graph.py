from collections.abc import Iterator

from cleanarch_gate.domain.model import Location


def cyclic_components(
    graph: dict[str, dict[str, Location]],
) -> list[tuple[tuple[str, ...], Location]]:
    """Return every cyclic component, with a location on an internal edge."""
    incoming: dict[str, set[str]] = {}
    for source, targets in graph.items():
        incoming.setdefault(source, set())
        for target in targets:
            incoming.setdefault(target, set()).add(source)

    # An iterative walk avoids the Python recursion limit on large import graphs.
    finishing_order: list[str] = []
    visited: set[str] = set()
    for start in incoming:
        if start in visited:
            continue
        visited.add(start)
        stack: list[tuple[str, Iterator[str]]] = [(start, iter(graph.get(start, {})))]
        while stack:
            node, neighbors = stack[-1]
            target = next(neighbors, None)
            if target is None:
                finishing_order.append(node)
                stack.pop()
            elif target not in visited:
                visited.add(target)
                stack.append((target, iter(graph.get(target, {}))))

    components = []
    visited.clear()
    for start in reversed(finishing_order):
        if start in visited:
            continue
        pending = [start]
        visited.add(start)
        members = {start}
        while pending:
            source = pending.pop()
            for predecessor in incoming[source] - visited:
                visited.add(predecessor)
                members.add(predecessor)
                pending.append(predecessor)
        if len(members) > 1 or start in graph.get(start, {}):
            anchor = min(
                location
                for source in members
                for target, location in graph.get(source, {}).items()
                if target in members
            )
            components.append((tuple(sorted(members)), anchor))
    return sorted(components)
