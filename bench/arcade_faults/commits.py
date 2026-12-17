"""When each task's code first passed anywhere in a commit-mode system's repo (CAID).

The probes test CAID's integration branch only, and CAID merges late: in the Sonnet control, C and D
reached `openhands` together at the very end, so the integration view cannot tell finished work from
trailing rounds. The engineers' branches can. This reads the repo CAID saves at the end
(`system_run/final_repo/tinydb.tar.gz`), runs each task's hidden test on every commit made after the
base commit, in commit-time order, and reports when each task first passed.

A task counts from the first passing commit made *after* the last time the integration probes saw it
fail once it had passed (so a fault that breaks A on the integration branch is not "done" until a
later commit fixes it). Commit times come from the container's clock.

Stdlib only.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path

from . import TASKS_DIR


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout


def _hidden_tests(taskset: str) -> tuple[str, dict[str, Path]]:
    dag = json.loads((TASKS_DIR / taskset / "dag.json").read_text())
    return dag["base_commit"], {tid: TASKS_DIR / taskset / t["dir"] / "test_task.py" for tid, t in dag["tasks"].items()}


def _passes(tree: Path, tid: str, test: Path, python: str) -> bool:
    dst = tree / "tests" / f"test_task_{tid}.py"
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(test, dst)
    env = os.environ | {"PYTHONPATH": str(tree), "PYTHONDONTWRITEBYTECODE": "1"}
    try:
        p = subprocess.run([python, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-o", "addopts=",
                            str(dst.relative_to(tree))], cwd=tree, env=env, capture_output=True, timeout=120)
        return p.returncode == 0
    except subprocess.TimeoutExpired:
        return False
    finally:
        dst.unlink(missing_ok=True)


def reopened_after(timeline: list[dict], tasks: list[str]) -> dict[str, float]:
    """Per task, the last probe time at which it failed after having passed (0 if never)."""
    out, seen = {t: 0.0 for t in tasks}, set()
    for obs in sorted(timeline, key=lambda o: o["t"]):
        for t in tasks:
            ok = obs["tests"].get(t)
            if ok:
                seen.add(t)
            elif t in seen and ok is False:
                out[t] = obs["t"]
    return out


def task_pass_times(system_run: Path, timeline: list[dict], python: str,
                    taskset: str = "tinydb_diamond") -> dict:
    """{"task_pass_t": {task: epoch | None}, "cutoff_t": epoch | None, "commits_tested": n, ...}."""
    archive = Path(system_run) / "final_repo" / "tinydb.tar.gz"
    if not archive.is_file():
        return {"error": f"no saved repo at {archive}"}
    base, tests = _hidden_tests(taskset)
    tasks = sorted(tests)
    after = reopened_after(timeline, tasks)
    with tempfile.TemporaryDirectory() as tmp:
        with tarfile.open(archive) as tar:
            tar.extractall(tmp, filter="data")
        repo = next((p.parent for p in Path(tmp).rglob(".git") if p.is_dir()), None)
        if repo is None:
            return {"error": "saved repo has no .git"}
        # Local branches only: the clone also carries upstream release branches and tags.
        log = _git(repo, "log", "--branches", f"^{base}", "--format=%H %ct")
        commits = sorted(((int(t), h) for h, t in (l.split() for l in log.splitlines() if l.strip())))
        passed: dict[str, float] = {}
        tested = 0
        for t, sha in commits:
            pending = [tid for tid in tasks if tid not in passed and t > after[tid]]
            if not pending:
                continue
            tree = Path(tmp) / "tree"
            shutil.rmtree(tree, ignore_errors=True)
            tree.mkdir()
            raw = subprocess.run(["git", "-C", str(repo), "archive", sha], capture_output=True, check=True).stdout
            with tarfile.open(fileobj=io.BytesIO(raw)) as tar:
                tar.extractall(tree, filter="data")
            tested += 1
            for tid in pending:
                if _passes(tree, tid, tests[tid], python):
                    passed[tid] = float(t)
    times = {tid: passed.get(tid) for tid in tasks}
    return {"task_pass_t": times, "reopened_after_t": after, "commits": len(commits), "commits_tested": tested,
            "cutoff_t": None if any(v is None for v in times.values()) else max(times.values()),
            "source": "first passing commit per task on any branch of the saved repo (container clock)"}
