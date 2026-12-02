"""Shared greedy construction for solvers that score candidate paths."""

from collections.abc import Iterable
from dataclasses import dataclass
from itertools import islice
from types import MappingProxyType

from .paths import k_shortest_paths, path_links
from .problem import Demand, Link, Modulation, Path, Problem
from .solution import (
    Assignment,
    InvalidSolutionError,
    Solution,
    _assignment_slots,
    _reserved_slots,
    _slot_starts,
)


@dataclass(frozen=True, slots=True)
class _Route:
    path: Path
    links: tuple[Link, ...]
    distance_km: int
    payload_slots: int
    transponders: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Placement:
    """A feasible option returned by an allocation state's options."""

    demand: Demand
    path: Path
    links: tuple[Link, ...]
    distance_km: int
    payload_slots: int
    transponders: tuple[str, ...]
    start_slot: int


def _transponder_plan(
    bitrate_gbps: int, formats: tuple[Modulation, ...], max_payload_slots: int
) -> tuple[int, tuple[str, ...]] | None:
    """Find the smallest payload width that can carry the bitrate."""
    if not formats:
        return None

    # At each exact width, keep the plan that can carry the most traffic.
    best: list[tuple[int, tuple[str, ...]] | None] = [(0, ())]
    for width in range(1, max_payload_slots + 1):
        plans = []
        for modulation in formats:
            if modulation.payload_slots <= width:
                previous = best[width - modulation.payload_slots]
                if previous is not None:
                    capacity, names = previous
                    plans.append((capacity + modulation.line_rate_gbps, (*names, modulation.name)))
        plan = max(plans, key=lambda item: (item[0], -len(item[1])), default=None)
        if plan is not None and plan[0] >= bitrate_gbps:
            return width, plan[1]
        best.append(plan)
    return None


class PreparedProblem:
    """Precompute up to k shortest paths per endpoint pair and their modulation plans."""

    def __init__(self, problem: Problem, k: int = 5) -> None:
        if k < 1:
            raise ValueError("k must be positive")
        self.problem = problem
        self._demands = {demand.id: demand for demand in problem.demands}
        self._modulations = {modulation.name: modulation for modulation in problem.modulations}
        self._routes: dict[Demand, tuple[_Route, ...]] = {}
        paths_by_pair: dict[Link, tuple[Path, ...]] = {}
        plans: dict[tuple[int, tuple[Modulation, ...]], tuple[int, tuple[str, ...]] | None] = {}
        max_payload_slots = problem.slots_per_link - problem.guard_slots

        for demand in problem.demands:
            pair = demand.source, demand.target
            if pair not in paths_by_pair:
                paths_by_pair[pair] = k_shortest_paths(problem, *pair, k)
            routes = []
            for path in paths_by_pair[pair]:
                links = path_links(path)
                distance = sum(problem.link_lengths_km[link] for link in links)
                formats = tuple(mod for mod in problem.modulations if distance <= mod.reach_km)
                key = demand.bitrate_gbps, formats
                if key not in plans:
                    plans[key] = _transponder_plan(*key, max_payload_slots)
                plan = plans[key]
                if plan is not None:
                    width, transponders = plan
                    routes.append(_Route(path, links, distance, width, transponders))
            self._routes[demand] = tuple(routes)

    def new_state(self, fixed_assignments: Iterable[Assignment] = ()) -> "AllocationState":
        """Start a construction with the given assignments left in place."""
        state = AllocationState(self)
        for assignment in fixed_assignments:
            state.restore(assignment)
        return state


class AllocationState:
    """Current directed link loads and slot occupancy for one construction."""

    def __init__(self, prepared: PreparedProblem) -> None:
        self._prepared = prepared
        self._loads = dict.fromkeys(prepared.problem.link_lengths_km, 0)
        self.loads = MappingProxyType(self._loads)
        self.peak_load = 0
        self._occupied_slots: dict[Link, set[int]] = {}
        self._assignments: dict[int, Assignment] = {}

    def copy(self) -> "AllocationState":
        state = self._prepared.new_state()
        state._loads.update(self._loads)
        state.peak_load = self.peak_load
        state._occupied_slots = {link: slots.copy() for link, slots in self._occupied_slots.items()}
        state._assignments = self._assignments.copy()
        return state

    def options(self, demand: Demand, *, slot_choices: int = 1) -> tuple[Placement, ...]:
        """Return feasible starts for each path, in ascending slot order."""
        if slot_choices < 1:
            raise ValueError("slot_choices must be positive")
        if demand.id in self._assignments:
            raise ValueError(f"Demand {demand.id} is already assigned")
        problem = self._prepared.problem
        placements = []
        for route in self._prepared._routes[demand]:
            starts = _slot_starts(
                route.links,
                route.payload_slots + problem.guard_slots,
                problem.slots_per_link,
                self._occupied_slots,
            )
            for start_slot in islice(starts, slot_choices):
                placements.append(
                    Placement(
                        demand, route.path, route.links, route.distance_km,
                        route.payload_slots, route.transponders, start_slot,
                    )
                )
        return tuple(placements)

    def commit(self, placement: Placement) -> None:
        """Commit a placement from options, including on a copy of that state."""
        assignment = Assignment(
            placement.demand.id, placement.path, placement.transponders, placement.start_slot
        )
        reserved = _reserved_slots(self._prepared.problem, assignment, placement.payload_slots)
        self._commit(placement.demand, assignment, placement.links, reserved)

    def restore(self, assignment: Assignment) -> None:
        """Restore an existing assignment with its original route, format, and slots."""
        demand = self._prepared._demands.get(assignment.demand_id)
        if demand is None:
            raise InvalidSolutionError(f"Unknown demand {assignment.demand_id}")
        problem = self._prepared.problem
        reserved = _assignment_slots(problem, demand, assignment, self._prepared._modulations)
        self._commit(demand, assignment, path_links(assignment.path), reserved)

    def _commit(
        self, demand: Demand, assignment: Assignment, links: tuple[Link, ...], reserved: range
    ) -> None:
        if demand.id in self._assignments:
            raise InvalidSolutionError(f"Demand {demand.id} is already assigned")
        for link in links:
            occupied = self._occupied_slots.get(link)
            if occupied is not None and not occupied.isdisjoint(reserved):
                raise InvalidSolutionError(f"Placement for demand {demand.id} conflicts on link {link}")

        for link in links:
            self._occupied_slots.setdefault(link, set()).update(reserved)
            self._loads[link] += demand.bitrate_gbps
            self.peak_load = max(self.peak_load, self._loads[link])
        self._assignments[demand.id] = assignment

    def solution(self) -> Solution:
        if len(self._assignments) != len(self._prepared.problem.demands):
            raise ValueError("Cannot return a solution with unassigned demands")
        return Solution(tuple(self._assignments.values()))
