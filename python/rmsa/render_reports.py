"""Generate LaTeX benchmark reports for the four held-out unprotected RMSA cases."""

import argparse
import json
import re
from collections import Counter
from itertools import groupby
from math import log
from pathlib import Path
from statistics import fmean

import joblib

from .bayesian import BayesianRMSASolver
from .experiment_data import bundled_problems
from .hybrid import RankingGNNSolver
from .masked_rl import MaskedRLRMSASolver
from .mip import MIPConfig, MIPResult, MIPRMSASolver
from .retrain import ROOT, TEST_INDICES, TRAIN_INDICES, _c_peaks, _load_models, _positive_seconds
from .utils.paths import path_length_km, path_links
from .utils.problem import Link, Problem
from .utils.solution import Solution, evaluate_solution

PREAMBLE = r"""
\documentclass[10pt]{article}
\usepackage[T1]{fontenc}
\usepackage{lmodern,mathtools,booktabs,adjustbox}
\usepackage[left=1.5cm,right=2cm,top=1.5cm,bottom=2cm]{geometry}
\usepackage{tikz,pgfplots}
\pgfplotsset{compat=1.18}
\usetikzlibrary{arrows.meta}
\definecolor{working}{RGB}{66,133,244}
\definecolor{guard}{RGB}{150,150,150}
\definecolor{scalelow}{RGB}{46,204,113}
\definecolor{scalemid}{RGB}{241,196,15}
\definecolor{scalehigh}{RGB}{231,76,60}
\setlength\parindent{0pt}
\tikzset{
  netnode/.style={circle,draw,thick,fill=gray!10,minimum size=7mm,inner sep=1pt},
  linklabel/.style={font=\scriptsize,inner sep=1pt,fill=white,fill opacity=.9,text opacity=1}
}
"""
COST = {"SC-DP-QPSK": 1.5, "SC-DP-16QAM": 2.0, "DP-16QAM": 3.7}
METHODS = {
    "BAYESIAN": "Bayesian optimization",
    "RANKING": "Supervised path ranking",
    "GNN": "GNN repair",
    "RANKING-GNN": "Ranking and GNN repair",
    "MASKED-RL": "Masked reinforcement learning",
    "MIP-CG": "MIP with column generation",
}


def _document(title, sections):
    return "\n".join((
        PREAMBLE, rf"\title{{{title}}}", r"\date{}\author{}",
        r"\begin{document}\maketitle", *sections, r"\end{document}", "",
    ))


def _section(title, body):
    return rf"\section*{{{title}}}" + "\n" + body


def _table(rows, columns="lr", headers=()):
    lines = [r"\begin{center}", rf"\begin{{tabular}}{{{columns}}}\toprule"]
    if headers:
        lines.extend((" & ".join(headers) + r" \\", r"\midrule"))
    for row in rows:
        lines.append(" & ".join(map(str, row)) + r" \\")
    lines.extend((r"\bottomrule\end{tabular}", r"\end{center}"))
    return "\n".join(lines)


def _coordinates():
    source = (ROOT / "problem.c").read_text()
    layouts = {}
    for case, name in (("G7", "german"), ("IT10", "italian")):
        declaration = re.search(rf"{name}_coordinates\[[^]]+\]\s*=\s*([^;]+)", source)
        if declaration is None:
            raise ValueError(f"Missing topology coordinates for {case}")
        layouts[case] = {
            node: (float(x), float(y))
            for node, (x, y) in enumerate(
                re.findall(r"\.x\s*=\s*([\d.]+),\s*\.y\s*=\s*([\d.]+)", declaration[1]), 1
            )
        }
    return layouts


def _graph(layout, values, directed=False, legend=""):
    scale_x, scale_y = (2.65, 1.85) if directed else (2, 1.7)
    lines = [
        r"\begin{center}\begin{adjustbox}{max width=\linewidth}",
        r"\begin{tikzpicture}[>={Stealth[length=2mm]}]",
    ]
    for node, (x, y) in layout.items():
        lines.append(rf"\node[netnode] (S{node}) at ({x * scale_x:.3f},{y * scale_y:.3f}) {{{node}}};")
    maximum = max(values.values(), default=0)
    for (source, target), value in sorted(values.items()):
        if not directed and source > target and (target, source) in values:
            continue
        label = f"{value:.3f}" if isinstance(value, float) else str(value)
        if legend:
            ratio = value / maximum if maximum else 0
            color = (
                f"scalemid!{200 * ratio:.1f}!scalelow" if ratio <= .5
                else f"scalehigh!{200 * ratio - 100:.1f}!scalemid"
            )
        else:
            color = "black"
        style = f"line width=1.3pt,draw={color},->" if directed else "thick"
        curve = "[bend left=14]" if directed else ""
        placement = ",auto" if directed else ""
        lines.append(
            rf"\draw[{style}] (S{source}) to{curve} node[linklabel{placement}] {{{label}}} (S{target});"
        )
    lines.append(r"\end{tikzpicture}\end{adjustbox}\end{center}")
    if legend:
        upper = f"{maximum:.3f}" if isinstance(maximum, float) else str(maximum)
        lines.extend((
            r"\begin{center}\begin{tikzpicture}",
            r"\shade[left color=scalelow,right color=scalemid] (0,0) rectangle (3,.3);",
            r"\shade[left color=scalemid,right color=scalehigh] (3,0) rectangle (6,.3);",
            r"\draw[gray] (0,0) rectangle (6,.3);",
            r"\node[below,font=\scriptsize] at (0,0) {0};",
            rf"\node[below,font=\scriptsize] at (6,0) {{{upper}}};",
            rf"\node[left,font=\small] at (0,.15) {{{legend}}};",
            r"\end{tikzpicture}\end{center}",
        ))
    return "\n".join(lines)


def _histogram(values, step, x_label, y_label, scale=1):
    bins = Counter(int(value * scale) // step for value in values)
    labels = [
        f"{bucket * step / scale:g}-{(bucket + 1) * step / scale:g}"
        for bucket in range(max(bins, default=0) + 1)
    ]
    coordinates = " ".join(f"({bucket},{bins[bucket]})" for bucket in range(len(labels)))
    bar_width = min(22, 400 / len(labels) * .75)
    return "\n".join((
        r"\begin{center}\begin{tikzpicture}",
        r"\begin{axis}[ybar,width=.98\linewidth,height=6.3cm,ymin=0,"
        r"ymajorgrids,grid style={gray!25},axis lines*=left,"
        r"enlarge x limits={abs=.65},xtick=data,major x tick style={draw=none},"
        r"x tick label style={rotate=90,font=\scriptsize},",
        rf"bar width={bar_width:.2f}pt,ylabel={{{y_label}}},xlabel={{{x_label}}},"
        rf"xticklabels={{{','.join(labels)}}}]",
        rf"\addplot[fill=working,draw=none] coordinates {{{coordinates}}};",
        r"\end{axis}\end{tikzpicture}\end{center}",
    ))


def _spectrum(blocks, grid, guard_slots):
    lines = [
        r"\begin{center}\begin{adjustbox}{max width=\linewidth}",
        rf"\begin{{tikzpicture}}[x={16.5 / grid:.6f}cm,y=-.32cm]",
        r"\fill[gray!8] (0,0) rectangle " + f"({grid},{len(blocks)});",
    ]
    for row, ((source, target), ranges) in enumerate(sorted(blocks.items())):
        for start, end in ranges:
            for color, left, right in (("working", start, end), ("guard", end, end + guard_slots)):
                lines.append(rf"\fill[{color}] ({left},{row}) rectangle ({right},{row + 1});")
        lines.append(rf"\node[left,font=\scriptsize] at (0,{row + .5}) {{{source}\(\to\){target}}};")
    for slot in sorted({*range(0, grid, 40), grid}):
        lines.append(rf"\draw[gray!40] ({slot},0) -- ({slot},{len(blocks)});")
        lines.append(rf"\node[below,font=\scriptsize] at ({slot},{len(blocks)}) {{{slot}}};")
    lines.extend((
        rf"\draw[gray] (0,0) rectangle ({grid},{len(blocks)});",
        r"\end{tikzpicture}\end{adjustbox}\par\medskip",
        r"\textcolor{working}{\rule{1em}{.65em}} Working \quad"
        r"\textcolor{guard}{\rule{1em}{.65em}} Guard band \quad (FSU offsets)",
        r"\end{center}",
    ))
    return "\n".join(lines)


def _entropies(blocks, grid):
    utilization = {}
    shannon = {}
    for link, ranges in blocks.items():
        payload = {slot for start, end in ranges for slot in range(start, end)}
        runs = [(used, sum(1 for _ in run)) for used, run in groupby(
            slot in payload for slot in range(grid)
        )]
        utilization[link] = (len(runs) - 1) / max(1, grid - 1)
        shannon[link] = -sum(width / grid * log(width / grid) for used, width in runs if used) or 0.0
    return utilization, shannon


def _mip_rows(result: MIPResult):
    bound = result.lp_lower_bound_gbps
    return [
        ("Candidate-path LP lower bound", f"{bound:.3f} Gb/s" if bound is not None else "Unavailable"),
        ("Pricing converged", "Yes" if result.pricing_converged else "No"),
        ("Generated columns", result.columns),
        ("Pricing rounds", result.pricing_rounds),
        ("Termination", result.status.replace("_", " ")),
        ("Solve time", f"{result.elapsed_seconds:.2f} s"),
    ]


def _case_report(case: str, method: str, problem: Problem, solution: Solution, layout,
                 result: MIPResult | None = None):
    evaluation = evaluate_solution(problem, solution)
    counts = Counter(name for assignment in solution.assignments for name in assignment.transponders)
    widths = {modulation.name: modulation.payload_slots for modulation in problem.modulations}
    blocks: dict[Link, list[tuple[int, int]]] = {link: [] for link in problem.link_lengths_km}
    highest = payload_slots = 0
    distances = []
    for assignment in solution.assignments:
        width = sum(widths[name] for name in assignment.transponders)
        end = assignment.start_slot + width
        highest = max(highest, end + problem.guard_slots)
        payload_slots += width
        distances.append(path_length_km(problem, assignment.path))
        for link in path_links(assignment.path):
            blocks[link].append((assignment.start_slot, end))

    rows = [
        ("Highest link load", f"{evaluation.peak_link_load_gbps} Gb/s"),
        ("Demands served", f"{len(solution.assignments)} / {len(problem.demands)}"),
        ("Highest used FSU", f"{highest} / {problem.slots_per_link}"),
        ("Total payload FSUs across demands", payload_slots),
        ("Transponder cost", f"{sum(COST[name] * count for name, count in counts.items()):.1f}"),
        *((f"{name} transponders", counts[name]) for name in widths),
    ]
    if result is not None:
        rows.extend(_mip_rows(result))

    loads = evaluation.link_loads_gbps
    utilization, shannon = _entropies(blocks, problem.slots_per_link)
    sections = [
        _section("Topology", _graph(layout, problem.link_lengths_km)),
        _section("Performance Parameters", _table(rows)), r"\clearpage",
        _section("Link Load Map", _graph(layout, loads, directed=True, legend="Load (Gb/s)")),
        _section("Link Load Distribution", _histogram(loads.values(), 50, "Link load (Gb/s)", "Links")),
        r"\clearpage",
        _section("Spectrum Occupancy", _spectrum(blocks, problem.slots_per_link, problem.guard_slots)),
        r"\clearpage",
        _section("Path Length Distribution", _histogram(distances, 200, "Path length (km)", "Demands")),
    ]
    for title, values, step in (("Utilization Entropy", utilization, 1), ("Shannon Entropy", shannon, 5)):
        sections.extend((
            r"\clearpage", _section(title, _graph(layout, values, directed=True)),
            _histogram(values.values(), step, "Entropy", "Links", scale=100),
        ))
    title = f"{case} - No Protection - {METHODS[method]}"
    return _document(title, sections), evaluation.peak_link_load_gbps


def _summary(scores, diagnostics, time_limit, training):
    rows = []
    for label in next(iter(scores.values())):
        values = [row[label] for row in scores.values()]
        rows.append((label, *values, f"{fmean(values):.2f}"))
    bounds = []
    for case, result in diagnostics.items():
        bound = result.lp_lower_bound_gbps
        bounds.append((case, f"{bound:.3f}" if bound is not None else "Unavailable",
                       scores[case][METHODS["MIP-CG"]], result.columns,
                       result.pricing_rounds, f"{result.elapsed_seconds:.2f}"))
    return _document("Maximal Link Load Minimization - No Protection", [
        _section("Test Matrices", "Matrices 4 and 5 from G7 and IT10 use the traffic and link lengths "
                 "compiled into the C executable. Every reported Python allocation serves all demands."),
        _section("Performance Parameters", "Highest directed link load in Gb/s.\n"
                 + _table(rows, "lrrrrr", ("Method", *scores, "Mean"))),
        _section("MIP with Column Generation",
                 f"The time limit was {time_limit:g} seconds per matrix. The synthetic GNN supplied the "
                 "initial feasible solution. The LP relaxes the demand placement variables over the "
                 "candidate routes and slot starts. The integer master uses the generated columns.\n"
                 + _table(bounds, "lrrrrr", ("Matrix", "LP (Gb/s)", "MIP (Gb/s)",
                                            "Columns", "Rounds", "Seconds"))
                 + "\nThe LP bound applies to the configured candidate paths. "
                 "The individual MIP reports record the pricing and termination status."),
        _section("Training", "Bayesian optimization tuned the greedy solver on matrices 1--3 "
                 "of each topology. The supervised ranking, GNN and masked RL runs used "
                 "the locally trained models. Ranking and GNN repair applied those two models "
                 "in sequence without additional training.\n" + _table(training, "lrr",
                 ("Model", "Synthetic matrices", "Seed"))),
    ])


def render(model_dir: Path, output_dir: Path, time_limit: float):
    prior_training = bundled_problems(ROOT, TRAIN_INDICES)
    problems = bundled_problems(ROOT, TEST_INDICES)
    layout = _coordinates()
    ranking, gnn = _load_models(model_dir)
    masked_rl = joblib.load(model_dir / "masked_rl.joblib")
    if not isinstance(masked_rl, MaskedRLRMSASolver):
        raise TypeError("The local masked RL artifact must contain a masked RL solver")
    solvers = {
        "BAYESIAN": BayesianRMSASolver.fit(prior_training.values()),
        "RANKING": ranking,
        "GNN": gnn,
        "RANKING-GNN": RankingGNNSolver(ranking, gnn),
        "MASKED-RL": masked_rl,
    }
    mip = MIPRMSASolver(config=MIPConfig(time_limit_seconds=time_limit), initial_solver=gnn)
    c_scores = _c_peaks(problems)
    output_dir.mkdir(parents=True, exist_ok=True)
    diagnostics = {}
    scores = {}
    for case, problem in problems.items():
        baseline = c_scores[case]
        scores[case] = {
            "C shortest path": baseline["C benchmark ASC"],
            "C no protection (best order)": min(baseline["C nop ASC"], baseline["C nop DESC"]),
        }
        result = mip.solve_with_diagnostics(problem)
        diagnostics[case] = result
        allocations = {method: solver.solve(problem) for method, solver in solvers.items()}
        allocations["MIP-CG"] = result.solution
        for method, solution in allocations.items():
            if solution is None:
                raise RuntimeError(f"{method} returned no feasible solution for {case}")
            report, peak = _case_report(
                case, method, problem, solution, layout[case.split("-")[0]],
                result if method == "MIP-CG" else None,
            )
            scores[case][METHODS[method]] = peak
            (output_dir / f"{case.replace('-', '_')}-{method}.tex").write_text(report)
        print(f"Generated {case}: {scores[case]}", flush=True)

    training = []
    for method, artifact in (("RANKING", "ranking"), ("GNN", "gnn"), ("MASKED-RL", "masked_rl")):
        metadata = json.loads((model_dir / f"{artifact}.json").read_text())
        training.append((METHODS[method], metadata["training_problems"], metadata["seed"]))
    (output_dir / "comparison.tex").write_text(_summary(scores, diagnostics, time_limit, training))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-dir", type=Path, default=ROOT / "python" / "models")
    parser.add_argument("--output-dir", type=Path, default=ROOT / "reports-ml")
    parser.add_argument("--mip-time-limit", type=_positive_seconds, default=60.0)
    args = parser.parse_args()
    render(args.model_dir, args.output_dir, args.mip_time_limit)


if __name__ == "__main__":
    main()
