"""Graph-guided large-neighborhood search for unprotected RMSA."""

from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from math import tanh
from random import Random

from .bayesian import BayesianRMSASolver, HeuristicParameters
from .utils.allocation import AllocationState, Placement, PreparedProblem
from .utils.paths import path_links
from .utils.problem import Link, Problem
from .utils.solution import Assignment, InvalidSolutionError, Solution, evaluate_solution
from .utils.solver import Solver

_Vector = tuple[float, ...]
_Group = tuple[int, ...]
_Incidence = tuple[tuple[Link, float], ...]


@dataclass(frozen=True, slots=True)
class GNNSearchConfig:
    """Limits for candidate generation and constrained repair."""

    k: int = 5
    neighborhood_size: int = 3
    candidate_neighborhoods: int = 16
    repairs_per_iteration: int = 3
    search_budget: int = 96
    slot_choices: int = 2
    iterations: int = 8
    seed: int = 0

    def __post_init__(self) -> None:
        limits = (
            self.k,
            self.neighborhood_size,
            self.candidate_neighborhoods,
            self.repairs_per_iteration,
            self.search_budget,
            self.slot_choices,
            self.iterations,
        )
        if any(value < 1 for value in limits):
            raise ValueError("GNN search limits must be positive")


class GNNRMSASolver:
    """Learn which groups of demands to reroute and re-slot together."""

    def __init__(
        self,
        config: GNNSearchConfig = GNNSearchConfig(),
        initial_solver: Solver | None = None,
    ) -> None:
        self.config = config
        self.initial_solver = (
            initial_solver if initial_solver is not None
            else BayesianRMSASolver(HeuristicParameters(), k=config.k)
        )
        self.training_examples = 0
        self.improving_examples = 0
        self._network: _MessagePassingRanker | None = None

    @classmethod
    def fit(
        cls,
        training_problems: Iterable[Problem],
        *,
        config: GNNSearchConfig = GNNSearchConfig(),
        initial_solver: Solver | None = None,
        epochs: int = 40,
        training_rounds: int = 3,
    ) -> "GNNRMSASolver":
        """Train on peak reductions observed after bounded candidate repairs.

        If no training round finds an improvement, use candidate generation
        order to guide repair.
        """
        if epochs < 1 or training_rounds < 1:
            raise ValueError("Epochs and training rounds must be positive")
        problems = tuple(training_problems)
        if not problems:
            raise ValueError("At least one training problem is required")

        solver = cls(config, initial_solver)
        rng = Random(config.seed)
        batches = []
        for problem in problems:
            incumbent = solver.initial_solver.solve(problem)
            if incumbent is None:
                continue
            context = _SearchProblem(problem, config)
            tried: set[_Group] = set()
            for _ in range(training_rounds):
                best = _Incumbent(context, incumbent)
                groups = best.neighborhoods(config, rng, tried)
                if not groups:
                    break
                tried.update(groups)
                cases = []
                improved = None
                lowest_peak = best.evaluation.peak_link_load_gbps
                for group in groups:
                    result = _repair(context, best, group, config)
                    gain = best.evaluation.peak_link_load_gbps - result[0] if result else 0
                    cases.append((group, gain))
                    if result and result[0] < lowest_peak:
                        lowest_peak, improved = result
                if improved is None:
                    continue

                graph = _Graph(best)
                largest_gain = max(gain for _, gain in cases)
                batches.append(_TrainingBatch(
                    graph.link_features,
                    tuple((graph.group_features(group), gain / largest_gain) for group, gain in cases),
                ))
                solver.training_examples += len(cases)
                solver.improving_examples += sum(gain > 0 for _, gain in cases)
                incumbent = improved
                tried.clear()

        if batches:
            solver._network = _MessagePassingRanker(batches[0], rng)
            solver._network.fit(batches, epochs, rng)
        return solver

    def solve(self, problem: Problem) -> Solution | None:
        """Return the warm start or a validated allocation with a lower peak."""
        solution = self.initial_solver.solve(problem)
        if solution is None:
            return None
        return self.improve(problem, solution)

    def improve(self, problem: Problem, solution: Solution) -> Solution:
        """Search from a feasible allocation and keep only peak-load reductions."""
        context = _SearchProblem(problem, self.config)
        incumbent = _Incumbent(context, solution)
        rng = Random(self.config.seed)
        tried: set[_Group] = set()

        for _ in range(self.config.iterations):
            groups = incumbent.neighborhoods(self.config, rng, tried)
            if not groups:
                break
            if self._network is not None:
                graph = _Graph(incumbent)
                embeddings = self._network.embed(graph.link_features)
                groups.sort(
                    key=lambda group: self._network.score(graph.group_features(group), embeddings),
                    reverse=True,
                )

            best = None
            lowest_peak = incumbent.evaluation.peak_link_load_gbps
            for group in groups[:self.config.repairs_per_iteration]:
                result = _repair(context, incumbent, group, self.config)
                if result and result[0] < lowest_peak:
                    lowest_peak, best = result
                tried.add(group)
            if best is not None:
                incumbent = _Incumbent(context, best)
                tried.clear()
        return incumbent.solution


class _SearchProblem:
    def __init__(self, problem: Problem, config: GNNSearchConfig) -> None:
        self.problem = problem
        self.prepared = PreparedProblem(problem, config.k)
        self.demands = {demand.id: demand for demand in problem.demands}
        empty = self.prepared.new_state()
        self.candidates = {demand.id: empty.options(demand) for demand in problem.demands}
        self.modulations = {modulation.name: modulation for modulation in problem.modulations}


class _Incumbent:
    def __init__(self, context: _SearchProblem, solution: Solution) -> None:
        self.context = context
        self.solution = solution
        self.evaluation = evaluate_solution(context.problem, solution)
        self.assignments = {assignment.demand_id: assignment for assignment in solution.assignments}
        self.current = {key: path_links(assignment.path) for key, assignment in self.assignments.items()}
        self.alternatives = {
            key: tuple(item for item in context.candidates[key] if item.path != assignment.path)
            for key, assignment in self.assignments.items()
        }
        self.alt_links = {
            key: set(link for option in options for link in option.links)
            for key, options in self.alternatives.items()
        }

    def payload_slots(self, assignment: Assignment) -> int:
        return sum(self.context.modulations[name].payload_slots for name in assignment.transponders)

    def neighborhoods(
        self, config: GNNSearchConfig, rng: Random, tried: set[_Group]
    ) -> list[_Group]:
        peak = self.evaluation.peak_link_load_gbps
        if not peak:
            return []
        bottlenecks = {
            link for link, load in self.evaluation.link_loads_gbps.items() if load == peak
        }
        current = {key: set(links) for key, links in self.current.items()}
        relief = {
            key: {
                link for link in links & bottlenecks
                if any(link not in option.links for option in self.alternatives[key])
            }
            for key, links in current.items()
        }
        anchors = sorted(
            (key for key, links in relief.items() if links),
            key=lambda key: (-len(relief[key]), -self.context.demands[key].bitrate_gbps, key),
        )
        if not anchors:
            return []

        size = min(config.neighborhood_size, len(current))
        groups = []
        seen = tried.copy()
        attempts = max(len(anchors), config.candidate_neighborhoods * 6)
        for attempt in range(attempts):
            anchor = anchors[attempt] if attempt < len(anchors) else rng.choice(anchors)
            selected = {anchor}
            uncovered = bottlenecks - relief[anchor]
            while uncovered and len(selected) < size:
                options = [key for key in anchors if key not in selected and relief[key] & uncovered]
                if not options:
                    break
                key = max(options, key=lambda item: len(relief[item] & uncovered))
                selected.add(key)
                uncovered.difference_update(relief[key])
            if uncovered:
                continue

            # Try single-demand neighborhoods as well as coordinated moves.
            target_size = len(selected) if attempt % 4 == 0 else size
            while len(selected) < target_size:
                links_to_change = set().union(*(current[key] | self.alt_links[key] for key in selected))
                others = sorted(
                    ((len(links & links_to_change), key)
                     for key, links in current.items() if key not in selected),
                    key=lambda item: (-item[0], item[1]),
                )
                if attempt < len(anchors):
                    _, key = others[0]
                else:
                    _, key = rng.choice(others[:max(4, len(others) // 2)])
                selected.add(key)

            group = tuple(sorted(selected))
            if group not in seen:
                seen.add(group)
                groups.append(group)
                if len(groups) == config.candidate_neighborhoods:
                    break
        return groups


def _repair(
    context: _SearchProblem,
    incumbent: _Incumbent,
    group: _Group,
    config: GNNSearchConfig,
) -> tuple[int, Solution] | None:
    """Branch over feasible placements with the other allocations fixed."""
    selected = set(group)
    fixed = (
        assignment for key, assignment in incumbent.assignments.items() if key not in selected
    )
    state = context.prepared.new_state(fixed_assignments=fixed)
    best_peak = incumbent.evaluation.peak_link_load_gbps
    if state.peak_load >= best_peak:
        return None

    demands = sorted(
        (context.demands[key] for key in group),
        key=lambda demand: (len(context.candidates[demand.id]), -demand.bitrate_gbps, demand.id),
    )
    best_solution = None
    visited = 0

    def visit(current: AllocationState, index: int) -> None:
        nonlocal visited, best_peak, best_solution
        if visited >= config.search_budget or current.peak_load >= best_peak:
            return
        visited += 1
        if index == len(demands):
            best_peak = current.peak_load
            best_solution = current.solution()
            return

        demand = demands[index]
        existing = incumbent.assignments[demand.id]

        def bottleneck(links: tuple[Link, ...]) -> int:
            return max(current.loads[link] for link in links) + demand.bitrate_gbps

        options = current.options(demand, slot_choices=config.slot_choices)
        placements: list[tuple[int, int, Placement | None]] = [
            (bottleneck(option.links), option.start_slot, option) for option in options
        ]
        if not any(
            option.path == existing.path
            and option.start_slot == existing.start_slot
            and option.transponders == existing.transponders
            for option in options
        ):
            # An external warm start can use routes outside the candidate set.
            placements.append((bottleneck(incumbent.current[demand.id]), existing.start_slot, None))
        placements.sort(key=lambda item: item[:2])

        for peak, _, placement in placements:
            if peak >= best_peak or visited >= config.search_budget:
                break
            child = current.copy()
            if placement is None:
                try:
                    child.restore(existing)
                except InvalidSolutionError:
                    continue
            else:
                child.commit(placement)
            visit(child, index + 1)

    visit(state, 0)
    if best_solution is None:
        return None
    return best_peak, best_solution


def _mean(rows: list[_Vector], width: int) -> _Vector:
    if not rows:
        return (0.0,) * width
    return tuple(sum(values) / len(rows) for values in zip(*rows, strict=True))


def _incidence(links: Iterable[Link]) -> _Incidence:
    counts = Counter(links)
    total = counts.total()
    return tuple((link, count / total) for link, count in sorted(counts.items()))


@dataclass(frozen=True, slots=True)
class _GroupFeatures:
    local: _Vector
    current: _Incidence
    alternative: _Incidence


class _Graph:
    """One graph node per directed link and assigned demand."""

    def __init__(self, incumbent: _Incumbent) -> None:
        self.incumbent = incumbent
        self.demand_features: dict[int, _Vector] = {}
        context = incumbent.context
        problem = context.problem
        peak = incumbent.evaluation.peak_link_load_gbps
        loads = incumbent.evaluation.link_loads_gbps
        longest_link = max(problem.link_lengths_km.values(), default=1)
        longest_route = max(1, len(problem.nodes) - 1)
        current_neighbors: dict[Link, list[_Vector]] = {link: [] for link in loads}
        alternate_neighbors: dict[Link, list[_Vector]] = {link: [] for link in loads}
        occupied = dict.fromkeys(loads, 0)

        for key, links in incumbent.current.items():
            demand = context.demands[key]
            reserved = incumbent.payload_slots(incumbent.assignments[key]) + problem.guard_slots
            features = (
                demand.bitrate_gbps / peak,
                max(loads[link] for link in links) / peak,
                len(links) / longest_route,
                reserved / problem.slots_per_link,
            )
            self.demand_features[key] = features
            for link in links:
                current_neighbors[link].append(features)
                occupied[link] += reserved
            for link in incumbent.alt_links[key]:
                alternate_neighbors[link].append(features)

        self.link_features = {
            link: (
                load / peak,
                problem.link_lengths_km[link] / longest_link,
                occupied[link] / problem.slots_per_link,
                *_mean(current_neighbors[link], 4),
                *_mean(alternate_neighbors[link], 4),
                1.0,
            )
            for link, load in loads.items()
        }

    def group_features(self, group: _Group) -> _GroupFeatures:
        current = _incidence(link for key in group for link in self.incumbent.current[key])
        alternative = _incidence(
            link for key in group for link in self.incumbent.alt_links[key]
        )
        local = (
            *_mean([self.demand_features[key] for key in group], 4),
            len(group) / len(self.demand_features),
            1.0,
        )
        return _GroupFeatures(local, current, alternative)


@dataclass(frozen=True, slots=True)
class _TrainingBatch:
    link_features: Mapping[Link, _Vector]
    samples: tuple[tuple[_GroupFeatures, float], ...]


def _dot(left: tuple[float, ...] | list[float], right: _Vector) -> float:
    return sum(a * b for a, b in zip(left, right, strict=True))


class _MessagePassingRanker:
    """Trainable link messages and a neighborhood readout, fitted end to end."""

    def __init__(self, first: _TrainingBatch, rng: Random) -> None:
        link_width = len(next(iter(first.link_features.values())))
        self.hidden_size = 8
        self.link_weights = [
            [rng.uniform(-0.25, 0.25) for _ in range(link_width)]
            for _ in range(self.hidden_size)
        ]
        self.local_width = len(first.samples[0][0].local)
        self.readout = [
            rng.uniform(-0.1, 0.1)
            for _ in range(self.local_width + 2 * self.hidden_size)
        ]

    def embed(self, links: Mapping[Link, _Vector]) -> dict[Link, _Vector]:
        return {
            link: tuple(tanh(_dot(weights, features)) for weights in self.link_weights)
            for link, features in links.items()
        }

    def _inputs(self, group: _GroupFeatures, embeddings: Mapping[Link, _Vector]) -> _Vector:
        return (
            *group.local,
            *(sum(weight * embeddings[link][i] for link, weight in group.current)
              for i in range(self.hidden_size)),
            *(sum(weight * embeddings[link][i] for link, weight in group.alternative)
              for i in range(self.hidden_size)),
        )

    def score(self, group: _GroupFeatures, embeddings: Mapping[Link, _Vector]) -> float:
        return _dot(self.readout, self._inputs(group, embeddings))

    def fit(self, batches: list[_TrainingBatch], epochs: int, rng: Random) -> None:
        for _ in range(epochs):
            rng.shuffle(batches)
            for batch in batches:
                self._train_batch(batch)

    def _train_batch(self, batch: _TrainingBatch) -> None:
        embeddings = self.embed(batch.link_features)
        output_grad = [0.0] * len(self.readout)
        message_grad = {link: [0.0] * self.hidden_size for link in embeddings}
        for group, target in batch.samples:
            inputs = self._inputs(group, embeddings)
            residual = _dot(self.readout, inputs) - target
            for index, value in enumerate(inputs):
                output_grad[index] += residual * value
            for offset, neighbors in (
                (self.local_width, group.current),
                (self.local_width + self.hidden_size, group.alternative),
            ):
                for link, weight in neighbors:
                    for index in range(self.hidden_size):
                        message_grad[link][index] += residual * weight * self.readout[offset + index]

        step = 0.1 / len(batch.samples)
        for index, gradient in enumerate(output_grad):
            self.readout[index] -= step * gradient
        for index, weights in enumerate(self.link_weights):
            for feature_index in range(len(weights)):
                gradient = sum(
                    message_grad[link][index] * (1 - embeddings[link][index] ** 2)
                    * features[feature_index]
                    for link, features in batch.link_features.items()
                )
                weights[feature_index] -= step * gradient
