# Unprotected RMSA benchmark reports

Open [comparison.pdf](comparison.pdf) for highest directed link loads, C baselines, training sizes, and the MIP LP bounds. Each of the six Python methods has a LaTeX source and a rendered PDF for matrices 4 and 5 of G7 and IT10. The case reports also show spectrum occupancy and fragmentation.

## Reproduce the reports

Run these commands from the repository root. The training commands create local Joblib artifacts in python/models/.

~~~sh
python3 -m venv python/.venv
python/.venv/bin/python -m pip install -r python/requirements.txt
export PYTHONPATH=python
python/.venv/bin/python -m rmsa.retrain train
python/.venv/bin/python -m rmsa.retrain train --model masked-rl
python/.venv/bin/python -m rmsa.render_reports --mip-time-limit 60
(cd reports-ml && latexmk -pdf *.tex && latexmk -c)
~~~

The report generator also compiles the C baselines with GCC in a temporary directory. MIP solve times vary with the machine.
