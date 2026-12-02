"""Masked policy-gradient training for static, unprotected RMSA."""

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from math import exp, isfinite, sqrt
from random import Random

from .utils.allocation import AllocationState, Placement, PreparedProblem
from .utils.problem import Link, Problem
from .utils.solution import Solution, evaluate_solution

_Features = tuple[float, ...]
# Start with a preference for short, lightly loaded paths and low slot indices.
_INITIAL_WEIGHTS = (-2.0, -0.25, -0.5, -1.0, -0.5, -2.0, -0.5, -1.0)


@dataclass(frozen=True, slots=True)
class MaskedRLConfig:
    k: int = 5
    slot_choices: int = 2
    seed: int = 42
    learning_rate: float = 0.03
    inference_rollouts: int = 1

    def __post_init__(self) -> None:
        if min(self.k, self.slot_choices, self.inference_rollouts) < 1:
            raise ValueError("Path, slot, and rollout limits must be positive")
        if not isfinite(self.learning_rate) or self.learning_rate <= 0:
            raise ValueError("The learning rate must be finite and positive")


@dataclass(frozen=True, slots=True)
class MaskedRLRMSASolver:
    """Learn a route-and-slot policy from complete allocation episodes."""

    config: MaskedRLConfig = MaskedRLConfig()
    weights: _Features = _INITIAL_WEIGHTS
    training_episodes: int = 0
    completed_training_episodes: int = 0

    @classmethod
    def fit(
        cls,
        training_problems: Iterable[Problem],
        *,
        config: MaskedRLConfig = MaskedRLConfig(),
        epochs: int = 1,
        episodes_per_problem: int = 2,
    ) -> "MaskedRLRMSASolver":
        """Run REINFORCE with a leave-one-out return baseline per instance."""
        if epochs < 1 or episodes_per_problem < 2:
            raise ValueError("Training requires an epoch and at least two episodes per problem")
        problems = list(training_problems)
        if not problems:
            raise ValueError("At least one training problem is required")

        random = Random(config.seed)
        weights = _INITIAL_WEIGHTS
        optimizer = _Adam(len(weights), config.learning_rate)
        completed = 0
        for _ in range(epochs):
            random.shuffle(problems)
            for problem in problems:
                instance = _Instance(problem, config)
                episodes = [_rollout(instance, weights, random) for _ in range(episodes_per_problem)]
                completed += sum(episode.solution is not None for episode in episodes)
                total_return = sum(episode.reward for episode in episodes)
                advantages = [
                    episode.reward - (total_return - episode.reward) / (episodes_per_problem - 1)
                    for episode in episodes
                ]
                scale = episodes_per_problem * max(1, len(problem.demands))
                gradient = tuple(
                    sum(advantage * value for advantage, value in zip(advantages, column)) / scale
                    for column in zip(*(episode.gradient for episode in episodes), strict=True)
                )
                weights = optimizer.step(weights, gradient)
        return cls(config, weights, epochs * len(problems) * episodes_per_problem, completed)

    def solve(self, problem: Problem) -> Solution | None:
        """Use the highest-scoring feasible action, with optional sampled rollouts."""
        instance = _Instance(problem, self.config)
        best = _rollout(instance, self.weights)
        random = Random(self.config.seed)
        for _ in range(self.config.inference_rollouts - 1):
            candidate = _rollout(instance, self.weights, random, track_gradient=False)
            if candidate.reward > best.reward:
                best = candidate
        if best.solution is not None:
            evaluate_solution(problem, best.solution)
        return best.solution


class _Instance:
    def __init__(self, problem: Problem, config: MaskedRLConfig) -> None:
        self.prepared = PreparedProblem(problem, config.k)
        self.slot_choices = config.slot_choices
        self.demands = sorted(problem.demands, key=lambda demand: (-demand.bitrate_gbps, demand.id))
        self.offered_load = sum(demand.bitrate_gbps for demand in self.demands)
        self.bitrate_scale = self.demands[0].bitrate_gbps if self.demands else 1
        self.hops_scale = max(1, len(problem.nodes) - 1)
        self.reach_scale = max(modulation.reach_km for modulation in problem.modulations)
        self.slots = problem.slots_per_link
        self.guard = problem.guard_slots
        # Estimate future traffic pressure by spreading each pending demand's
        # bitrate across the paths it could use on an empty spectrum grid.
        empty = self.prepared.new_state()
        expected: defaultdict[Link, float] = defaultdict(float)
        self.pending_loads: dict[int, dict[Link, float]] = {}
        for demand in reversed(self.demands):
            self.pending_loads[demand.id] = dict(expected)
            options = empty.options(demand)
            if options:
                share = demand.bitrate_gbps / len(options)
                for option in options:
                    for link in option.links:
                        expected[link] += share

    def features(self, state: AllocationState, action: Placement) -> _Features:
        bitrate = action.demand.bitrate_gbps
        projected = [state.loads[link] + bitrate for link in action.links]
        path_peak = max(projected)
        pending = self.pending_loads[action.demand.id]
        future_peak = max(load + pending.get(link, 0.0) for load, link in zip(projected, action.links))
        hops = len(action.links)
        return (
            path_peak / self.bitrate_scale,
            sum(projected) / (hops * self.bitrate_scale),
            max(0, path_peak - state.peak_load) / self.bitrate_scale,
            future_peak / self.bitrate_scale,
            action.distance_km / self.reach_scale,
            hops / self.hops_scale,
            (action.payload_slots + self.guard) / self.slots,
            action.start_slot / self.slots,
        )


@dataclass(frozen=True, slots=True)
class _Episode:
    solution: Solution | None
    reward: float
    gradient: _Features


def _rollout(
    instance: _Instance,
    weights: _Features,
    random: Random | None = None,
    *,
    track_gradient: bool = True,
) -> _Episode:
    state = instance.prepared.new_state()
    remaining = instance.offered_load
    gradient = [0.0] * len(weights)
    for demand in instance.demands:
        # AllocationState filters reach and masks occupied or out-of-grid slots.
        actions = state.options(demand, slot_choices=instance.slot_choices)
        if not actions:
            return _Episode(None, -2.0 - remaining / instance.offered_load, tuple(gradient))
        if len(actions) == 1:
            state.commit(actions[0])
            remaining -= demand.bitrate_gbps
            continue

        features = [instance.features(state, action) for action in actions]
        scores = [sum(weight * value for weight, value in zip(weights, row, strict=True)) for row in features]
        best = max(range(len(actions)), key=scores.__getitem__)
        selected = best
        if random is not None:
            likelihoods = [exp(score - scores[best]) for score in scores]
            selected = random.choices(range(len(actions)), weights=likelihoods)[0]
            if track_gradient:
                # Gradient of log softmax over the valid actions only.
                normalizer = sum(likelihoods)
                probabilities = [value / normalizer for value in likelihoods]
                for index, column in enumerate(zip(*features, strict=True)):
                    expectation = sum(probability * feature for probability, feature in zip(probabilities, column))
                    gradient[index] += column[selected] - expectation
        state.commit(actions[selected])
        remaining -= demand.bitrate_gbps

    reward = -state.peak_load / max(1, instance.offered_load)
    return _Episode(state.solution(), reward, tuple(gradient))


class _Adam:
    """Apply bias-corrected moving averages to policy-gradient ascent."""

    def __init__(self, dimensions: int, rate: float) -> None:
        self.rate = rate
        self.first = [0.0] * dimensions
        self.second = [0.0] * dimensions
        self.steps = 0

    def step(self, weights: _Features, gradient: _Features) -> _Features:
        self.steps += 1
        first_scale = 1 - 0.9 ** self.steps
        second_scale = 1 - 0.999 ** self.steps
        updated = []
        for index, (weight, value) in enumerate(zip(weights, gradient, strict=True)):
            self.first[index] = 0.9 * self.first[index] + 0.1 * value
            self.second[index] = 0.999 * self.second[index] + 0.001 * value * value
            first = self.first[index] / first_scale
            second = self.second[index] / second_scale
            updated.append(weight + self.rate * first / (sqrt(second) + 1e-8))
        return tuple(updated)
