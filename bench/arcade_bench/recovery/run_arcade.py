"""ARCADE mode: four agents in isolated worktrees that exchange versions, with dependency-aware recovery.

This runs on the same harness as ``run_parallel``'s isolated and shared baselines: the same agents
(``build_agent``), the same ``RecordingEnvironment`` telemetry, the same Part 1 tracker feeding the same
Part 2 manager, the same grading, and the same ``result.json`` layout. On top of that:

* agents share code only through ``arcade-publish`` / ``arcade-pull <TASK>`` (see ``exchange.py``);
* a ``RecoveryController`` takes checkpoints, verifies publishes, and runs recovery with the chosen
  ``--strategy`` (``arcade`` or one of the comparison strategies);
* the final product is the sink task's latest version plus every producer's latest version
  (``GitExchange.integrate``).

Run from ``bench/``:

    ../.venv/bin/python -m arcade_bench.recovery.run_arcade --scripted T1                 # zero cost
    ../.venv/bin/python -m arcade_bench.recovery.run_arcade --scripted T2 --strategy no_cascade
    ../.venv/bin/python -m arcade_bench.recovery.run_arcade --scripted T1 --run-dir X --kill D:2   # dies
    ../.venv/bin/python -m arcade_bench.recovery.run_arcade --resume X                     # carries on
    ../.venv/bin/python -m arcade_bench.recovery.run_arcade                                # live; API key

Output goes to ``bench/runs/<run_id>/``: everything ``run_parallel`` writes, plus ``recovery/``
(``events.json``, ``summary.json``, ``state.json``), ``faults/`` (what was injected) and ``run_config.json``.
"""

from __future__ import annotations

import argparse
import json
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from arcade_faults import spec as fault_spec
from arcade_faults.injector import FaultInjector as FaultSchedule

from .. import RUNS_DIR, TESTBED, VENV_BIN
from ..agent import DEFAULT_MODEL, build_agent
from ..manager import AgentManager, AgentState, EventKind, ManagerJournal, StateEvent
from ..run_parallel import RecordingEnvironment, command_metrics, contention_metrics, dependency_order
from ..run_single import summarize_tokens
from ..tasks import TaskSet, create_worktree, grade, remove_worktree, workspace_diff
from ..tracker import AgentTracker, WorkspaceObserver, agent_token_source, dag_metrics
from .baselines import RECOVERY_STRATEGIES
from .checkpoint import snapshot_commit, write_tree
from .controller import RecoveryController
from .fault_target import ArcadeTarget
from .faults import CrashInjector, FaultInjector
from .scripted import SCENARIOS, WORKLOADS
from .tracking import TrackerBridge
from .verify import HiddenTestVerifier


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


# ---- resume helpers ----------------------------------------------------------------------------
def _read_jsonl(path: Path, *, repair: bool = False) -> list[dict]:
    """Records of a JSONL log that a killed process may have been appending to.

    Only the last line can be torn (half written). It is dropped, and with ``repair`` it is also cut from the
    file, so that later appends stay valid JSONL. A bad line anywhere else is real corruption and raises.
    """
    if not path.is_file():
        return []
    lines = [line for line in path.read_text().splitlines() if line.strip()]
    records = []
    for i, line in enumerate(lines):
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            if i != len(lines) - 1:
                raise
            if repair:
                path.write_text("".join(x + "\n" for x in lines[:-1]))
    return records


def _replay_manager(run_dir: Path, manager_factory) -> tuple[AgentManager, list[dict]]:
    """Rebuild the Part 2 manager after a process death: replay its journal, then close open states.

    Returns the manager and every event it accepted, closures included, in Part 1's log format.
    """
    old = run_dir / "manager"
    n = sum(1 for _ in run_dir.glob("manager.pre-crash-*"))
    moved = run_dir / f"manager.pre-crash-{n}"
    if old.exists():
        old.rename(moved)
    manager = manager_factory()
    accepted: list[dict] = []
    # A handoff gave a task to a new agent (Part 2's two-phase transfer). Replay each completed transfer just
    # before the new agent's first event: by then the old agent's release (the end of its last state) is in.
    # The controller saves its state right after the manager completes a transfer. If the process died between
    # the two, state.json does not name the new agent: that transfer is left out, so the old agent continues
    # and can hand the task off again.
    records: dict[str, dict] = {}
    for t in _read_jsonl(moved / "transfers.jsonl"):
        records[t["transfer_id"]] = t  # the latest status of each transfer
    state = run_dir / "recovery" / "state.json"
    saved = json.loads(state.read_text())["slots"] if state.is_file() else {}
    taken = {h["to"] for s in saved.values() for h in s.get("handoffs", [])}
    handoffs = {t["target_agent"]: t for t in records.values()
                if t["status"] == "completed" and t["target_agent"] in taken}
    for raw in _read_jsonl(moved / "events.jsonl"):
        if raw["agent_id"] in handoffs:
            _replay_transfer(manager, handoffs.pop(raw["agent_id"]))
        manager.ingest(raw)
        accepted.append(StateEvent.from_dict(raw).to_dict())
    for t in handoffs.values():  # completed, but the new agent had not started yet
        _replay_transfer(manager, t)
    for agent_id, info in manager.snapshot()["agents"].items():
        state = info.get("state")
        if state and state != AgentState.DONE.value:
            closure = StateEvent(agent_id=agent_id, task_id=info.get("task_id") or agent_id, kind=EventKind.END,
                                 state=AgentState(state), timestamp=time.time(),
                                 details={"interrupted": "process restart"})
            manager.ingest(closure)
            accepted.append(closure.to_dict())
    return manager, accepted


def _replay_transfer(manager: AgentManager, t: dict) -> None:
    manager.register_agent(t["target_agent"])
    approved = manager.request_transfer(t["task_id"], source_agent=t["source_agent"], target_agent=t["target_agent"],
                                        reason=t["reason"], timestamp=t["requested_at"])
    manager.complete_transfer(approved["transfer_id"], handoff=t["handoff"], timestamp=t["completed_at"])


def _restore_tracker_log(states: Path, accepted: list[dict]) -> int:
    """Make Part 1's log agree with the manager again after a process death.

    The tracker forwards each event to the manager before appending it to its own log, so a death between
    the two leaves the manager one event ahead. The resume also closes open states in the manager. Both are
    appended here. Events the manager rejected (``sink_error``) stay in the log and are skipped in the
    comparison. If the log is not a prefix of the manager's events, nothing is changed. Returns the number
    of records appended.
    """
    logged = _read_jsonl(states, repair=True)
    key = lambda e: (e["kind"], e["state"], StateEvent.from_dict(e).to_dict()["timestamp"])  # noqa: E731
    kept = [key(e) for e in logged if "sink_error" not in e]
    if kept != [key(e) for e in accepted[:len(kept)]]:
        return 0
    missing = accepted[len(kept):]
    if missing:
        with states.open("a", encoding="utf-8") as handle:
            for e in missing:
                handle.write(json.dumps(e | {"restored_from": "manager_journal"}, sort_keys=True) + "\n")
    return len(missing)


def _seed_tracker(tracker: AgentTracker, states: Path) -> None:
    """Carry Part 1's cumulative counters over a process restart (its token metrics come from the agent)."""
    events = [e for e in _read_jsonl(states) if "sink_error" not in e]
    if events and events[-1]["kind"] == "start" and events[-1]["state"] == AgentState.DONE.value:
        tracker.restore_completion(StateEvent.from_dict(events[-1]).timestamp)
    with_metrics = [e for e in events if e.get("details", {}).get("metrics")]
    if not with_metrics:
        return
    metrics = with_metrics[-1]["details"]["metrics"]
    tracker.commands = int(metrics.get("commands", 0))
    tracker.failed_commands = int(metrics.get("failed_commands", 0))
    files: dict[str, dict[str, int]] = {}
    for e in events:
        if e["kind"] == "end" and e["state"] == AgentState.WORKING_CODEBASE.value:
            for f in e.get("details", {}).get("files", []):
                t = files.setdefault(f["path"], {"added": 0, "deleted": 0})
                t["added"] += f["added"]
                t["deleted"] += f["deleted"]
    tracker.files = files


def _observer_with_base_baseline(wd: Path, base: str, scratch: Path) -> WorkspaceObserver:
    """A fresh observer whose complexity baseline is the base commit, not the crashed worktree."""
    current = snapshot_commit(wd, scratch / f"index-resume-{wd.name}", "arcade resume")
    write_tree(wd, base)
    observer = WorkspaceObserver(wd)
    write_tree(wd, current)
    return observer


def _load_agent(agent, artifact_dir: Path) -> bool:
    traj = artifact_dir / "trajectory.json"
    if not traj.is_file():
        return False
    data = json.loads(traj.read_text())
    agent.messages = data["messages"]
    agent.cost = float(data["info"]["model_stats"]["instance_cost"])
    agent.n_calls = int(data["info"]["model_stats"]["api_calls"])
    steps = artifact_dir / "steps.json"
    if steps.is_file():
        agent.step_log = json.loads(steps.read_text())
    commands = artifact_dir / "commands.json"
    if commands.is_file():
        agent.env.commands.extend(json.loads(commands.read_text()))
    return True


# ---- the run -----------------------------------------------------------------------------------
def run_arcade(*, taskset_name: str = "tinydb_diamond", model_name: str = DEFAULT_MODEL,
               models: dict | None = None, scripted: str | None = None, strategy: str = "arcade",
               verification: str = "gate", verify: set[str] | None = None, inject: bool = True,
               kill: str | None = None, run_dir: Path | None = None, keep_workspace: bool = False,
               resume: bool = False, fault: str | None = None, fault_interval_s: float = 5.0,
               fault_time_scale: float = 1.0, scripted_pace_s: float | dict[str, float] = 0.0,
               checkpoint_policy: str = "every_step", checkpoint_budget: float = 0.05,
               scripted_tokens: dict[str, int] | None = None, crash: str | None = None, handoff: bool = True,
               **agent_kwargs) -> dict:
    """``fault``: run one of Michela's ``arcade_faults`` (an id, or ``none`` for a probed control) through
    :class:`~arcade_bench.recovery.fault_target.ArcadeTarget`. The scenario's own fault is then off and every
    publish is verified, unless ``verify`` says otherwise.

    ``checkpoint_policy`` / ``checkpoint_budget``: how step checkpoints are scheduled (``ckpt_schedule.py``).
    ``scripted_tokens``: tokens each scripted agent reports per step (agent -> tokens), so that the scheduler has
    unequal work to rank; scripted agents spend nothing real. ``scripted_pace_s`` may also be per agent.
    ``crash``: ``AGENT:STEP``, an in-process crash of that agent at that step, recovered by the strategy.
    ``handoff``: when an agent's crash restarts are used up, hand its task and checkpoint to a new agent
    (``RecoveryController.report_crash``). Without it, that agent exits and its task is abandoned."""
    if resume:
        if run_dir is None:
            raise ValueError("resume needs the run directory")
        run_dir = Path(run_dir).resolve()
        cfg = json.loads((run_dir / "run_config.json").read_text())
        if cfg.get("fault"):
            raise ValueError("a run with a fault schedule cannot be resumed: the injector's state is not durable")
    else:
        if strategy not in RECOVERY_STRATEGIES:
            raise ValueError(f"unknown strategy {strategy!r}")
        run_id = f"{datetime.now():%Y%m%d-%H%M%S}-arcade-{uuid.uuid4().hex[:6]}"
        run_dir = (Path(run_dir) if run_dir else RUNS_DIR / run_id).resolve()
        run_dir.mkdir(parents=True, exist_ok=False)
        scenario = (SCENARIOS.get(scripted) or WORKLOADS.get(scripted)) if scripted else None
        if scenario is not None and verify is None and fault is None:
            verify = set(scenario.verify)
        inject = inject and fault is None
        cfg = {"run_id": run_dir.name, "taskset": taskset_name, "scripted": scripted, "strategy": strategy,
               "verification": verification, "verify": sorted(verify) if verify is not None else None,
               "inject": inject, "kill": kill, "fault": fault, "fault_interval_s": fault_interval_s,
               "fault_time_scale": fault_time_scale, "scripted_pace_s": scripted_pace_s,
               "checkpoint_policy": checkpoint_policy, "checkpoint_budget": checkpoint_budget,
               "scripted_tokens": scripted_tokens, "crash": crash, "handoff": handoff,
               "model_name": model_name if scripted is None else f"scripted-{scripted}",
               "agent_kwargs": agent_kwargs, "started_at": datetime.now(timezone.utc).isoformat()}
        (run_dir / "run_config.json").write_text(json.dumps(cfg, indent=2))
    run_id, scripted, strategy = cfg["run_id"], cfg["scripted"], cfg["strategy"]
    agent_kwargs = {**cfg.get("agent_kwargs", {}), **agent_kwargs}
    scenario = (SCENARIOS.get(scripted) or WORKLOADS.get(scripted)) if scripted else None
    ts = TaskSet.load(cfg["taskset"])
    ids = ts.topo_order()
    if scenario is not None:
        models = scenario.models(ts, run_dir / "coordination")
        pace = cfg.get("scripted_pace_s", 0.0)
        for tid, m in models.items():
            m.pace_s = float(pace.get(tid, 0.0)) if isinstance(pace, dict) else pace
            m.tokens_per_step = int((cfg.get("scripted_tokens") or {}).get(tid, 0))
        if scenario.outage and cfg["inject"]:
            models[scenario.outage["agent"]].fail_from = int(scenario.outage["from_step"])
    model_name = cfg["model_name"]

    deps = {tid: task.deps for tid, task in ts.tasks.items()}

    def new_manager() -> AgentManager:
        return AgentManager(deps, assignments={tid: tid for tid in ids}, journal=ManagerJournal(run_dir / "manager"),
                            version_readiness=True)

    manager, accepted = _replay_manager(run_dir, new_manager) if resume else (new_manager(), [])
    verify = set(cfg["verify"]) if cfg["verify"] is not None else None
    verifier = HiddenTestVerifier(ts, run_dir / "verify", check=verify)
    trackers: dict[str, AgentTracker] = {}
    bridge = TrackerBridge(trackers)
    faults = run_dir / "faults"
    scenario_fault = (FaultInjector(state_file=faults / "fault.json", **scenario.fault)
             if scenario is not None and scenario.fault and cfg["inject"] else None)
    crashes = []
    if scenario is not None and scenario.crash and cfg["inject"]:
        crashes.append(CrashInjector(state_file=faults / "crash.json", kind="exception", **scenario.crash))
    if cfg.get("crash"):
        who, step = cfg["crash"].split(":")
        crashes.append(CrashInjector(state_file=faults / "crash-arg.json", agent=who, at_step=int(step)))
    if cfg.get("kill"):
        who, step = cfg["kill"].split(":")
        crashes.append(CrashInjector(state_file=faults / "kill.json", agent=who, at_step=int(step), kind="kill"))
    agent_trackers: dict[str, AgentTracker] = {}  # by agent; ``trackers`` follows each task's current agent

    def make_agent(tid: str, agent_id: str, model, observer) -> tuple[object, AgentTracker]:
        """An agent for task ``tid`` and its Part 1 tracker. ``agent_id`` is the task id, except for an agent that
        takes the task over in a handoff; its log is then ``states.<agent_id>.jsonl``."""
        artifact_dir = run_dir / "agents" / tid
        agent = build_agent(workdirs[tid], model_name=model_name, model=model,
                            trajectory_path=artifact_dir / "trajectory.json", **agent_kwargs)
        log = artifact_dir / ("states.jsonl" if agent_id == tid else f"states.{agent_id}.jsonl")
        tracker = AgentTracker(agent_id, tid, sink=manager.ingest, log_path=log, observer=observer,
                               token_source=agent_token_source(agent), static_metrics=dag_metrics(deps, tid))
        agent.env = RecordingEnvironment(agent=agent, tracker=tracker, **agent.env.config.model_dump())
        agent_trackers[agent_id] = tracker
        return agent, tracker

    def replacement_model(task: str):
        """The model of an agent that took ``task`` over: the task's script (it continues the handed-over
        conversation), without the outage of the agent it replaced unless that outage is sticky. None: the run's
        model."""
        if scenario is None:
            return None
        model = scenario.models(ts, run_dir / "coordination")[task]
        model.pace_s, model.tokens_per_step = models[task].pace_s, models[task].tokens_per_step
        if scenario.outage and scenario.outage.get("sticky") and scenario.outage["agent"] == task and cfg["inject"]:
            model.fail_from = int(scenario.outage["from_step"])
        return model

    class _Workers:
        """Agents that take over a task in a handoff (``RecoveryController.report_crash``)."""

        def hire(self, task: str, worker: str, wire) -> object:
            agent, tracker = make_agent(task, worker, replacement_model(task), WorkspaceObserver(workdirs[task]))
            agent.extra_template_vars |= {"task": arcade_prompt(ts, task, workdirs[task])}
            wire(agent)
            for crash in crashes:
                if crash.agent == task:
                    agent.step_hooks.insert(0, crash.hook)
            agent.step_hooks.append(tracker.on_step)
            return agent

        def release(self, task: str, worker: str, reason: str) -> None:
            agent_trackers[worker].release(reason=reason)

        def begin(self, task: str, worker: str) -> None:
            trackers[task] = agent_trackers[worker]  # the bridge and the token count follow the task's agent
            trackers[task].begin({"mode": "arcade", "strategy": strategy, "trigger": "handoff"})

    controller = RecoveryController(run_dir, TESTBED, ts.base_commit, manager=manager, run_id=run_id, verifier=verifier,
                                    strategy=strategy, verification=cfg["verification"], on_state=bridge,
                                    on_files_changed=bridge.absorb,
                                    publish_hooks=[scenario_fault.before_publish] if scenario_fault else (),
                                    checkpoint_policy=cfg.get("checkpoint_policy", "every_step"),
                                    checkpoint_budget=cfg.get("checkpoint_budget", 0.05),
                                    # Part 1's live token count, the same figure the manager receives
                                    work_source=lambda a: trackers[a].token_source()["tokens"]["total_tokens"],
                                    workers=_Workers() if cfg.get("handoff", True) else None)
    if resume:
        workdirs = {tid: run_dir / "workspaces" / tid for tid in ids}
    else:
        workdirs = {tid: create_worktree(run_dir / "workspaces" / tid, ts.base_commit) for tid in ids}
    created = list(workdirs.values())
    schedule = None
    clock = time.perf_counter()
    try:
        agents, loaded = {}, {}
        state_file = run_dir / "recovery" / "state.json"
        saved = json.loads(state_file.read_text())["slots"] if resume and state_file.is_file() else {}
        for tid in ids:
            artifact_dir = run_dir / "agents" / tid
            artifact_dir.mkdir(parents=True, exist_ok=resume)
            observer = (_observer_with_base_baseline(workdirs[tid], ts.base_commit, run_dir / "recovery")
                        if resume else WorkspaceObserver(workdirs[tid]))
            worker = (saved.get(tid) or {}).get("worker") or tid  # after a handoff: the agent that took over
            model = models[tid] if models is not None else None
            agent, trackers[tid] = make_agent(tid, worker, model if worker == tid else replacement_model(tid),
                                              observer)
            if resume:
                # Agents that handed this task over keep their logs; the manager may be one event ahead of them too.
                for gone in [tid] + [h["to"] for h in (saved.get(tid) or {}).get("handoffs", [])]:
                    if gone != worker:
                        _restore_tracker_log(artifact_dir / ("states.jsonl" if gone == tid else f"states.{gone}.jsonl"),
                                             [e for e in accepted if e["agent_id"] == gone])
                log = trackers[tid].log_path
                _restore_tracker_log(log, [e for e in accepted if e["agent_id"] == worker])
                _seed_tracker(trackers[tid], log)
                loaded[tid] = _load_agent(agent, artifact_dir)
                agent.extra_template_vars |= {"task": arcade_prompt(ts, tid, workdirs[tid])}
            controller.attach(tid, agent, workdirs[tid])
            for crash in crashes:
                if crash.agent == tid:
                    agent.step_hooks.insert(0, crash.hook)  # before the controller's checkpoint: a mid-step crash
            agent.step_hooks.append(trackers[tid].on_step)
            agents[tid] = agent
        how = {tid: "fresh" for tid in ids}
        if resume:
            controller.load_state()
            for tid in ids:
                if not loaded[tid]:
                    controller.slots[tid].ckpt_count = 0  # no conversation on disk: start that agent over
            how = controller.prepare_resume()
        if cfg.get("fault"):
            view = create_worktree(run_dir / "workspaces" / "fault-integration", ts.base_commit)
            created.append(view)
            target = ArcadeTarget(integration_dir=str(view), write_mode="working_tree",
                                  scratch_dir=str(run_dir / "fault" / "scratch"), python=str(VENV_BIN / "python"),
                                  controller=controller, deps=deps, build_dir=str(run_dir / "fault" / "build"))
            target.refresh()
            schedule = FaultSchedule(target, fault_spec.load(cfg["fault"], cfg["taskset"]), run_dir / "fault",
                                     taskset=cfg["taskset"], interval_s=cfg["fault_interval_s"],
                                     time_scale=cfg["fault_time_scale"]).start()
        barrier = threading.Barrier(len(ids))

        def execute(tid: str) -> dict:
            barrier.wait(timeout=30)
            start, timer, error = time.time(), time.perf_counter(), None
            trackers[tid].begin({"mode": "arcade", "strategy": strategy, "resumed": how[tid] if resume else False})
            try:
                result = controller.run_agent(tid, arcade_prompt(ts, tid, workdirs[tid]),
                                              resume=resume and how[tid] != "fresh")
            except Exception as exc:  # noqa: BLE001
                result, error = {"exit_status": type(exc).__name__}, repr(exc)
            agent, tracker = controller.slots[tid].agent, trackers[tid]  # after a handoff: the agent that took over
            tracker.finish(exit_status=result.get("exit_status", ""), error=error)  # no-op if already done
            commands = agent.env.commands
            metrics = command_metrics(commands, agent.step_log)
            stats = controller.summary()["agents"][tid] | {"external_changes": bridge.external_summary(tid)}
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
                "commands": commands, "metrics": metrics, "recovery": stats, "tracking": tracker.summary(),
                "agent_ids": [tid] + [h["to"] for h in stats["handoffs"]],
                "artifacts": {"trajectory": "trajectory.json", "patch": "agent.patch", "states": "states.jsonl",
                              "states_after_handoff": [f"states.{h['to']}.jsonl" for h in stats["handoffs"]]},
            }

        agent_clock = time.perf_counter()
        out: dict[str, dict] = {}
        threads = [threading.Thread(target=lambda t=tid: out.__setitem__(t, execute(t)), name=f"agent-{tid}")
                   for tid in ids]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        if schedule is not None:
            fault_summary = schedule.stop()
            controller.drain()  # an injected version may still be under verification
        controller.stop()
        records = {tid: out[tid] for tid in ids}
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
        integration = controller.exchange.integrate(ids, sinks(ts), final, latest=controller.latest_versions())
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
            "deps_mode": "none", "scripted": scripted is not None, "scenario": scripted, "strategy": strategy,
            "verification": cfg["verification"], "resumed": how if resume else None,
            "started_at": cfg["started_at"], "parallel_agent_wall_time_s": parallel_wall,
            "total_wall_time_s": round(time.perf_counter() - clock, 3),
            "tokens": summarize_tokens([r["tokens"] for r in records.values()]),
            "cost_usd": round(sum(r["cost_usd"] for r in records.values()), 6),
            "agents": records,
            "integration": {"applicable": True, **integration},
            "contention": contention_metrics(records, "arcade"),
            "final_tests": final_tests,
            "tasks_passed": sum(t["pass"] for t in final_tests.values()),
            "pass": all(t["pass"] for t in final_tests.values()),
            "recovery": {k: summary[k] for k in ("strategy", "verification", "faults", "latest_versions",
                                                 "blocked_versions", "verify_errors", "checkpoint_ms",
                                                 "restore_ms", "checkpoint_policy", "checkpoint_schedule")}
                        | {"verifications": verifier.history,
                           "plans": [r["plan"] for r in summary["recoveries"] if "plan" in r],
                           "injected": [i.record for i in ([scenario_fault] if scenario_fault else []) + crashes if i.fired]},
            "fault": None if schedule is None else fault_summary | {"injections": controller.injections},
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
        if schedule is not None:
            schedule.stop()
        controller.stop()
        if not keep_workspace:
            for workdir in reversed(created):
                remove_worktree(workdir)
            for leftover in (run_dir / "verify").glob("*") if (run_dir / "verify").is_dir() else []:
                remove_worktree(leftover)
            controller.cleanup_refs()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--step-limit", type=int, default=50)
    parser.add_argument("--cost-limit", type=float, default=3.0, help="Per agent")
    parser.add_argument("--keep-workspace", action="store_true")
    parser.add_argument("--scripted", choices=sorted(SCENARIOS) + sorted(WORKLOADS),
                        help="Zero-cost scripted scenario; no API calls")
    parser.add_argument("--strategy", default="arcade", choices=sorted(RECOVERY_STRATEGIES))
    parser.add_argument("--verification", default="gate", choices=["gate", "optimistic"])
    parser.add_argument("--verify", default=None,
                        help="Comma-separated agents whose publishes are verified (default: all, or the scenario's)")
    parser.add_argument("--no-inject", action="store_true", help="Run the scenario without its fault (reference)")
    parser.add_argument("--no-handoff", action="store_true",
                        help="An agent whose crash restarts are used up exits; its task is not handed off")
    parser.add_argument("--crash", default=None, metavar="AGENT:STEP",
                        help="Crash that agent in-process at that step (recovered by the strategy)")
    parser.add_argument("--kill", default=None, metavar="AGENT:STEP",
                        help="Kill the whole process at that agent's step (test --resume)")
    parser.add_argument("--fault", default=None, metavar="ID",
                        help="Run one of arcade_faults' faults (or 'none', a probed control) on ARCADE")
    parser.add_argument("--fault-interval", type=float, default=5.0, help="Probe interval in seconds")
    parser.add_argument("--fault-time-scale", type=float, default=1.0, help="Scales the fault's waits and timeouts")
    parser.add_argument("--pace", type=float, default=0.0, help="Scripted agents wait this long before each step")
    parser.add_argument("--checkpoint-policy", default="every_step",
                        help="every_step (default), interval:<k>, or a budgeted policy: priority, fifo, most_unsaved")
    parser.add_argument("--checkpoint-budget", type=float, default=0.05,
                        help="Budgeted policies: snapshot seconds per wall-clock second, for all agents together")
    parser.add_argument("--run-dir", type=Path, default=None)
    parser.add_argument("--resume", type=Path, default=None, metavar="RUN_DIR",
                        help="Continue a run whose process died")
    args = parser.parse_args()
    if args.resume is not None:
        r = run_arcade(resume=True, run_dir=args.resume, keep_workspace=args.keep_workspace)
    else:
        r = run_arcade(model_name=args.model, step_limit=args.step_limit, cost_limit=args.cost_limit,
                       keep_workspace=args.keep_workspace, scripted=args.scripted, strategy=args.strategy,
                       verification=args.verification,
                       verify=set(args.verify.split(",")) if args.verify else None,
                       inject=not args.no_inject, kill=args.kill, crash=args.crash, handoff=not args.no_handoff,
                       run_dir=args.run_dir,
                       fault=args.fault,
                       fault_interval_s=args.fault_interval, fault_time_scale=args.fault_time_scale,
                       scripted_pace_s=args.pace, checkpoint_policy=args.checkpoint_policy,
                       checkpoint_budget=args.checkpoint_budget)
    rb = {a: rec["recovery"]["rollbacks"] for a, rec in r["agents"].items()}
    label = "/".join(x for x in ("arcade", r["scenario"], r["strategy"]) if x)
    print(f"[{label}] pass={r['pass']} tasks={r['tasks_passed']}/4 faults={r['recovery']['faults']} "
          f"rollbacks={rb} resumed={r['resumed']} wall={r['parallel_agent_wall_time_s']}s cost=${r['cost_usd']}\n"
          f"-> {r['run_dir']}/result.json")


if __name__ == "__main__":
    main()
