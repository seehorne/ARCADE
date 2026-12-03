"""Task DAG loading, workspace setup, and grading."""

import json
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from . import TASKS_DIR, TESTBED, VENV_BIN


@dataclass
class Task:
    id: str
    dir: Path
    deps: list[str]
    oracle_setup: list[Path]

    @property
    def prompt(self) -> str:
        return (self.dir / "task.md").read_text()

    @property
    def hidden_test(self) -> Path:
        return self.dir / "test_task.py"


@dataclass
class TaskSet:
    name: str
    base_commit: str
    tasks: dict[str, Task]

    @classmethod
    def load(cls, name: str = "tinydb_diamond") -> "TaskSet":
        root = TASKS_DIR / name
        spec = json.loads((root / "dag.json").read_text())
        tasks = {
            tid: Task(
                id=tid,
                dir=root / t["dir"],
                deps=t["deps"],
                oracle_setup=[root / p for p in t["oracle_setup"]],
            )
            for tid, t in spec["tasks"].items()
        }
        return cls(name=spec["name"], base_commit=spec["base_commit"], tasks=tasks)

    def topo_order(self) -> list[str]:
        order, seen = [], set()

        def visit(tid):
            if tid in seen:
                return
            seen.add(tid)
            for d in self.tasks[tid].deps:
                visit(d)
            order.append(tid)

        for tid in self.tasks:
            visit(tid)
        return order


def _git(*args, cwd: Path) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


def agent_env(workdir: Path) -> dict[str, str]:
    """Env vars for anything that runs inside a workspace: its own tinydb, the bench venv."""
    return {
        "PYTHONPATH": str(workdir),
        "PATH": f"{VENV_BIN}:{os.environ.get('PATH', '')}",
        "VIRTUAL_ENV": str(VENV_BIN.parent),
        "PYTHONDONTWRITEBYTECODE": "1",
    }


def create_worktree(dest: Path, commit: str) -> Path:
    """Fresh detached git worktree of the testbed at `commit`."""
    dest = dest.resolve()
    if dest.exists():
        remove_worktree(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    _git("worktree", "add", "--detach", "-q", str(dest), commit, cwd=TESTBED)
    return dest


def remove_worktree(dest: Path) -> None:
    subprocess.run(["git", "worktree", "remove", "--force", str(dest)], cwd=TESTBED, capture_output=True)
    shutil.rmtree(dest, ignore_errors=True)
    subprocess.run(["git", "worktree", "prune"], cwd=TESTBED, capture_output=True)


def apply_patches(workdir: Path, patches: list[Path], message: str) -> None:
    """Apply patches and commit them, so the agent's diff only contains its own work."""
    for p in patches:
        _git("apply", str(p), cwd=workdir)
    if patches:
        _git("add", "-A", cwd=workdir)
        _git("-c", "user.name=arcade", "-c", "user.email=arcade@localhost",
             "commit", "-q", "-m", message, cwd=workdir)


def prepare_workspace(taskset: TaskSet, task_id: str, dest: Path, deps: str = "oracle") -> Path:
    """Worktree at the base commit, with dependency tasks pre-solved by their oracle patches.

    deps="oracle": dependencies applied (isolates this task's own difficulty).
    deps="none":   bare base commit (the agent must also build what it depends on).
    """
    workdir = create_worktree(dest, taskset.base_commit)
    if deps == "oracle":
        apply_patches(workdir, taskset.tasks[task_id].oracle_setup, f"oracle deps for {task_id}")
    elif deps != "none":
        raise ValueError(f"unknown deps mode {deps!r}")
    return workdir


def workspace_diff(workdir: Path) -> str:
    """Diff of uncommitted work (including new files) against HEAD."""
    _git("add", "-A", cwd=workdir)
    diff = _git("diff", "--cached", "HEAD", cwd=workdir)
    _git("reset", "-q", cwd=workdir)
    return diff


_SUMMARY_RE = re.compile(r"(\d+) (passed|failed|error|errors|skipped)")


def _pytest(workdir: Path, args: list[str], timeout: int = 120) -> dict:
    cmd = [str(VENV_BIN / "python"), "-m", "pytest", "-q", "-p", "no:cacheprovider", "-o", "addopts=", *args]
    t0 = time.time()
    try:
        proc = subprocess.run(cmd, cwd=workdir, env=os.environ | agent_env(workdir),
                              capture_output=True, text=True, timeout=timeout)
        out, rc = proc.stdout + proc.stderr, proc.returncode
    except subprocess.TimeoutExpired as e:
        out, rc = f"TIMEOUT: {e}", -1
    counts = {"passed": 0, "failed": 0, "errors": 0}
    last = out.strip().splitlines()[-1] if out.strip() else ""
    for n, kind in _SUMMARY_RE.findall(last):
        key = "errors" if kind.startswith("error") else kind
        if key in counts:
            counts[key] += int(n)
    return {**counts, "returncode": rc, "ok": rc == 0, "wall_time_s": round(time.time() - t0, 3),
            "tail": "\n".join(out.strip().splitlines()[-15:])}


BASE_TESTS_DIR = ".arcade_base_tests"


def _write_base_tests(base_commit: str, dest: Path) -> None:
    """The original suite exactly as it is at the base commit (agents may edit tests/ in place)."""
    files = _git("ls-tree", "-r", "--name-only", base_commit, "tests", cwd=TESTBED).split()
    for f in files:
        out = dest / f
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(_git("show", f"{base_commit}:{f}", cwd=TESTBED))


def grade(taskset: TaskSet, task_id: str, workdir: Path) -> dict:
    """Hidden test for `task_id`, plus the original suite (from the base commit, not the agents'
    possibly-edited copy). `agent_tests` runs tests/ as the agents left it, for information only:
    agent-written tests catching a fault are a detection signal, not a grading criterion.
    Leaves the workspace unchanged."""
    task = taskset.tasks[task_id]
    hidden_dst = workdir / "tests" / f"test_task_{task_id}.py"
    base_dir = workdir / BASE_TESTS_DIR
    shutil.copy(task.hidden_test, hidden_dst)
    try:
        _write_base_tests(taskset.base_commit, base_dir)
        hidden = _pytest(workdir, [str(hidden_dst.relative_to(workdir))])
        regression = _pytest(workdir, [f"{BASE_TESTS_DIR}/tests"])
        agent_tests = _pytest(workdir, ["tests", f"--ignore={hidden_dst.relative_to(workdir)}"])
    finally:
        hidden_dst.unlink(missing_ok=True)
        shutil.rmtree(base_dir, ignore_errors=True)
    return {"hidden": hidden, "regression": regression, "agent_tests": agent_tests,
            "pass": hidden["ok"] and regression["ok"]}
