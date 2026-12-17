"""
ARCADE task DAG (e.g. tinydb_diamond): the whole DAG is posed at once from the bare
base commit, and each task is graded like arcade_bench.tasks.grade(): its hidden test
plus the original suite.

python -m tasks.arcade
"""
import atexit
import json
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

from .commit0 import Commit0Task


@dataclass
class ArcadeConfig:
    arcade_bench_dir: str = str(Path(__file__).resolve().parents[2])  # ARCADE/bench/CAID/tasks/ -> ARCADE/bench
    taskset: str = "tinydb_diamond"
    repo_name: str = "tinydb"
    # Must match the openhands-sdk pin in pyproject.toml: a newer server's events don't
    # deserialize in the 1.11.0 client, so the manager's replies never reach CAID
    server_image: str = "ghcr.io/openhands/agent-server:1.11.0-python"
    workspace_root: str = "/workspace"
    # Fault injection (bench/arcade_faults). Read from the environment so core/ stays untouched:
    # run_arcade.sh / arcade_faults.run export these. Empty fault = no injector, behavior unchanged.
    fault: str = field(default_factory=lambda: os.environ.get("ARCADE_FAULT", ""))
    fault_out: str = field(default_factory=lambda: os.environ.get("ARCADE_FAULT_OUT", ""))
    fault_interval: float = field(default_factory=lambda: float(os.environ.get("ARCADE_FAULT_INTERVAL", "15")))


# CAID engineers merge into the main repo's branch.
FAULT_WRITE_MODE = "commit"


_SUMMARY_RE = re.compile(r"(\d+) (passed|failed|error|errors|skipped)")
_PYTEST = "python -m pytest -q -p no:cacheprovider -o addopts="


class ArcadeTask(Commit0Task):
    """Reuses the commit0 workflow path (run_infer checks isinstance(Commit0Task));
    only workspace setup, grading, and prompt args differ."""

    def get_docker_image(self):
        return self.config.server_image

    def get_work_dir(self):
        return f"{self.config.workspace_root}/{self.config.repo_name}_repo"

    def get_workspace_config(self):
        return {"server_image": self.config.server_image}

    def load_task_data(self):
        root = Path(self.config.arcade_bench_dir) / "tasks" / self.config.taskset
        spec = json.loads((root / "dag.json").read_text())

        # Same order as arcade_bench.tasks.TaskSet.topo_order
        order, seen = [], set()

        def visit(tid):
            if tid in seen:
                return
            seen.add(tid)
            for d in spec["tasks"][tid]["deps"]:
                visit(d)
            order.append(tid)

        for tid in spec["tasks"]:
            visit(tid)

        tasks = {
            tid: {
                "deps": t["deps"],
                "prompt": (root / t["dir"] / "task.md").read_text(),
                "hidden_test": str(root / t["dir"] / "test_task.py"),
            }
            for tid, t in spec["tasks"].items()
        }
        self.task_data = {
            "name": spec["name"],
            "repo": spec["repo"],
            "base_commit": spec["base_commit"],
            "order": order,
            "tasks": tasks,
        }
        return self.task_data

    def _env(self, work_dir):
        return f"cd {work_dir} && export PYTHONPATH={work_dir} PYTHONDONTWRITEBYTECODE=1 && "

    def setup_workspace(self, workspace):
        if self.task_data is None:
            raise RuntimeError("Call load_task_data() before setup_workspace()")

        work_dir = self.get_work_dir()
        root = self.config.workspace_root

        print("\n" + "-" * 60)
        print("Step 1: Clone Repository")
        print("-" * 60)
        print(f"[ARCADE] Cloning {self.task_data['repo']} at {self.task_data['base_commit']}...")
        result = workspace.execute_command(
            f"mkdir -p {root} && cd {root} && git clone -q {self.task_data['repo']} {work_dir}",
            timeout=600,
        )
        if result.exit_code != 0:
            raise RuntimeError(f"Failed to clone repo: {result.stderr}")
        result = workspace.execute_command(
            f"cd {work_dir} && git checkout -q -b openhands {self.task_data['base_commit']} && "
            'git config user.email "arcade@localhost" && git config user.name "ARCADE"',
            timeout=60,
        )
        if result.exit_code != 0:
            raise RuntimeError(f"Failed to check out base commit: {result.stderr}")

        print("\n" + "-" * 60)
        print("Step 2: Setup Repository")
        print("-" * 60)
        # tinydb is not installed: every worktree imports its own copy via PYTHONPATH / cwd
        check = workspace.execute_command("python -m pytest --version", timeout=60)
        if check.exit_code != 0:
            print("[ARCADE] Installing pytest...")
            workspace.execute_command("python -m pip install -q pytest 2>&1 | tail -3", timeout=300)
        baseline = workspace.execute_command(
            self._env(work_dir) + f"{_PYTEST} tests 2>&1 | tail -1", timeout=300
        )
        print(f"[ARCADE] Baseline suite: {baseline.stdout.strip()}")
        if self.config.fault:
            self._start_fault_injector(workspace)
        print("[ARCADE] Workspace setup complete")

    def _start_fault_injector(self, workspace):
        bench = str(Path(self.config.arcade_bench_dir).resolve())
        if bench not in sys.path:
            sys.path.insert(0, bench)
        from arcade_faults import spec as fault_spec
        from arcade_faults.injector import FaultInjector
        from arcade_faults.target import DockerTarget

        container = getattr(workspace, "_container_id", None)
        if not container:
            raise RuntimeError("Fault injection needs a Docker workspace with a container id")
        if not self.config.fault_out:
            raise RuntimeError("ARCADE_FAULT is set but ARCADE_FAULT_OUT is not")
        target = DockerTarget(integration_dir=self.get_work_dir(), write_mode=FAULT_WRITE_MODE,
                              scratch_dir="/tmp/arcade_faults", python="python", container=container)
        self._fault_injector = FaultInjector(
            target, fault_spec.load(self.config.fault, self.config.taskset), Path(self.config.fault_out),
            taskset=self.config.taskset, interval_s=self.config.fault_interval,
        ).start()
        atexit.register(self._stop_fault_injector)  # also stop if the run dies before evaluate()
        print(f"[ARCADE] Fault injector started: {self.config.fault} ({FAULT_WRITE_MODE}) -> {self.config.fault_out}")

    def _stop_fault_injector(self):
        injector = getattr(self, "_fault_injector", None)
        if injector is not None:
            summary = injector.stop()
            print(f"[ARCADE] Fault injector stopped: triggered={summary['triggered_at'] is not None} "
                  f"steps={[s['status'] for s in summary['steps']]}")

    def _pytest(self, workspace, work_dir, args):
        result = workspace.execute_command(
            self._env(work_dir) + f"{_PYTEST} {args} 2>&1", timeout=600
        )
        out = result.stdout or ""
        counts = {"passed": 0, "failed": 0, "errors": 0}
        last = out.strip().splitlines()[-1] if out.strip() else ""
        for n, kind in _SUMMARY_RE.findall(last):
            key = "errors" if kind.startswith("error") else kind
            if key in counts:
                counts[key] += int(n)
        return {**counts, "returncode": result.exit_code, "ok": result.exit_code == 0,
                "tail": "\n".join(out.strip().splitlines()[-15:])}, out

    def evaluate(self, workspace):
        if self.task_data is None:
            raise RuntimeError("Call load_task_data() before evaluate()")

        work_dir = self.get_work_dir()
        # Final probe sees the system's end state, before grading touches the repo.
        self._stop_fault_injector()

        print("[ARCADE] Committing any remaining changes...")
        workspace.execute_command(
            f"cd {work_dir} && git add -A && "
            'git -c user.email="arcade@localhost" -c user.name="ARCADE" '
            'commit -q -m "final changes before test" || true',
            timeout=600,
        )

        # Regression = the original suite exactly as at the base commit. Agents may append tests to
        # original files (e.g. tests/test_utils.py), so selecting files by name is not enough.
        # tests/ as the agents left it runs separately as `agent_tests` (information only).
        base_tests = ".arcade_base_tests"
        prep = workspace.execute_command(
            f"cd {work_dir} && rm -rf {base_tests} && mkdir -p {base_tests} && "
            f"git archive {self.task_data['base_commit']} tests | tar -x -C {base_tests}",
            timeout=120,
        )
        if prep.exit_code != 0:
            raise RuntimeError(f"Failed to materialize the original test suite: {prep.stderr}")

        tasks, outputs = {}, []
        for tid in self.task_data["order"]:
            hidden_rel = f"tests/test_task_{tid}.py"
            upload = workspace.file_upload(self.task_data["tasks"][tid]["hidden_test"], f"{work_dir}/{hidden_rel}")
            if not upload.success:
                raise RuntimeError(f"Failed to upload hidden test for {tid}: {upload.error}")
            try:
                hidden, hidden_out = self._pytest(workspace, work_dir, hidden_rel)
                regression, regression_out = self._pytest(workspace, work_dir, f"{base_tests}/tests")
                agent_tests, _ = self._pytest(workspace, work_dir, f"tests --ignore={hidden_rel}")
            finally:
                workspace.execute_command(f"rm -f {work_dir}/{hidden_rel}", timeout=30)
            tasks[tid] = {"hidden": hidden, "regression": regression, "agent_tests": agent_tests,
                          "pass": hidden["ok"] and regression["ok"]}
            outputs.append(f"===== [{tid}] hidden =====\n{hidden_out}\n===== [{tid}] regression =====\n{regression_out}")
            print(f"[ARCADE] {tid}: pass={tasks[tid]['pass']} "
                  f"hidden {hidden['passed']}p/{hidden['failed']}f/{hidden['errors']}e, "
                  f"regression {regression['passed']}p/{regression['failed']}f")

        workspace.execute_command(f"rm -rf {work_dir}/{base_tests}", timeout=30)
        n_pass = sum(t["pass"] for t in tasks.values())
        print(f"[ARCADE] {n_pass}/{len(tasks)} tasks pass")

        return {
            "exit_code": "0" if n_pass == len(tasks) else "1",
            "test_output": "\n".join(outputs),
            "report_json": json.dumps({"taskset": self.task_data["name"], "n_pass": n_pass,
                                       "n_tasks": len(tasks), "tasks": tasks}, indent=2),
            "passed": n_pass,
            "failed": len(tasks) - n_pass,
            "error": 0,
        }

    def get_prompt_format_args(self, config):
        task_specs = ""
        if self.task_data:
            task_specs = "\n\n".join(
                f"<feature id=\"{tid}\">\n{self.task_data['tasks'][tid]['prompt'].strip()}\n</feature>"
                for tid in self.task_data["order"]
            )
        return {
            "max_agents": config.max_subagents,
            "max_rounds": config.max_rounds_chat,
            "workspace_dir_name": self.get_work_dir().split("/")[-1],
            "test_cmd": "python -m pytest -q",
            "test_dir": "tests/",
            "task_specs": task_specs,
        }


if __name__ == "__main__":
    task = ArcadeTask(ArcadeConfig())
    data = task.load_task_data()
    print(f"Taskset      : {data['name']} @ {data['base_commit']}")
    print(f"Order        : {data['order']}")
    print(f"Work dir     : {task.get_work_dir()}")
    print(f"Server image : {task.get_docker_image()}")
    assert data["order"].index("A") < data["order"].index("D")
    assert all(Path(t["hidden_test"]).is_file() for t in data["tasks"].values())
    # Fault injection loads from this venv (stdlib only) and every fault spec parses
    sys.path.insert(0, str(Path(task.config.arcade_bench_dir).resolve()))
    from arcade_faults import spec as fault_spec
    fault_ids = fault_spec.fault_ids(task.config.taskset)
    for fid in fault_ids:
        fault_spec.load(fid, task.config.taskset)
    print(f"Faults       : {', '.join(fault_ids)} (write mode: {FAULT_WRITE_MODE})")
    print("\nAll checks passed!")
