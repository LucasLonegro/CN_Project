"""Construct with supervised path ranking, then repair with the trained GNN."""

from dataclasses import dataclass

from .gnn import GNNRMSASolver
from .ranking import CandidatePathRanker
from .utils.problem import Problem
from .utils.solution import Solution


@dataclass(frozen=True, slots=True)
class RankingGNNSolver:
    """Use the ranker's complete allocation as the GNN repair starting point."""

    ranking: CandidatePathRanker
    gnn: GNNRMSASolver

    def solve(self, problem: Problem) -> Solution | None:
        solution = self.ranking.solve(problem)
        if solution is None:
            return None
        return self.gnn.improve(problem, solution)
