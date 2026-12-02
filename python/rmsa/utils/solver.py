"""Shared entry point for independent solver implementations."""

from typing import Protocol

from .problem import Problem
from .solution import Solution


class Solver(Protocol):
    def solve(self, problem: Problem) -> Solution | None:
        """Return a complete feasible allocation or None if no solution was found.

        A None result makes no claim about mathematical infeasibility. Solvers
        may receive settings or trained models at construction. Callers supply
        problem instances and evaluate the returned solutions independently.
        """
        ...
