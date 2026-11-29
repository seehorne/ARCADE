"""ARCADE mode: four agents in isolated worktrees that exchange versions, with dependency-aware recovery.

This runs on the same harness as ``run_parallel``'s isolated and shared baselines: the same agents
(``build_agent``), the same ``RecordingEnvironment`` telemetry, the same manager, the same grading, and
the same ``result.json`` layout. On top of that:

* agents share code only through ``arcade-publish`` / ``arcade-pull <TASK>`` (see ``exchange.py``);
* a ``RecoveryController`` takes step-boundary checkpoints, verifies publishes, and runs recovery;
* the final integrated workspace is the latest unblocked version of each sink task (D on the diamond).

Run from ``bench/``:

    ../.venv/bin/python -m arcade_bench.recovery.run_arcade --scripted T1   # zero cost, no API calls
    ../.venv/bin/python -m arcade_bench.recovery.run_arcade                 # live; needs an API key

Output goes to ``bench/runs/<run_id>/``: everything ``run_parallel`` writes, plus ``recovery/``
(``events.json`` is the full publish/pull/checkpoint/fault log, ``summary.json`` holds per-agent rollbacks,
discarded steps and tokens, and the recovery plans).
"""

from __future__ import annotations

import argparse
import json
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .. import RUNS_DIR, TESTBED
from ..agent import DEFAULT_MODEL, build_agent
from ..manager import AgentManager, AgentState, EventKind, ManagerJournal, StateEvent
from ..run_parallel import RecordingEnvironment, command_metrics, contention_metrics, dependency_order
from ..run_single import summarize_tokens
from ..tasks import TaskSet, create_worktree, grade, remove_worktree, workspace_diff
from .controller import RecoveryController
from .scripted import SCENARIOS
from .verify import HiddenTestVerifier

MANAGER_STATE = {
    "running": AgentState.WORKING_CODEBASE,
    "pulling": AgentState.WAITING_AGENT,
    "held": AgentState.WAITING_AGENT,
    "parked": AgentState.WAITING_AGENT,  # submitted, but recovery may still reopen the task
    "exited": AgentState.DONE,
}


class ManagerBridge:
    """Translates controller states into Part 1-style state events for the Part 2 manager.

    ``done`` is terminal in the manager, so a submitted agent is reported as *waiting* while it is
    parked, and as ``done`` only when the whole run is quiescent. That way recovery can reopen a
    submitted task without needing a reopen operation in the manager.
    """

    def __init__(self, manager: AgentManager) -> None:
        self.manager = manager
        self.current: dict[str, AgentState] = {}
        self._lock = threading.Lock()

    def __call__(self, agent_id: str, state: str, details: dict) -> None:
        new = MANAGER_STATE[state]
        with self._lock:
            cur = self.current.get(agent_id)
            if cur is new:
                return
            now = time.time()
            if cur is not None:
                self.manager.ingest(StateEvent(agent_id=agent_id, task_id=agent_id, kind=EventKind.END,
                                               state=cur, timestamp=now, details={"source": "arcade-recovery"}))
            self.manager.ingest(StateEvent(agent_id=agent_id, task_id=agent_id, kind=EventKind.START, state=new,
                                           timestamp=now, details={"source": "arcade-recovery", **details}))
            self.current[agent_id] = new


def arcade_prompt(ts: TaskSet, task_id: str, workdir: Path) -> str:
    deps = ts.tasks[task_id].deps
    others = ", ".join(t for t in ts.topo_order() if t != task_id)
    prereqs = "\n\n".join(f"Task {tid} (prerequisite, built by agent {tid}):\n{ts.tasks[tid].prompt}"
                          for tid in dependency_order(ts, task_id) if tid != task_id)
    pull_hint = (f"Your prerequisites are {', '.join(deps)}. Do not re-implement them: run `arcade-pull <TASK>` for "
                 "each one. A pull waits until that agent has published, then merges its latest version into your "
                 "workspace. Pull again whenever you need a newer version. "
                 if deps else "You have no prerequisites. ")
    return (
        f"You are agent {task_id}. Agents {others} work at the same time, each in its own copy of the repository, "
        "and all of you start from the same bare base commit. Code moves between agents only through two commands. "
        "Run each one as a command of its own, never combined with `&&`, `;` or `cd`:\n"
        "- `arcade-publish`: publish the current state of your workspace as a new version other agents can pull.\n"
        "- `arcade-pull <TASK>`: merge the latest published version of TASK into your workspace. Conflicts are left "
        "as <<<<<<< markers for you to resolve.\n"
        f"{pull_hint}Publish as soon as your own task works, because other agents may be waiting for it, and "
        "publish again after every fix. Messages that start with 'ARCADE recovery:' come from the coordinator; "
        "follow them.\n"
        "Do not commit, stage, reset, checkout, or otherwise mutate Git metadata. Edit source files directly. "
        f"The repository is at {workdir}; commands already run there. "
        "Run tests with `python -m pytest -q -o addopts= tests`.\n\n"
        f"Task {task_id} (your assignment):\n{ts.tasks[task_id].prompt}"
        + (f"\n\nFor reference only:\n\n{prereqs}" if prereqs else "")
    )


def sinks(ts: TaskSet) -> list[str]:
    used = {d for t in ts.tasks.values() for d in t.deps}
    return [t for t in ts.topo_order() if t not in used]


def run_arcade(*, taskset_name: str = "tinydb_diamond", model_name: str = DEFAULT_MODEL,
               models: dict | None = None, scripted: str | None = None, verify: set[str] | None = None,
               run_dir: Path | None = None, keep_workspace: bool = False, **agent_kwargs) -> dict:
    ts = TaskSet.load(taskset_name)
    ids = ts.topo_order()
    run_id = f"{datetime.now():%Y%m%d-%H%M%S}-arcade-{uuid.uuid4().hex[:6]}"
    run_dir = (run_dir or RUNS_DIR / run_id).resolve()
    run_dir.mkdir(parents=True, exist_ok=False)
    if scripted is not None:
        scenario = SCENARIOS[scripted]
        models = scenario["models"](ts, run_dir / "coordination")
        verify = scenario["verify"] if verify is None else verify
        model_name = f"scripted-{scripted}"
    manager = AgentManager({tid: task.deps for tid, task in ts.tasks.items()},
                           assignments={tid: tid for tid in ids}, journal=ManagerJournal(run_dir / "manager"))
    verifier = HiddenTestVerifier(ts, run_dir / "verify", check=verify)
    controller = RecoveryController(run_dir, TESTBED, ts.base_commit, run_id=run_id, verifier=verifier,
                                    on_state=ManagerBridge(manager))
    workdirs = {tid: create_worktree(run_dir / "workspaces" / tid, ts.base_commit) for tid in ids}
    created = list(workdirs.values())
    started_at = datetime.now(timezone.utc).isoformat()
    clock = time.perf_counter()
    try:
        agents = {}
        for tid in ids:
            artifact_dir = run_dir / "agents" / tid
            artifact_dir.mkdir(parents=True)
            agent = build_agent(workdirs[tid], model_name=model_name,
                                model=models[tid] if models is not None else None,
                                trajectory_path=artifact_dir / "trajectory.json", **agent_kwargs)
            agent.env = RecordingEnvironment(agent=agent, **agent.env.config.model_dump())
            controller.attach(tid, agent, workdirs[tid])
            agents[tid] = agent
        barrier = threading.Barrier(len(ids))

        def execute(tid: str) -> dict:
            agent = agents[tid]
            barrier.wait(timeout=30)
            start, timer, error = time.time(), time.perf_counter(), None
            try:
                result = controller.run_agent(tid, arcade_prompt(ts, tid, workdirs[tid]))
            except Exception as exc:  # noqa: BLE001
                result, error = {"exit_status": type(exc).__name__}, repr(exc)
            commands = agent.env.commands
            metrics = command_metrics(commands, agent.step_log)
            stats = controller.summary()["agents"][tid]
            metrics["wasted_tokens"] = stats["discarded_tokens"]
            return {
                "task_id": tid, "model": model_name, "exit_status": result.get("exit_status", ""),
                "workspace": str(workdirs[tid]),
                "limits": {"steps": agent.config.step_limit, "cost_usd": agent.config.cost_limit,
                           "wall_time_s": agent.config.wall_time_limit_seconds},
                "error": error, "started_at": start, "finished_at": time.time(),
                "agent_wall_time_s": round(time.perf_counter() - timer, 3),
                "n_steps": len(agent.step_log), "tokens": summarize_tokens(agent.step_log),
                "cost_usd": round(agent.cost, 6), "steps": agent.step_log,
                "commands": commands, "metrics": metrics, "recovery": stats,
                "artifacts": {"trajectory": "trajectory.json", "patch": "agent.patch"},
            }

        agent_clock = time.perf_counter()
        threads_out: dict[str, dict] = {}
        threads = [threading.Thread(target=lambda t=tid: threads_out.__setitem__(t, execute(t)), name=f"agent-{tid}")
                   for tid in ids]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        records = {tid: threads_out[tid] for tid in ids}
        parallel_wall = round(time.perf_counter() - agent_clock, 3)

        for tid in ids:
            (run_dir / "agents" / tid / "agent.patch").write_text(workspace_diff(workdirs[tid]))
            records[tid]["test"] = grade(ts, tid, workdirs[tid])
            records[tid]["pass"] = records[tid]["test"]["pass"]
            records[tid]["grading_scope"] = "own_workspace"
            manager.record_task_result(tid, successful=records[tid]["pass"], details={
                "verification_scope": "own_workspace",
                "hidden_ok": records[tid]["test"]["hidden"]["ok"],
                "regression_ok": records[tid]["test"]["regression"]["ok"],
            })
            (run_dir / "agents" / tid / "result.json").write_text(json.dumps(records[tid], indent=2, default=str))

        final = create_worktree(run_dir / "workspaces" / "integration", ts.base_commit)
        created.append(final)
        latest = controller.latest_versions()
        versions = [latest[t] for t in sinks(ts) if t in latest]
        conflicts = controller.exchange.materialize(versions, final)
        (run_dir / "combined.patch").write_text(workspace_diff(final))
        final_tests = {tid: grade(ts, tid, final) for tid in ids}
        for tid, test in final_tests.items():
            manager.record_task_result(tid, successful=test["pass"], details={
                "verification_scope": "final_integrated_workspace",
                "hidden_ok": test["hidden"]["ok"], "regression_ok": test["regression"]["ok"],
            })
        controller.save()
        snap = manager.snapshot()
        summary = controller.summary()
        record = {
            "run_id": run_id, "mode": "arcade", "taskset": ts.name, "base_commit": ts.base_commit,
            "deps_mode": "none", "scripted": scripted is not None, "scenario": scripted,
            "started_at": started_at, "parallel_agent_wall_time_s": parallel_wall,
            "total_wall_time_s": round(time.perf_counter() - clock, 3),
            "tokens": summarize_tokens([r["tokens"] for r in records.values()]),
            "cost_usd": round(sum(r["cost_usd"] for r in records.values()), 6),
            "agents": records,
            "integration": {"applicable": True, "policy": "latest unblocked version of each sink task",
                            "versions": versions, "conflicts": list(conflicts)},
            "contention": contention_metrics(records, "arcade"),
            "final_tests": final_tests,
            "tasks_passed": sum(t["pass"] for t in final_tests.values()),
            "pass": all(t["pass"] for t in final_tests.values()),
            "recovery": {k: summary[k] for k in ("faults", "latest_versions", "blocked_versions",
                                                 "checkpoint_ms", "restore_ms")}
                        | {"verifications": verifier.history},
            "manager": {"schema_version": snap["schema_version"], "event_count": snap["event_count"],
                        "decision_count": snap["decision_count"], "transfer_count": snap["transfer_count"]},
            "artifacts": {"patch": "combined.patch", "manager": "manager/snapshot.json",
                          "recovery": "recovery/summary.json", "events": "recovery/events.json"},
        }
        manager.write_snapshot()
        (run_dir / "result.json").write_text(json.dumps(record, indent=2, default=str))
        return record | {"run_dir": str(run_dir)}
    except Exception as exc:
        manager.write_snapshot()
        controller.save()
        (run_dir / "error.json").write_text(json.dumps({"run_id": run_id, "error": repr(exc),
                                                        "exit_status": type(exc).__name__}, indent=2))
        raise
    finally:
        if not keep_workspace:
            for workdir in reversed(created):
                remove_worktree(workdir)
            controller.cleanup_refs()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--step-limit", type=int, default=50)
    parser.add_argument("--cost-limit", type=float, default=3.0, help="Per agent")
    parser.add_argument("--keep-workspace", action="store_true")
    parser.add_argument("--scripted", choices=sorted(SCENARIOS), help="Zero-cost scripted scenario; no API calls")
    parser.add_argument("--verify", default=None,
                        help="Comma-separated agents whose publishes are verified (default: all, or the scenario's)")
    args = parser.parse_args()
    verify = set(args.verify.split(",")) if args.verify else None
    r = run_arcade(model_name=args.model, step_limit=args.step_limit, cost_limit=args.cost_limit,
                   keep_workspace=args.keep_workspace, scripted=args.scripted, verify=verify)
    rb = {a: rec["recovery"]["rollbacks"] for a, rec in r["agents"].items()}
    print(f"[arcade{'/' + args.scripted if args.scripted else ''}] pass={r['pass']} tasks={r['tasks_passed']}/4 "
          f"faults={r['recovery']['faults']} rollbacks={rb} wall={r['parallel_agent_wall_time_s']}s "
          f"cost=${r['cost_usd']}\n-> {r['run_dir']}/result.json")


if __name__ == "__main__":
    main()
