"""Supervised path ranking from feasible completion rollouts."""

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from itertools import combinations
from math import exp, isfinite, sqrt

from .utils.allocation import AllocationState, Placement, PreparedProblem
from .utils.problem import Demand, Link, Problem
from .utils.solution import Solution

Features = tuple[float, ...]


@dataclass(frozen=True, slots=True)
class CandidatePathRanker:
    """Linear pairwise ranker for feasible route and spectrum placements."""

    k: int
    weights: Features
    training_pairs: int

    @classmethod
    def fit(
        cls,
        training_problems: Iterable[Problem],
        *,
        k: int = 5,
        epochs: int = 200,
        l2: float = 0.01,
        labeled_states_per_problem: int | None = None,
    ) -> "CandidatePathRanker":
        """Fit preferences from counterfactual greedy remainder allocations.

        Complete rollouts are ordered by peak directed-link load. Any complete
        rollout outranks a failed rollout. Ties provide no pairwise label.
        If capped, label evenly spaced decisions along each construction.
        """
        if k < 1 or epochs < 1 or not isfinite(l2) or l2 < 0:
            raise ValueError("k and epochs must be positive and l2 finite and nonnegative")
        if labeled_states_per_problem is not None and labeled_states_per_problem < 1:
            raise ValueError("The number of labeled states must be positive")
        problems = tuple(training_problems)
        if not problems:
            raise ValueError("At least one training problem is required")

        pairs = []
        for problem in problems:
            pairs.extend(_training_pairs(PreparedProblem(problem, k=k), labeled_states_per_problem))
        weights = _fit_weights(pairs, epochs, l2) if pairs else ()
        return cls(k, weights, len(pairs))

    def solve(self, problem: Problem) -> Solution | None:
        """Allocate using the learned scores, with a greedy fallback on failure."""
        prepared = PreparedProblem(problem, k=self.k)
        demands = _ordered_demands(problem)
        state = prepared.new_state()
        if not self.weights:
            peak = _complete_greedily(state, demands)
            return state.solution() if peak is not None else None

        context = _FeatureContext(prepared, demands)
        for demand in demands:
            options = state.options(demand)
            if not options:
                fallback = prepared.new_state()
                peak = _complete_greedily(fallback, demands)
                return fallback.solution() if peak is not None else None

            def key(placement: Placement) -> tuple[float, tuple[int, ...]]:
                features = context.features(state, placement)
                score = sum(weight * feature for weight, feature in zip(self.weights, features))
                return score, _greedy_key(state, placement)

            state.commit(min(options, key=key))
        return state.solution()


def _ordered_demands(problem: Problem) -> tuple[Demand, ...]:
    return tuple(sorted(problem.demands, key=lambda demand: (-demand.bitrate_gbps, demand.id)))


def _greedy_key(state: AllocationState, placement: Placement) -> tuple[int, ...]:
    path_peak = max(state.loads[link] for link in placement.links) + placement.demand.bitrate_gbps
    return (
        max(state.peak_load, path_peak),
        path_peak,
        len(placement.links),
        placement.distance_km,
        placement.payload_slots,
        placement.start_slot,
    )


def _complete_greedily(state: AllocationState, demands: tuple[Demand, ...]) -> int | None:
    for demand in demands:
        options = state.options(demand)
        if not options:
            return None
        state.commit(min(options, key=lambda candidate: _greedy_key(state, candidate)))
    return state.peak_load


class _FeatureContext:
    def __init__(self, prepared: PreparedProblem, demands: tuple[Demand, ...]) -> None:
        problem = prepared.problem
        self.load_scale = max((demand.bitrate_gbps for demand in demands), default=1)
        self.max_hops = max(1, len(problem.nodes) - 1)
        self.max_reach = max(modulation.reach_km for modulation in problem.modulations)
        self.slots = problem.slots_per_link
        self.guard_slots = problem.guard_slots
        self.future_loads: dict[int, Mapping[Link, float]] = {}

        empty = prepared.new_state()
        expected_loads: defaultdict[Link, float] = defaultdict(float)
        for demand in reversed(demands):
            self.future_loads[demand.id] = dict(expected_loads)
            options = empty.options(demand)
            if options:
                expected_bitrate = demand.bitrate_gbps / len(options)
                for placement in options:
                    for link in placement.links:
                        expected_loads[link] += expected_bitrate

    def features(self, state: AllocationState, placement: Placement) -> Features:
        bitrate = placement.demand.bitrate_gbps
        expected = self.future_loads[placement.demand.id]
        loads = [state.loads[link] + bitrate for link in placement.links]
        future_loads = [
            load + expected.get(link, 0.0) for link, load in zip(placement.links, loads)
        ]
        hops = len(placement.links)
        return (
            max(loads) / self.load_scale,
            sum(loads) / (hops * self.load_scale),
            max(0, max(loads) - state.peak_load) / self.load_scale,
            max(future_loads) / self.load_scale,
            sum(future_loads) / (hops * self.load_scale),
            hops / self.max_hops,
            placement.distance_km / self.max_reach,
            (placement.payload_slots + self.guard_slots) / self.slots,
            placement.start_slot / self.slots,
        )


def _training_pairs(prepared: PreparedProblem, max_states: int | None) -> Iterable[Features]:
    demands = _ordered_demands(prepared.problem)
    state = prepared.new_state()
    context = _FeatureContext(prepared, demands)
    failure_cost = sum(demand.bitrate_gbps for demand in demands) + 1
    labeled_indices = None
    if max_states is not None and max_states < len(demands):
        labeled_indices = {index * len(demands) // max_states for index in range(max_states)}

    for index, demand in enumerate(demands):
        options = state.options(demand)
        if not options:
            break
        if len(options) == 1:
            state.commit(options[0])
            continue
        if labeled_indices is not None and index not in labeled_indices:
            state.commit(min(options, key=lambda option: _greedy_key(state, option)))
            continue

        remaining = demands[index + 1 :]
        candidates = []
        for placement in options:
            outcome = state.copy()
            outcome.commit(placement)
            peak = _complete_greedily(outcome, remaining)
            target = failure_cost if peak is None else peak
            candidates.append((target, _greedy_key(state, placement), placement))
        candidates.sort(key=lambda candidate: candidate[:2])
        scored = [(cost, context.features(state, placement)) for cost, _, placement in candidates]
        for (better_cost, better), (worse_cost, worse) in combinations(scored, 2):
            if better_cost < worse_cost:
                yield tuple(right - left for left, right in zip(better, worse))

        state.commit(candidates[0][2])


def _fit_weights(pairs: list[Features], epochs: int, l2: float) -> Features:
    """Fit logistic loss on preferred-vs-other feature differences."""
    count = len(pairs)
    scales = [
        max(sqrt(sum(value * value for value in column) / count), 1e-12)
        for column in zip(*pairs)
    ]
    normalized = [
        tuple(value / scale for value, scale in zip(pair, scales))
        for pair in pairs
    ]
    dimension = len(scales)
    weights = [0.0] * dimension
    # Unit second moments bound the average logistic loss curvature.
    step_size = 1.0 / (dimension / 4 + l2)
    for _ in range(epochs):
        gradient = [0.0] * dimension
        for pair in normalized:
            margin = sum(weight * delta for weight, delta in zip(weights, pair))
            if margin >= 0:
                inverse_odds = exp(-margin)
                error = inverse_odds / (1 + inverse_odds)
            else:
                error = 1 / (1 + exp(margin))
            for index, delta in enumerate(pair):
                gradient[index] += error * delta
        weights = [
            weight + step_size * (delta / count - l2 * weight)
            for weight, delta in zip(weights, gradient)
        ]
    return tuple(weight / scale for weight, scale in zip(weights, scales))
