"""Allocation types, spectrum helpers, and objective evaluation."""

from collections.abc import Iterator, Mapping, Set
from dataclasses import dataclass
from operator import index
from types import MappingProxyType

from .paths import path_length_km, path_links
from .problem import Demand, Link, Modulation, Path, Problem


@dataclass(frozen=True, slots=True)
class Assignment:
    """A demand's route and zero-based start slot for its transponder block.

    Each entry in transponders is a modulation name. Repeated names represent
    multiple transponders of the same format.
    """

    demand_id: int
    path: Path
    transponders: tuple[str, ...]
    start_slot: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "path", tuple(self.path))
        object.__setattr__(self, "transponders", tuple(self.transponders))


@dataclass(frozen=True, slots=True)
class Solution:
    assignments: tuple[Assignment, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "assignments", tuple(self.assignments))


@dataclass(frozen=True, slots=True)
class Evaluation:
    peak_link_load_gbps: int
    link_loads_gbps: Mapping[Link, int]


class InvalidSolutionError(ValueError):
    """Raised when an allocation violates the problem constraints."""


def feasible_slot_starts(
    problem: Problem,
    path: Path,
    payload_slots: int,
    occupied_slots: Mapping[Link, Set[int]],
) -> tuple[int, ...]:
    """Return ascending starts for a block including the trailing guard.

    Occupancy includes payload and guard slots. Omitted links are unused.
    """
    path_length_km(problem, path)
    if payload_slots <= 0:
        raise ValueError("Payload must occupy at least one slot")
    return tuple(
        _slot_starts(
            path_links(path),
            payload_slots + problem.guard_slots,
            problem.slots_per_link,
            occupied_slots,
        )
    )


def _slot_starts(
    links: tuple[Link, ...],
    width: int,
    slots_per_link: int,
    occupied_slots: Mapping[Link, Set[int]],
) -> Iterator[int]:
    blocked = set()
    for link in links:
        blocked.update(occupied_slots.get(link, ()))

    run_length = 0
    for slot in range(slots_per_link):
        run_length = 0 if slot in blocked else run_length + 1
        if run_length >= width:
            yield slot + 1 - width


def _reserved_slots(problem: Problem, assignment: Assignment, payload_slots: int) -> range:
    try:
        start = index(assignment.start_slot)
    except TypeError as error:
        raise InvalidSolutionError(f"Demand {assignment.demand_id} has a noninteger start slot") from error
    end = start + payload_slots + problem.guard_slots
    if not 0 <= start < end <= problem.slots_per_link:
        raise InvalidSolutionError(f"Demand {assignment.demand_id} has a slot block outside the grid")
    return range(start, end)


def _assignment_slots(
    problem: Problem,
    demand: Demand,
    assignment: Assignment,
    modulations: Mapping[str, Modulation],
) -> range:
    try:
        distance = path_length_km(problem, assignment.path)
    except ValueError as error:
        raise InvalidSolutionError(f"Demand {demand.id}: {error}") from error
    if assignment.path[0] != demand.source or assignment.path[-1] != demand.target:
        raise InvalidSolutionError(f"Demand {demand.id} has incorrect path endpoints")

    capacity = payload_slots = 0
    for name in assignment.transponders:
        modulation = modulations.get(name)
        if modulation is None or distance > modulation.reach_km:
            raise InvalidSolutionError(f"Demand {demand.id} cannot use modulation {name!r}")
        capacity += modulation.line_rate_gbps
        payload_slots += modulation.payload_slots
    if capacity < demand.bitrate_gbps:
        raise InvalidSolutionError(f"Demand {demand.id} has insufficient transponder capacity")
    return _reserved_slots(problem, assignment, payload_slots)


def evaluate_solution(problem: Problem, solution: Solution) -> Evaluation:
    """Validate a complete RMSA allocation and compute its directed link loads."""
    remaining = {demand.id: demand for demand in problem.demands}
    modulations = {modulation.name: modulation for modulation in problem.modulations}
    loads = dict.fromkeys(problem.link_lengths_km, 0)
    occupied: dict[Link, set[int]] = {link: set() for link in loads}

    for assignment in solution.assignments:
        demand = remaining.pop(assignment.demand_id, None)
        if demand is None:
            raise InvalidSolutionError(f"Unknown or duplicate demand {assignment.demand_id}")
        reserved_slots = _assignment_slots(problem, demand, assignment, modulations)
        for link in path_links(assignment.path):
            if not occupied[link].isdisjoint(reserved_slots):
                raise InvalidSolutionError(f"Demand {demand.id} overlaps spectrum on link {link}")
            occupied[link].update(reserved_slots)
            loads[link] += demand.bitrate_gbps

    if remaining:
        raise InvalidSolutionError(f"Missing assignments for demands {sorted(remaining)}")
    return Evaluation(max(loads.values(), default=0), MappingProxyType(loads))
