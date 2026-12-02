"""Traffic inputs for local training and comparison with the C solver."""

import re
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from random import Random

from .utils.problem import Link, Problem, demands_from_matrix

TOPOLOGIES = (
    ("G7", "g7", "german_links", 7),
    ("IT10", "IT10", "italian_links", 10),
)


def _c_rows(source: str, name: str) -> list[tuple[int, ...]]:
    match = re.search(
        rf"\b{re.escape(name)}\s*(?:\[[^\]]+\]\s*)+=\s*\{{(.*?)\}}\s*;",
        source,
        re.DOTALL,
    )
    if match is None:
        raise ValueError(f"Could not find {name} in problem.c")
    return [
        tuple(int(value.strip()) for value in row.split(",") if value.strip())
        for row in re.findall(r"\{([^{}]*)\}", match[1])
    ]


def _c_source(root: Path) -> str:
    return re.sub(r"/\*.*?\*/|//[^\n]*", "", (root / "problem.c").read_text(), flags=re.DOTALL)


def _links(source: str, name: str) -> dict[Link, int]:
    return {(origin, target): km for origin, target, km in _c_rows(source, name)}


def bundled_problems(root: Path, indices: Sequence[int]) -> dict[str, Problem]:
    """Read the same directed topology and traffic matrices as the C executable."""
    source = _c_source(root)
    problems = {}
    for topology, prefix, link_table, node_count in TOPOLOGIES:
        nodes = tuple(range(1, node_count + 1))
        links = _links(source, link_table)
        for index in indices:
            matrix = _c_rows(source, f"{prefix}_{index}")
            problems[f"{topology}-{index}"] = Problem(
                nodes, links, demands_from_matrix(nodes, matrix)
            )
    return problems


def synthetic_problems(root: Path, per_topology: int, seed: int) -> Iterator[Problem]:
    """Generate distinct traffic matrices using only the two topology definitions."""
    if per_topology < 1:
        raise ValueError("Generate at least one matrix per topology")
    source = _c_source(root)
    rng = Random(seed)
    for _, _, link_table, node_count in TOPOLOGIES:
        nodes = tuple(range(1, node_count + 1))
        links = _links(source, link_table)
        yield from _synthetic_topology(nodes, links, per_topology, rng)


def _synthetic_topology(
    nodes: tuple[int, ...], links: Mapping[Link, int], count: int, rng: Random
) -> Iterator[Problem]:
    seen: set[tuple[tuple[int, ...], ...]] = set()
    while len(seen) < count:
        # Sample matrix-wide load and independent ingress/egress hotspots.
        density = rng.uniform(0.25, 0.95)
        typical_rate = rng.uniform(20, 230)
        source_weights = {node: rng.uniform(0.55, 1.5) for node in nodes}
        target_weights = {node: rng.uniform(0.55, 1.5) for node in nodes}
        matrix = tuple(
            tuple(
                max(1, min(350, round(
                    typical_rate * source_weights[source] * target_weights[target]
                    * rng.lognormvariate(0, 0.45)
                )))
                if source != target and rng.random() < density else 0
                for target in nodes
            )
            for source in nodes
        )
        demands = demands_from_matrix(nodes, matrix)
        if demands and matrix not in seen:
            seen.add(matrix)
            yield Problem(nodes, links, demands)
