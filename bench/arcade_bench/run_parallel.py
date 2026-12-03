"""Four simultaneous agents, in isolated worktrees or a shared directory."""

import argparse
import hashlib
import json
import re
import subprocess
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from minisweagent.environments.local import LocalEnvironment

from . import RUNS_DIR, VENV_BIN
from .agent import DEFAULT_MODEL, build_agent
from .manager import AgentManager, ManagerJournal
from .run_single import summarize_tokens
from .scripted import parallel_oracle_models
from .tasks import TaskSet, create_worktree, grade, remove_worktree, workspace_diff
from .tracker import AgentTracker, WorkspaceObserver, agent_token_source, dag_metrics


def source_snapshot(workdir: Path) -> dict[str, str]:
    """Hashes of production Python files; shared edits are not attributable."""
    snapshot = {}
    for path in (workdir / "tinydb").rglob("*.py"):
        try:
            snapshot[str(path.relative_to(workdir))] = hashlib.sha256(path.read_bytes()).hexdigest()
        except FileNotFoundError:
            # Another shared agent can remove a file between discovery and read.
            continue
    return snapshot


class RecordingEnvironment(LocalEnvironment):
    def __init__(self, *, agent, tracker: AgentTracker | None = None, **kwargs):
        super().__init__(**kwargs)
        self.agent = agent
        self.tracker = tracker
        self.commands: list[dict] = []

    def execute(self, action: dict, cwd: str = "", *, timeout: int | None = None) -> dict:
        workdir = Path(self.config.cwd)
        before = source_snapshot(workdir)
        start = time.time()
        clock = time.perf_counter()
        output = None
        handle = (self.tracker.command_started(action.get("command", ""), workdir=workdir)
                  if self.tracker else None)
        try:
            output = super().execute(action, cwd, timeout=timeout)
            return output
        finally:
            if handle is not None:
                self.tracker.command_finished(handle, output)
            end = time.time()
            after = source_snapshot(workdir)
            self.commands.append({
                "step": len(self.agent.step_log),
                "command": action.get("command", ""),
                "started_at": start,
                "finished_at": end,
                "wall_time_s": round(time.perf_counter() - clock, 6),
                # Submission raises before returning an observation.
                "returncode": output.get("returncode") if output is not None else None,
                "exception_info": output.get("exception_info", "") if output is not None else "",
                "output_tail": str(output.get("output", ""))[-4000:] if output is not None else "",
                "changed_source_files": sorted(
                    p for p in before.keys() | after.keys() if before.get(p) != after.get(p)
                ),
            })


def dependency_order(ts: TaskSet, task_id: str) -> list[str]:
    needed: set[str] = set()

    def visit(tid: str) -> None:
        if tid in needed:
            return
        needed.add(tid)
        for dep in ts.tasks[tid].deps:
            visit(dep)

    visit(task_id)
    return [tid for tid in ts.topo_order() if tid in needed]


def parallel_prompt(ts: TaskSet, task_id: str, mode: str, workdir: Path) -> str:
    context = (
        "You share this directory with three concurrently running agents assigned the other tasks. "
        "Their edits are immediately visible. Inspect and reuse existing prerequisite implementations; "
        "coordinate through the source and avoid overwriting others' work."
        if mode == "shared" else
        "You have an isolated directory. No other agent's changes will arrive here. "
        "Implement any missing prerequisites yourself."
    )
    requirements = "\n\n".join(
        f"Task {tid}{' (your assignment)' if tid == task_id else ' (prerequisite)'}:\n"
        f"{ts.tasks[tid].prompt}"
        for tid in dependency_order(ts, task_id)
    )
    return (
        f"You are agent {task_id}. All four agents start from the same bare base commit. {context}\n"
        "Do not commit, stage, reset, checkout, or otherwise mutate Git metadata. Edit source files "
        "directly. Do not remove other task implementations. No oracle solutions are supplied.\n"
        f"The repository is at {workdir}; commands already run there. "
        "Run tests with `python -m pytest -q -o addopts= tests`.\n\n"
        f"{requirements}"
    )


def command_metrics(commands: list[dict], steps: list[dict]) -> dict:
    failed_steps = {c["step"] for c in commands if c["returncode"] not in (0, None)}
    failed = [s for i, s in enumerate(steps) if i in failed_steps]
    return {
        "command_count": len(commands),
        "failed_command_count": sum(c["returncode"] not in (0, None) for c in commands),
        "failed_command_step_count": len(failed_steps),
        "failed_command_step_tokens": summarize_tokens(failed),
        "reported_conflict_command_count": sum(
            bool(re.search(r"CONFLICT|patch failed|does not apply|index\.lock|would be overwritten",
                           c.get("output_tail", "") + c.get("exception_info", ""), re.IGNORECASE))
            for c in commands
        ),
        "observed_source_files": sorted({p for c in commands for p in c["changed_source_files"]}),
        "wasted_tokens": None,
    }


def contention_metrics(records: dict[str, dict], mode: str) -> dict:
    overlaps = []
    ids = list(records)
    if mode == "shared":
        for i, left in enumerate(ids):
            for right in ids[i + 1:]:
                for a in records[left]["commands"]:
                    for b in records[right]["commands"]:
                        if max(a["started_at"], b["started_at"]) < min(a["finished_at"], b["finished_at"]):
                            files = sorted(set(a["changed_source_files"]) & set(b["changed_source_files"]))
                            if files:
                                overlaps.append({
                                    "agents": [left, right], "steps": [a["step"], b["step"]],
                                    "files": files,
                                })
    return {
        "overlapping_source_change_windows": overlaps,
        "overlapping_source_change_window_count": len(overlaps),
        "confirmed_overwrite_count": None,
    }


def _git(workdir: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=workdir, capture_output=True, text=True)


def integrate_patches(workdir: Path, patches: dict[str, Path]) -> list[dict]:
    """Apply whole agent patches in DAG order, leaving rejected patches unapplied."""
    attempts = []
    for tid, patch in patches.items():
        if not patch.read_text():
            attempts.append({"task_id": tid, "status": "empty", "detail": ""})
            continue
        check = _git(workdir, "apply", "--check", str(patch))
        if check.returncode:
            attempts.append({"task_id": tid, "status": "rejected", "detail": check.stdout + check.stderr})
            continue
        apply = _git(workdir, "apply", str(patch))
        if apply.returncode:
            raise RuntimeError(f"Patch {tid} passed --check but failed to apply: {apply.stderr}")
        attempts.append({"task_id": tid, "status": "applied", "detail": ""})
    return attempts


def run_parallel(mode: str, *, taskset_name: str = "tinydb_diamond",
                 model_name: str = DEFAULT_MODEL, models: dict | None = None,
                 scripted: bool = False,
                 run_dir: Path | None = None, keep_workspace: bool = False,
                 fault: str | None = None, fault_interval_s: float = 5.0,
                 fault_time_scale: float = 1.0, scripted_pace_s: float = 0.0,
                 agent_hooks: dict | None = None,
                 **agent_kwargs) -> dict:
    """``agent_hooks``: optional ``{task_id: [factory(workdir) -> step hook]}``, for fault injection."""
    if mode not in ("isolated", "shared"):
        raise ValueError(f"unknown baseline {mode!r}")
    if fault is not None and mode != "shared":
        # Isolated agents never see each other's work until the end, so there is no
        # integration point to inject into; reporting "immune" would be meaningless.
        raise ValueError("Fault injection needs an integration point; use --mode shared")
    ts = TaskSet.load(taskset_name)
    ids = ts.topo_order()
    if len(ids) != 4:
        raise ValueError("The four-agent baselines require exactly four tasks")
    if models is not None and set(models) != set(ids):
        raise ValueError("Provide one scripted model for each task")
    if scripted and models is not None:
        raise ValueError("Choose either scripted fixtures or custom models")
    run_id = f"{datetime.now():%Y%m%d-%H%M%S}-{mode}-{uuid.uuid4().hex[:6]}"
    run_dir = (run_dir or RUNS_DIR / run_id).resolve()
    run_dir.mkdir(parents=True, exist_ok=False)
    manager = AgentManager(
        {tid: task.deps for tid, task in ts.tasks.items()},
        assignments={tid: tid for tid in ids},
        journal=ManagerJournal(run_dir / "manager"),
    )
    workdirs: dict[str, Path] = {}
    created: list[Path] = []
    started_at = datetime.now(timezone.utc).isoformat()
    clock = time.perf_counter()
    try:
        if scripted:
            models = parallel_oracle_models(ts, mode, run_dir / "coordination", pace_s=scripted_pace_s)
            model_name = "scripted-oracle"
        for tid in ids:
            if mode == "shared" and created:
                workdirs[tid] = created[0]
            else:
                wd = create_worktree(run_dir / "workspaces" / (tid if mode == "isolated" else "shared"),
                                     ts.base_commit)
                created.append(wd)
                workdirs[tid] = wd

        # Part 1: one observer per directory, so shared-mode edits are counted once.
        observers = {wd: WorkspaceObserver(wd) for wd in created}
        dependencies = {tid: task.deps for tid, task in ts.tasks.items()}
        agents, trackers = {}, {}
        for tid in ids:
            artifact_dir = run_dir / "agents" / tid
            artifact_dir.mkdir(parents=True)
            agent = build_agent(
                workdirs[tid], model_name=model_name,
                model=models[tid] if models is not None else None,
                trajectory_path=artifact_dir / "trajectory.json", **agent_kwargs,
            )
            tracker = AgentTracker(
                tid, tid, sink=manager.ingest, log_path=artifact_dir / "states.jsonl",
                observer=observers[workdirs[tid]], token_source=agent_token_source(agent),
                static_metrics=dag_metrics(dependencies, tid),
            )
            agent.env = RecordingEnvironment(agent=agent, tracker=tracker, **agent.env.config.model_dump())
            for factory in (agent_hooks or {}).get(tid, []):
                agent.step_hooks.append(factory(workdirs[tid]))
            agent.step_hooks.append(tracker.on_step)
            agents[tid], trackers[tid] = agent, tracker
        barrier = threading.Barrier(4)

        def execute(tid: str) -> dict:
            agent = agents[tid]
            prompt = parallel_prompt(ts, tid, mode, workdirs[tid])
            barrier.wait(timeout=30)
            start = time.time()
            timer = time.perf_counter()
            error = None
            tracker = trackers[tid]
            tracker.begin({"mode": mode})
            try:
                result = agent.run(prompt)
            except Exception as exc:
                result, error = {"exit_status": type(exc).__name__}, repr(exc)
            commands = agent.env.commands
            finished = time.time()
            tracker.finish(exit_status=result.get("exit_status", ""), error=error)
            return {
                "task_id": tid, "model": model_name, "exit_status": result.get("exit_status", ""),
                "workspace": str(workdirs[tid]),
                "limits": {
                    "steps": agent.config.step_limit,
                    "cost_usd": agent.config.cost_limit,
                    "wall_time_s": agent.config.wall_time_limit_seconds,
                },
                "error": error, "started_at": start, "finished_at": finished,
                "agent_wall_time_s": round(time.perf_counter() - timer, 3),
                "n_steps": len(agent.step_log), "tokens": summarize_tokens(agent.step_log),
                "cost_usd": round(agent.cost, 6), "steps": agent.step_log,
                "commands": commands, "metrics": command_metrics(commands, agent.step_log),
                "tracking": tracker.summary(),
                "artifacts": {"trajectory": "trajectory.json", "states": "states.jsonl"},
            }

        injector = None
        if fault is not None:
            from arcade_faults import spec as fault_spec
            from arcade_faults.injector import FaultInjector
            from arcade_faults.target import LocalTarget

            fault_dir = run_dir / "fault"
            injector = FaultInjector(
                LocalTarget(integration_dir=str(created[0]), write_mode="working_tree",
                            scratch_dir=str(fault_dir / "scratch"), python=str(VENV_BIN / "python")),
                fault_spec.load(fault, taskset_name), fault_dir,
                taskset=taskset_name, interval_s=fault_interval_s, time_scale=fault_time_scale,
            ).start()

        agent_clock = time.perf_counter()
        try:
            with ThreadPoolExecutor(max_workers=4) as pool:
                records = dict(zip(ids, pool.map(execute, ids)))
        finally:
            fault_summary = injector.stop() if injector is not None else None
        parallel_wall = round(time.perf_counter() - agent_clock, 3)

        # No agents are running now: index operations and hidden-test injection are safe.
        patches = {}
        for tid in ids:
            if mode == "isolated":
                patch = run_dir / "agents" / tid / "agent.patch"
                patch.write_text(workspace_diff(workdirs[tid]))
                patches[tid] = patch
                records[tid]["artifacts"]["patch"] = "agent.patch"
            records[tid]["test"] = grade(ts, tid, workdirs[tid])
            records[tid]["pass"] = records[tid]["test"]["pass"]
            manager.record_task_result(
                tid, successful=records[tid]["pass"],
                details={
                    "verification_scope": (
                        "own_workspace" if mode == "isolated" else "shared_final_workspace"
                    ),
                    "hidden_ok": records[tid]["test"]["hidden"]["ok"],
                    "regression_ok": records[tid]["test"]["regression"]["ok"],
                },
            )
            records[tid]["metrics"]["tokens_on_failed_task"] = (
                records[tid]["tokens"] if not records[tid]["pass"] else summarize_tokens([])
            )
            records[tid]["grading_scope"] = (
                "own_workspace" if mode == "isolated" else "shared_final_workspace"
            )
            (run_dir / "agents" / tid / "result.json").write_text(json.dumps(records[tid], indent=2))

        if mode == "isolated":
            final = create_worktree(run_dir / "workspaces" / "integration", ts.base_commit)
            created.append(final)
            attempts = integrate_patches(final, patches)
        else:
            final = created[0]
            attempts = []
        (run_dir / "combined.patch").write_text(workspace_diff(final))
        final_tests = {tid: grade(ts, tid, final) for tid in ids}
        for tid, test in final_tests.items():
            manager.record_task_result(
                tid, successful=test["pass"],
                details={
                    "verification_scope": "final_integrated_workspace",
                    "hidden_ok": test["hidden"]["ok"],
                    "regression_ok": test["regression"]["ok"],
                },
            )
        manager_snapshot = manager.snapshot()
        record = {
            "run_id": run_id, "mode": mode, "taskset": ts.name,
            "base_commit": ts.base_commit, "deps_mode": "none",
            "scripted": scripted,
            "started_at": started_at, "parallel_agent_wall_time_s": parallel_wall,
            "total_wall_time_s": round(time.perf_counter() - clock, 3),
            "tokens": summarize_tokens([r["tokens"] for r in records.values()]),
            "cost_usd": round(sum(r["cost_usd"] for r in records.values()), 6),
            "agents": records, "integration": {
                "applicable": mode == "isolated",
                "policy": "whole patches in DAG order; reject non-applying patches; no automatic repair",
                "attempts": attempts,
                "patch_rejection_count": sum(a["status"] == "rejected" for a in attempts),
            },
            "contention": contention_metrics(records, mode),
            "final_tests": final_tests,
            "tasks_passed": sum(t["pass"] for t in final_tests.values()),
            "pass": all(t["pass"] for t in final_tests.values()),
            "manager": {
                "schema_version": manager_snapshot["schema_version"],
                "event_count": manager_snapshot["event_count"],
                "decision_count": manager_snapshot["decision_count"],
                "transfer_count": manager_snapshot["transfer_count"],
            },
            "fault": fault_summary,
            "artifacts": {"patch": "combined.patch", "manager": "manager/snapshot.json",
                          **({"fault": "fault/"} if fault is not None else {})},
        }
        manager.write_snapshot()
        (run_dir / "result.json").write_text(json.dumps(record, indent=2))
        return record | {"run_dir": str(run_dir)}
    except Exception as exc:
        manager.write_snapshot()
        (run_dir / "error.json").write_text(json.dumps({
            "run_id": run_id, "error": repr(exc), "exit_status": type(exc).__name__,
            "artifacts": {"manager": "manager/snapshot.json"},
        }, indent=2))
        raise
    finally:
        if not keep_workspace:
            for workdir in reversed(created):
                remove_worktree(workdir)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=["isolated", "shared"], required=True)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--step-limit", type=int, default=50)
    parser.add_argument("--cost-limit", type=float, default=3.0, help="Per agent, not per baseline")
    parser.add_argument("--keep-workspace", action="store_true")
    parser.add_argument("--scripted", action="store_true", help="Zero-cost oracle fixtures; no API calls")
    parser.add_argument("--fault", default=None,
                        help="Fault id under tasks/<taskset>/faults, or 'none' for a probed control (shared mode)")
    args = parser.parse_args()
    r = run_parallel(args.mode, model_name=args.model, step_limit=args.step_limit,
                     cost_limit=args.cost_limit, keep_workspace=args.keep_workspace,
                     scripted=args.scripted, fault=args.fault)
    print(f"[{args.mode}] pass={r['pass']} tasks={r['tasks_passed']}/4 "
          f"wall={r['parallel_agent_wall_time_s']}s cost=${r['cost_usd']}\n"
          f"-> {r['run_dir']}/result.json")


if __name__ == "__main__":
    main()
