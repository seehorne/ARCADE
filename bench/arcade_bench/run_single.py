"""Step 3: one agent solves one task; tokens, wall time, and test pass/fail go to a JSON file.

Usage: .venv/bin/python -m arcade_bench.run_single --task A [--deps oracle|none] [--model ...]
(run from bench/, or with bench/ on PYTHONPATH)
"""

import argparse
import json
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import RUNS_DIR
from .agent import DEFAULT_MODEL, build_agent
from .tasks import TaskSet, grade, prepare_workspace, remove_worktree, workspace_diff


def task_prompt(taskset: TaskSet, task_id: str, workdir: Path) -> str:
    return (
        f"{taskset.tasks[task_id].prompt}\n"
        f"The repository is checked out at {workdir} (every command already runs there).\n"
        f"Run the test suite with `python -m pytest -q tests`."
    )


def summarize_tokens(step_log: list[dict]) -> dict:
    keys = ["input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens"]
    tot = {k: sum(s[k] for s in step_log) for k in keys}
    tot["total_tokens"] = tot["input_tokens"] + tot["output_tokens"]
    return tot


def run_single(task_id: str, *, taskset_name: str = "tinydb_diamond", deps: str = "oracle",
               model_name: str = DEFAULT_MODEL, run_dir: Path | None = None, keep_workspace: bool = False,
               **agent_kwargs) -> dict:
    ts = TaskSet.load(taskset_name)
    run_id = f"{datetime.now():%Y%m%d-%H%M%S}-single-{task_id}-{uuid.uuid4().hex[:6]}"
    run_dir = (run_dir or RUNS_DIR / run_id).resolve()
    run_dir.mkdir(parents=True, exist_ok=True)

    workdir = prepare_workspace(ts, task_id, run_dir / "workspace", deps=deps)
    agent = build_agent(workdir, model_name=model_name, trajectory_path=run_dir / "trajectory.json", **agent_kwargs)

    t0 = time.time()
    error = None
    try:
        result = agent.run(task_prompt(ts, task_id, workdir))
    except Exception as e:  # keep going so we still grade and log
        result, error = {"exit_status": type(e).__name__}, repr(e)
    agent_wall = time.time() - t0

    diff = workspace_diff(workdir)
    (run_dir / "agent.patch").write_text(diff)
    test = grade(ts, task_id, workdir)

    record = {
        "run_id": run_id,
        "mode": "single",
        "taskset": ts.name,
        "task_id": task_id,
        "deps_mode": deps,
        "base_commit": ts.base_commit,
        "model": model_name,
        "started_at": datetime.fromtimestamp(t0, timezone.utc).isoformat(),
        "exit_status": result.get("exit_status", ""),
        "error": error,
        "n_steps": len(agent.step_log),
        "agent_wall_time_s": round(agent_wall, 3),
        "grade_wall_time_s": round(test["hidden"]["wall_time_s"] + test["regression"]["wall_time_s"], 3),
        "tokens": summarize_tokens(agent.step_log),
        "cost_usd": round(agent.cost, 6),
        "test": test,
        "pass": test["pass"],
        "diff_lines": diff.count("\n"),
        "files_changed": sorted({l[6:] for l in diff.splitlines() if l.startswith("+++ b/")}),
        "steps": agent.step_log,
        "artifacts": {"trajectory": "trajectory.json", "patch": "agent.patch"},
    }
    (run_dir / "result.json").write_text(json.dumps(record, indent=2))
    if not keep_workspace:
        remove_worktree(workdir)
    return record | {"run_dir": str(run_dir)}


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--task", required=True)
    p.add_argument("--taskset", default="tinydb_diamond")
    p.add_argument("--deps", default="oracle", choices=["oracle", "none"])
    p.add_argument("--model", default=DEFAULT_MODEL)
    p.add_argument("--step-limit", type=int, default=50)
    p.add_argument("--cost-limit", type=float, default=3.0)
    p.add_argument("--keep-workspace", action="store_true")
    a = p.parse_args()
    rec = run_single(a.task, taskset_name=a.taskset, deps=a.deps, model_name=a.model,
                     keep_workspace=a.keep_workspace, step_limit=a.step_limit, cost_limit=a.cost_limit)
    t = rec["tokens"]
    print(f"[{rec['task_id']}] pass={rec['pass']} exit={rec['exit_status']} steps={rec['n_steps']} "
          f"wall={rec['agent_wall_time_s']}s tokens in/out={t['input_tokens']}/{t['output_tokens']} "
          f"cost=${rec['cost_usd']}\n-> {rec['run_dir']}/result.json")


if __name__ == "__main__":
    main()
