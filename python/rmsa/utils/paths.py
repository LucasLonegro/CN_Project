"""Helpers for directed, loopless working routes."""

from heapq import heappop, heappush

from .problem import Link, Modulation, Path, Problem


def path_links(path: Path) -> tuple[Link, ...]:
    return tuple(zip(path, path[1:]))


def path_length_km(problem: Problem, path: Path) -> int:
    if len(path) < 2 or len(set(path)) != len(path):
        raise ValueError("A working path must connect distinct endpoints without revisiting nodes")
    try:
        return sum(problem.link_lengths_km[link] for link in path_links(path))
    except KeyError as error:
        raise ValueError(f"Path uses unavailable directed link {error.args[0]}") from error


def reachable_modulations(problem: Problem, path: Path) -> tuple[Modulation, ...]:
    """Return formats whose reach covers the route."""
    distance = path_length_km(problem, path)
    return tuple(modulation for modulation in problem.modulations if distance <= modulation.reach_km)


def k_shortest_paths(problem: Problem, source: int, target: int, k: int = 5) -> tuple[Path, ...]:
    """Enumerate up to k loopless paths by distance on small topologies."""
    if source not in problem.nodes or target not in problem.nodes or source == target:
        raise ValueError("Path endpoints must be distinct nodes in the topology")
    if k < 1:
        raise ValueError("k must be positive")

    outgoing: dict[int, list[tuple[int, int]]] = {node: [] for node in problem.nodes}
    for (origin, destination), distance in problem.link_lengths_km.items():
        outgoing[origin].append((destination, distance))

    pending = [(0, (source,))]
    paths = []
    while pending and len(paths) < k:
        distance, path = heappop(pending)
        if path[-1] == target:
            paths.append(path)
            continue
        for neighbor, link_distance in outgoing[path[-1]]:
            if neighbor not in path:
                heappush(pending, (distance + link_distance, (*path, neighbor)))
    return tuple(paths)
