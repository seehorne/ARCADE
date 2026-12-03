"""Controlled fault injection for ARCADE, STORM, and CAID on the same task DAG.

Stdlib only and free of import side effects: STORM and CAID import this package from
their own virtualenvs. See bench/README.md, "Fault injection".
"""

from pathlib import Path

BENCH = Path(__file__).resolve().parents[1]
TASKS_DIR = BENCH / "tasks"
RUNS_DIR = BENCH / "runs" / "faults"
