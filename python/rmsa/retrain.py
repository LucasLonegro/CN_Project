"""Train local Joblib models and compare them with the bundled C baselines.

Run `python -m rmsa.retrain train` and then `python -m rmsa.retrain compare`
with the python/ directory on PYTHONPATH.
"""

import argparse
import json
import re
import subprocess
from collections.abc import Callable
from math import isfinite
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from time import perf_counter
from typing import BinaryIO

import joblib

from .experiment_data import bundled_problems, synthetic_problems
from .gnn import GNNSearchConfig, GNNRMSASolver
from .hybrid import RankingGNNSolver
from .masked_rl import MaskedRLConfig, MaskedRLRMSASolver
from .mip import MIPConfig, MIPRMSASolver
from .ranking import CandidatePathRanker
from .utils.problem import Problem
from .utils.solution import evaluate_solution
from .utils.solver import Solver

ROOT = Path(__file__).resolve().parents[2]
TRAIN_INDICES = (1, 2, 3)
TEST_INDICES = (4, 5)


def _write(path: Path, write: Callable[[BinaryIO], object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            write(stream)
            stream.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def _save_json(path: Path, data: object) -> None:
    _write(path, lambda stream: stream.write((json.dumps(data, indent=2) + "\n").encode()))


def train(args: argparse.Namespace) -> None:
    selected = ("ranking", "gnn") if args.model == "both" else (args.model,)
    problems = tuple(synthetic_problems(ROOT, args.per_topology, args.seed))
    for name in selected:
        print(f"Training {name} on {len(problems):,} synthetic matrices", flush=True)
        started = perf_counter()
        if name == "ranking":
            model = CandidatePathRanker.fit(
                problems,
                epochs=args.ranking_epochs,
                labeled_states_per_problem=args.ranking_states,
            )
            metrics = {
                "epochs": args.ranking_epochs,
                "labeled_states_per_problem": args.ranking_states,
                "preference_pairs": model.training_pairs,
            }
            if not model.training_pairs:
                raise RuntimeError("Synthetic ranking training produced no preference pairs")
        elif name == "gnn":
            model = GNNRMSASolver.fit(
                problems,
                config=GNNSearchConfig(seed=args.seed),
                epochs=args.gnn_epochs,
                training_rounds=args.gnn_rounds,
            )
            metrics = {
                "epochs": args.gnn_epochs,
                "training_rounds": args.gnn_rounds,
                "labeled_neighborhoods": model.training_examples,
                "improving_neighborhoods": model.improving_examples,
            }
            if not model.training_examples:
                raise RuntimeError("Synthetic GNN training produced no labeled neighborhoods")
        else:
            model = MaskedRLRMSASolver.fit(
                problems,
                config=MaskedRLConfig(
                    seed=args.seed,
                    slot_choices=args.rl_slot_choices,
                    inference_rollouts=args.rl_inference_rollouts,
                ),
                epochs=args.rl_epochs,
                episodes_per_problem=args.rl_episodes,
            )
            metrics = {
                "epochs": args.rl_epochs,
                "episodes_per_problem": args.rl_episodes,
                "slot_choices": args.rl_slot_choices,
                "inference_rollouts": args.rl_inference_rollouts,
                "training_episodes": model.training_episodes,
                "completed_training_episodes": model.completed_training_episodes,
            }
            if not model.completed_training_episodes:
                raise RuntimeError("Masked RL training produced no complete allocations")

        duration = round(perf_counter() - started, 2)
        path = args.model_dir / f"{name.replace('-', '_')}.joblib"
        _write(path, lambda stream: joblib.dump(model, stream, compress=3))
        _save_json(path.with_suffix(".json"), {
            "model": name,
            "training_problems": len(problems),
            "problems_per_topology": args.per_topology,
            "seed": args.seed,
            "training_seconds": duration,
            **metrics,
        })
        print(f"Saved {path} ({duration:.2f} s). {metrics}", flush=True)


def _c_peaks(cases: dict[str, Problem]) -> dict[str, dict[str, int]]:
    with TemporaryDirectory(prefix="rmsa-comparison-") as run_dir:
        work = Path(run_dir)
        (work / "reports").mkdir()
        binary = work / "rmsa"
        sources = sorted(str(path) for path in ROOT.glob("*.c"))
        subprocess.run(["gcc", "-std=c99", "-O2", *sources, "-lm", "-o", str(binary)], check=True)
        subprocess.run([str(binary), "g7", "it10", "nop", "benchmark"], cwd=work, check=True)
        scores = {}
        for case in cases:
            topology, index = case.split("-")
            prefix = "g7" if topology == "G7" else topology
            peaks = {}
            for mode, order in (("BENCHMARK", "ASC"), ("NOP", "ASC"), ("NOP", "DESC")):
                report = work / "reports" / f"{prefix}_{index}-{mode}-{order}.tex"
                match = re.search(r"Highest link load & (\d+) Gb/s", report.read_text())
                if match is None:
                    raise ValueError(f"Could not read peak load from {report.name}")
                peaks[f"C {mode.lower()} {order}"] = int(match[1])
            scores[case] = peaks
        return scores


def _peak(solver: Solver, problem: Problem) -> int | None:
    solution = solver.solve(problem)
    if solution is None:
        return None
    return evaluate_solution(problem, solution).peak_link_load_gbps


def _load_models(model_dir: Path) -> tuple[CandidatePathRanker, GNNRMSASolver]:
    ranking = joblib.load(model_dir / "ranking.joblib")
    gnn = joblib.load(model_dir / "gnn.joblib")
    if not isinstance(ranking, CandidatePathRanker) or not isinstance(gnn, GNNRMSASolver):
        raise TypeError("The local artifacts must contain a ranking model and a GNN solver")
    return ranking, gnn


def combine(args: argparse.Namespace) -> None:
    hybrid = RankingGNNSolver(*_load_models(args.model_dir))
    path = args.model_dir / "hybrid.joblib"
    _write(path, lambda stream: joblib.dump(hybrid, stream, compress=3))
    print(f"Saved {path}")


def compare(args: argparse.Namespace) -> None:
    ranking, gnn = _load_models(args.model_dir)

    # Reproduce the previous training split explicitly for the comparison.
    prior_training = tuple(bundled_problems(ROOT, TRAIN_INDICES).values())
    solvers: dict[str, Solver] = {
        "Ranking six matrices": CandidatePathRanker.fit(prior_training),
        "Ranking synthetic": ranking,
        "GNN six matrices": GNNRMSASolver.fit(prior_training),
        "GNN synthetic": gnn,
        "GNN search without training": GNNRMSASolver(config=gnn.config),
        "Ranking + GNN repair": RankingGNNSolver(ranking, gnn),
    }
    rl_path = args.model_dir / "masked_rl.joblib"
    if rl_path.is_file():
        rl_model = joblib.load(rl_path)
        if not isinstance(rl_model, MaskedRLRMSASolver):
            raise TypeError("The local masked RL artifact must contain a masked RL solver")
        solvers["Masked RL initialized policy"] = MaskedRLRMSASolver(config=rl_model.config)
        solvers["Masked RL"] = rl_model
    test = bundled_problems(ROOT, TEST_INDICES)
    scores = _c_peaks(test)
    mip_results = {}
    if args.mip_time_limit is not None:
        mip = MIPRMSASolver(
            config=MIPConfig(time_limit_seconds=args.mip_time_limit), initial_solver=gnn
        )
        for name, problem in test.items():
            result = mip.solve_with_diagnostics(problem)
            scores[name]["MIP + column generation"] = (
                None if result.solution is None
                else evaluate_solution(problem, result.solution).peak_link_load_gbps
            )
            mip_results[name] = {
                "status": result.status,
                "lp_lower_bound_gbps": result.lp_lower_bound_gbps,
                "columns": result.columns,
                "pricing_rounds": result.pricing_rounds,
                "pricing_converged": result.pricing_converged,
                "elapsed_seconds": result.elapsed_seconds,
            }
    for name, problem in test.items():
        for label, solver in solvers.items():
            scores[name][label] = _peak(solver, problem)

    report = {"unit": "Gb/s", "peak_link_load": scores}
    if mip_results:
        report["mip"] = {
            "initial_solver": "GNN synthetic",
            "time_limit_seconds_per_matrix": args.mip_time_limit,
            "results": mip_results,
        }
    _save_json(args.model_dir / "comparison.json", report)
    columns = tuple(next(iter(scores.values())))
    print("Matrix\t" + "\t".join(columns))
    for name, row in scores.items():
        print(name + "\t" + "\t".join(
            str(row[label]) if row[label] is not None else "unsolved" for label in columns
        ))


def _positive(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("Expected a positive integer")
    return number


def _positive_seconds(value: str) -> float:
    seconds = float(value)
    if not isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError("Expected a finite positive time limit")
    return seconds


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-dir", type=Path, default=ROOT / "python" / "models")
    subcommands = parser.add_subparsers(dest="command", required=True)
    training = subcommands.add_parser("train", help="train and save models")
    training.add_argument("--model", choices=("ranking", "gnn", "masked-rl", "both"), default="both")
    training.add_argument("--per-topology", type=_positive, default=1200)
    training.add_argument("--seed", type=int, default=42)
    training.add_argument("--ranking-epochs", type=_positive, default=24)
    training.add_argument("--ranking-states", type=_positive, default=4)
    training.add_argument("--gnn-epochs", type=_positive, default=8)
    training.add_argument("--gnn-rounds", type=_positive, default=1)
    training.add_argument("--rl-epochs", type=_positive, default=1)
    training.add_argument("--rl-episodes", type=_positive, default=2)
    training.add_argument("--rl-slot-choices", type=_positive, default=2)
    training.add_argument("--rl-inference-rollouts", type=_positive, default=1)
    training.set_defaults(run=train)
    combination = subcommands.add_parser("combine", help="save a ranking-to-GNN solver")
    combination.set_defaults(run=combine)
    comparison = subcommands.add_parser("compare", help="reload local models and benchmark")
    comparison.add_argument(
        "--mip-time-limit",
        type=_positive_seconds,
        metavar="SECONDS",
        help="also run MIP with the trained GNN allocation as its initial solution",
    )
    comparison.set_defaults(run=compare)
    args = parser.parse_args()
    args.run(args)


if __name__ == "__main__":
    main()
