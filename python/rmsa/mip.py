"""Restricted path-and-slot MIP with reduced-cost column generation."""

from dataclasses import dataclass
from math import ceil, isfinite
from time import monotonic

import numpy as np
from scipy.optimize import Bounds, LinearConstraint, OptimizeResult, linprog, milp
from scipy.sparse import csc_array

from .bayesian import BayesianRMSASolver, HeuristicParameters
from .utils.allocation import Placement, PreparedProblem
from .utils.paths import path_links
from .utils.problem import Link, Path, Problem
from .utils.solution import Assignment, InvalidSolutionError, Solution, evaluate_solution
from .utils.solver import Solver

_TOLERANCE = 1e-7


@dataclass(frozen=True, slots=True)
class MIPConfig:
    k: int = 5
    time_limit_seconds: float = 20.0
    pricing_round_limit: int = 12
    columns_per_demand_per_round: int = 5

    def __post_init__(self) -> None:
        if min(self.k, self.pricing_round_limit, self.columns_per_demand_per_round) < 1:
            raise ValueError("Candidate and pricing limits must be positive")
        if not isfinite(self.time_limit_seconds) or self.time_limit_seconds <= 0:
            raise ValueError("The time limit must be finite and positive")


@dataclass(frozen=True, slots=True)
class MIPResult:
    """A feasible incumbent, when found, and bounds for the candidate universe.

    The universe contains the configured shortest paths, their minimum-width
    modulation plans at every valid slot start, and the supplied incumbent's
    placements. A restricted-master bound alone says nothing about omitted
    columns. The reported LP lower bound includes a reduced-cost correction
    for those columns, so it can be used even if pricing stopped early.
    """

    solution: Solution | None
    peak_link_load_gbps: int | None
    lp_lower_bound_gbps: float | None
    columns: int
    pricing_rounds: int
    pricing_converged: bool
    status: str
    elapsed_seconds: float


@dataclass(frozen=True, slots=True)
class _Route:
    demand_index: int
    demand_id: int
    bitrate_gbps: int
    path: Path
    edges: tuple[int, ...]
    transponders: tuple[str, ...]
    width: int


@dataclass(frozen=True, slots=True)
class _Column:
    route: _Route
    start: int

    def assignment(self) -> Assignment:
        route = self.route
        return Assignment(route.demand_id, route.path, route.transponders, self.start)


class _Master:
    def __init__(self, problem: Problem) -> None:
        self.slots = problem.slots_per_link
        self.demand_count = len(problem.demands)
        self.edge_index = {edge: index for index, edge in enumerate(problem.link_lengths_km)}
        self.edge_count = len(self.edge_index)
        self.slot_offset = self.demand_count + self.edge_count
        row_count = self.slot_offset + self.edge_count * self.slots
        self.upper = np.ones(row_count)
        self.upper[self.demand_count:self.slot_offset] = 0
        self.lower = np.full(row_count, -np.inf)
        self.lower[:self.demand_count] = 1
        self.penalty = 1 + sum(demand.bitrate_gbps for demand in problem.demands)
        self.columns: list[_Column] = []
        self.included: dict[_Route, set[int]] = {}
        self._rows: list[int] = []
        self._values: list[int] = []
        self._offsets = [0]

    def add(self, route: _Route, start: int) -> None:
        starts = self.included.setdefault(route, set())
        if start in starts:
            return
        starts.add(start)
        self.columns.append(_Column(route, start))
        self._rows.append(route.demand_index)
        self._values.append(1)
        for edge in route.edges:
            self._rows.append(self.demand_count + edge)
            self._values.append(route.bitrate_gbps)
            first = self.slot_offset + edge * self.slots + start
            self._rows.extend(range(first, first + route.width))
            self._values.extend([1] * route.width)
        self._offsets.append(len(self._rows))

    def _matrix(self, artificial: bool) -> tuple[csc_array, np.ndarray]:
        rows = self._rows.copy()
        values = self._values.copy()
        offsets = self._offsets.copy()
        if artificial:
            for demand_index in range(self.demand_count):
                rows.append(demand_index)
                values.append(1)
                offsets.append(len(rows))
        rows.extend(range(self.demand_count, self.slot_offset))
        values.extend([-1] * self.edge_count)
        offsets.append(len(rows))
        count = len(offsets) - 1
        matrix = csc_array((values, rows, offsets), shape=(len(self.upper), count), dtype=float)
        objective = np.zeros(count)
        if artificial:
            objective[len(self.columns):-1] = self.penalty
        objective[-1] = 1
        return matrix, objective

    def relax(self, deadline: float, artificial: bool) -> OptimizeResult:
        matrix, objective = self._matrix(artificial)
        return linprog(
            objective,
            A_eq=matrix[:self.demand_count],
            b_eq=self.upper[:self.demand_count],
            A_ub=matrix[self.demand_count:],
            b_ub=self.upper[self.demand_count:],
            method="highs",
            options={"time_limit": max(1e-6, deadline - monotonic())},
        )

    def integer_search(self, deadline: float, incumbent_peak: int | None) -> OptimizeResult:
        matrix, objective = self._matrix(False)
        upper = np.ones(len(objective))
        upper[-1] = np.inf if incumbent_peak is None else incumbent_peak - 1
        integrality = np.ones(len(objective), dtype=np.uint8)
        integrality[-1] = 0
        return milp(
            objective,
            integrality=integrality,
            bounds=Bounds(np.zeros(len(objective)), upper),
            constraints=LinearConstraint(matrix, self.lower, self.upper),
            options={"time_limit": max(1e-6, deadline - monotonic()), "mip_rel_gap": 0},
        )

    def price(
        self,
        routes: list[tuple[_Route, ...]],
        relaxed: OptimizeResult,
        columns_per_demand: int,
    ) -> tuple[list[_Column], float, bool]:
        demand_duals = relaxed.eqlin.marginals
        prices = -relaxed.ineqlin.marginals
        edge_prices = prices[:self.edge_count]
        slot_prices = prices[self.edge_count:].reshape(self.edge_count, self.slots)
        # A prefix-sum difference prices each contiguous block on each route.
        prefix = np.pad(slot_prices.cumsum(axis=1), ((0, 0), (1, 0)))
        columns = []
        correction = 0.0
        converged = True
        for demand_index, options in enumerate(routes):
            best_cost = 0.0
            choices = []
            for rank, route in enumerate(options):
                edges = list(route.edges)
                width = route.width
                offsets = prefix[edges].sum(axis=0)
                reduced = (
                    route.bitrate_gbps * edge_prices[edges].sum()
                    + offsets[width:] - offsets[:-width]
                    - demand_duals[demand_index]
                )
                best_cost = min(best_cost, float(reduced.min()))
                included = self.included.get(route)
                if included:
                    reduced[list(included)] = np.inf
                if np.any(reduced < -_TOLERANCE):
                    converged = False
                    for start in np.argsort(reduced, kind="stable")[:columns_per_demand]:
                        if reduced[start] >= -_TOLERANCE:
                            break
                        choices.append((reduced[start], rank, int(start)))
            correction += best_cost
            columns.extend(
                _Column(options[rank], start)
                for _, rank, start in sorted(choices)[:columns_per_demand]
            )
        # Reducing each demand-equality dual by its most negative reduced cost
        # restores dual feasibility for unmodeled columns.
        return columns, float(relaxed.fun + correction), converged


class MIPRMSASolver:
    """Optimize a restricted route-and-spectrum MIP after root LP pricing."""

    def __init__(
        self, config: MIPConfig = MIPConfig(), initial_solver: Solver | None = None
    ) -> None:
        self.config = config
        self.initial_solver = (
            initial_solver
            if initial_solver is not None
            else BayesianRMSASolver(HeuristicParameters(hop_penalty_gbps=0), k=config.k)
        )

    def solve(self, problem: Problem) -> Solution | None:
        return self.solve_with_diagnostics(problem).solution

    def solve_with_diagnostics(self, problem: Problem) -> MIPResult:
        started = monotonic()
        if not problem.demands:
            return MIPResult(Solution(()), 0, 0.0, 0, 0, True, "optimal_within_candidates", 0.0)

        holder = self.initial_solver.solve(problem)
        peak = None if holder is None else evaluate_solution(problem, holder).peak_link_load_gbps
        lower: float | None = None
        rounds = 0
        converged = False
        master = _Master(problem)

        def result(status: str) -> MIPResult:
            return MIPResult(
                holder, peak, lower, len(master.columns), rounds, converged, status,
                monotonic() - started,
            )

        deadline = started + self.config.time_limit_seconds
        if monotonic() >= deadline:
            return result("time_limit")
        prepared = PreparedProblem(problem, self.config.k)
        routes = _candidate_routes(prepared, master.edge_index)
        if holder is None and any(not options for options in routes):
            return result("no_candidate_path")

        _seed_columns(master, prepared, routes, holder, deadline)
        artificial = holder is None
        peak_floor = max(demand.bitrate_gbps for demand in problem.demands)
        offered_load = master.penalty - 1
        bound_tolerance = _TOLERANCE * max(1, offered_load)
        pricing_deadline = started + 0.45 * self.config.time_limit_seconds
        for _ in range(self.config.pricing_round_limit):
            if monotonic() >= pricing_deadline:
                break
            relaxed = master.relax(pricing_deadline, artificial)
            if not relaxed.success:
                break
            rounds += 1
            columns, bound, converged = master.price(
                routes, relaxed, self.config.columns_per_demand_per_round
            )
            lower = max(lower or peak_floor, bound)
            if holder is None and lower > offered_load + bound_tolerance:
                # A real complete allocation carries at most the offered load.
                return result("infeasible_within_candidates")
            if peak is not None and ceil(lower - bound_tolerance) >= peak:
                return result("optimal_within_candidates")
            for column in columns:
                master.add(column.route, column.start)
            if converged:
                break

        if monotonic() >= deadline:
            return result("time_limit")
        search = master.integer_search(deadline, peak)
        if search.x is not None:
            candidate = Solution(tuple(
                column.assignment()
                for value, column in zip(search.x[:-1], master.columns, strict=True)
                if value > 0.5
            ))
            try:
                candidate_peak = evaluate_solution(problem, candidate).peak_link_load_gbps
            except InvalidSolutionError:
                return result("invalid_integer_incumbent")
            if peak is None or candidate_peak < peak:
                holder, peak = candidate, candidate_peak
        if peak is not None and lower is not None and ceil(lower - bound_tolerance) >= peak:
            return result("optimal_within_candidates")
        if search.status in (0, 2) and holder is not None:
            return result("restricted_master_optimal")
        if search.status == 1:
            return result("time_limit")
        if search.status == 2:
            return result("restricted_master_infeasible")
        return result("integer_search_stopped")


def _from_placement(
    placement: Placement, demand_index: int, edge_index: dict[Link, int], guard: int
) -> _Route:
    return _Route(
        demand_index,
        placement.demand.id,
        placement.demand.bitrate_gbps,
        placement.path,
        tuple(edge_index[edge] for edge in placement.links),
        placement.transponders,
        placement.payload_slots + guard,
    )


def _candidate_routes(
    prepared: PreparedProblem, edge_index: dict[Link, int]
) -> list[tuple[_Route, ...]]:
    problem = prepared.problem
    empty = prepared.new_state()
    return [
        tuple(
            _from_placement(placement, index, edge_index, problem.guard_slots)
            for placement in empty.options(demand)
        )
        for index, demand in enumerate(problem.demands)
    ]


def _seed_columns(
    master: _Master,
    prepared: PreparedProblem,
    routes: list[tuple[_Route, ...]],
    solution: Solution | None,
    deadline: float,
) -> None:
    problem = prepared.problem
    if solution is None:
        # Artificial variables make the LP feasible when these starts conflict.
        for options in routes:
            for route in options:
                master.add(route, 0)
        return

    demand_indices = {demand.id: index for index, demand in enumerate(problem.demands)}
    widths = {modulation.name: modulation.payload_slots for modulation in problem.modulations}
    for assignment in solution.assignments:
        index = demand_indices[assignment.demand_id]
        route = _Route(
            index,
            assignment.demand_id,
            problem.demands[index].bitrate_gbps,
            assignment.path,
            tuple(master.edge_index[edge] for edge in path_links(assignment.path)),
            assignment.transponders,
            problem.guard_slots + sum(widths[name] for name in assignment.transponders),
        )
        master.add(route, assignment.start_slot)

    # Make the integer master useful early by seeding one-demand changes
    # which respect every other demand's incumbent spectrum allocation.
    for index, demand in enumerate(problem.demands):
        if monotonic() >= deadline:
            break
        state = prepared.new_state(
            assignment for assignment in solution.assignments if assignment.demand_id != demand.id
        )
        for placement in state.options(demand):
            master.add(
                _from_placement(placement, index, master.edge_index, problem.guard_slots),
                placement.start_slot,
            )
