"""Bayesian tuning of a greedy solver for unprotected RMSA."""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from math import erfc, exp, isfinite, pi, sqrt
from random import Random
from statistics import fmean, pstdev

from .utils.allocation import PreparedProblem
from .utils.problem import Demand, Problem
from .utils.solution import Solution, evaluate_solution

Point = tuple[float, float]


@dataclass(frozen=True, slots=True)
class HeuristicParameters:
    """Weights for the route score and the demand ordering."""

    hop_penalty_gbps: float = 1000.0
    scarcity_weight: float = 0.0


@dataclass(frozen=True, slots=True)
class BayesianTrial:
    """Results for one parameter setting, with peak averaged over complete solutions."""

    parameters: HeuristicParameters
    unsolved_problems: int
    mean_peak_load_gbps: float | None


class BayesianRMSASolver:
    """Configure the greedy solver once on external training instances."""

    def __init__(
        self,
        parameters: HeuristicParameters,
        *,
        k: int = 5,
        trials: tuple[BayesianTrial, ...] = (),
    ) -> None:
        if k < 1:
            raise ValueError("k must be positive")
        if not isfinite(parameters.hop_penalty_gbps) or parameters.hop_penalty_gbps < 0:
            raise ValueError("The hop penalty must be nonnegative and finite")
        if not 0 <= parameters.scarcity_weight <= 1:
            raise ValueError("The scarcity weight must be between 0 and 1")
        self.parameters = parameters
        self.k = k
        self.trials = trials

    @classmethod
    def fit(
        cls,
        training_problems: Iterable[Problem],
        *,
        k: int = 5,
        evaluations: int = 24,
        seed: int = 0,
        max_hop_penalty_gbps: float = 1000.0,
    ) -> "BayesianRMSASolver":
        """Minimize failures first, then mean peak Gb/s on supplied instances.

        A Gaussian-process surrogate and expected improvement select parameter
        settings from a seeded candidate pool after three initial trials.
        """
        if k < 1:
            raise ValueError("k must be positive")
        if evaluations < 1:
            raise ValueError("Evaluations must be positive")
        if not 0 < max_hop_penalty_gbps < float("inf"):
            raise ValueError("The maximum hop penalty must be positive and finite")

        problems = tuple(training_problems)
        if not problems:
            raise ValueError("Training requires at least one problem")
        training = [_PreparedHeuristic(PreparedProblem(problem, k=k)) for problem in problems]
        # Any complete allocation's peak is at most its total offered bit rate.
        # This penalty makes one extra failed instance outweigh all peak gains.
        failure_penalty = 1 + sum(
            demand.bitrate_gbps for problem in problems for demand in problem.demands
        )

        random = Random(seed)
        candidates = [(1.0, 0.0), (0.0, 0.0), (0.0, 1.0)]
        candidates.extend((random.random(), random.random()) for _ in range(max(96, evaluations)))
        observed_points: list[Point] = []
        losses: list[float] = []
        trials: list[BayesianTrial] = []

        for _ in range(evaluations):
            if len(observed_points) < 3:
                point = candidates.pop(0)
            else:
                surrogate = _GaussianProcess(observed_points, losses)
                point = max(candidates, key=surrogate.expected_improvement)
                candidates.remove(point)
            # Sample the absolute hop penalty more densely near zero.
            parameters = HeuristicParameters(max_hop_penalty_gbps * point[0] ** 2, point[1])
            peaks = []
            for instance in training:
                solution = instance.solve(parameters)
                if solution is not None:
                    evaluation = evaluate_solution(instance.prepared.problem, solution)
                    peaks.append(evaluation.peak_link_load_gbps)
            failures = len(training) - len(peaks)
            observed_points.append(point)
            losses.append((failure_penalty * failures + sum(peaks)) / len(training))
            trials.append(BayesianTrial(parameters, failures, fmean(peaks) if peaks else None))

        best_index = min(range(len(trials)), key=losses.__getitem__)
        return cls(trials[best_index].parameters, k=k, trials=tuple(trials))

    def solve(self, problem: Problem) -> Solution | None:
        return _PreparedHeuristic(PreparedProblem(problem, k=self.k)).solve(self.parameters)


class _PreparedHeuristic:
    """Cache initial per-demand route flexibility across repeated solves."""

    def __init__(self, prepared: PreparedProblem) -> None:
        self.prepared = prepared
        initial_state = prepared.new_state()
        self.option_counts = {
            demand.id: len(initial_state.options(demand)) for demand in prepared.problem.demands
        }
        self.max_bitrate = max(
            (demand.bitrate_gbps for demand in prepared.problem.demands), default=1
        )
        self.max_options = max(1, max(self.option_counts.values(), default=0))

    def solve(self, parameters: HeuristicParameters) -> Solution | None:
        if 0 in self.option_counts.values():
            return None
        weight = parameters.scarcity_weight

        def demand_priority(demand: Demand) -> tuple[float, int, int]:
            bitrate = demand.bitrate_gbps / self.max_bitrate
            scarcity = 1 - self.option_counts[demand.id] / self.max_options
            priority = (1 - weight) * bitrate + weight * scarcity
            return -priority, -demand.bitrate_gbps, demand.id

        state = self.prepared.new_state()
        for demand in sorted(self.prepared.problem.demands, key=demand_priority):
            options = state.options(demand)
            if not options:
                return None
            placement = min(
                options,
                key=lambda option: (
                    demand.bitrate_gbps
                    + max(state.loads[link] for link in option.links)
                    + parameters.hop_penalty_gbps * len(option.links)
                ),
            )
            state.commit(placement)
        return state.solution()


def _kernel(first: Point, second: Point) -> float:
    length_scale = 0.3
    distance_squared = (first[0] - second[0]) ** 2 + (first[1] - second[1]) ** 2
    return exp(-distance_squared / (2 * length_scale**2))


def _cholesky(points: Sequence[Point]) -> list[list[float]]:
    """Decompose the kernel matrix with diagonal jitter for roundoff."""
    lower: list[list[float]] = []
    for row_index, point in enumerate(points):
        row: list[float] = []
        for column_index, other in enumerate(points[:row_index]):
            previous_row = lower[column_index]
            inner_product = sum(left * right for left, right in zip(row, previous_row))
            row.append((_kernel(point, other) - inner_product) / previous_row[-1])
        row.append(sqrt(1.0 + 1e-8 - sum(value**2 for value in row)))
        lower.append(row)
    return lower


def _forward_substitution(
    lower: Sequence[Sequence[float]], right_hand_side: Sequence[float]
) -> list[float]:
    solution: list[float] = []
    for row, value in zip(lower, right_hand_side, strict=True):
        inner_product = sum(coefficient * prior for coefficient, prior in zip(row, solution))
        solution.append((value - inner_product) / row[-1])
    return solution


class _GaussianProcess:
    def __init__(self, points: Sequence[Point], losses: Sequence[float]) -> None:
        self.points = points
        self.lower = _cholesky(points)
        mean = fmean(losses)
        scale = pstdev(losses) or 1.0
        normalized_losses = [(loss - mean) / scale for loss in losses]
        self.normalized_best = min(normalized_losses)
        self.transformed_losses = _forward_substitution(self.lower, normalized_losses)

    def expected_improvement(self, point: Point) -> float:
        covariance = [_kernel(observed, point) for observed in self.points]
        transformed = _forward_substitution(self.lower, covariance)
        mean = sum(
            weight * loss
            for weight, loss in zip(transformed, self.transformed_losses, strict=True)
        )
        variance = max(0.0, 1 - sum(value**2 for value in transformed))
        improvement = self.normalized_best - mean
        if variance == 0:
            return max(0.0, improvement)
        sigma = sqrt(variance)
        standardized = improvement / sigma
        probability = 0.5 * erfc(-standardized / sqrt(2))
        density = exp(-0.5 * standardized**2) / sqrt(2 * pi)
        return max(0.0, improvement * probability + sigma * density)
