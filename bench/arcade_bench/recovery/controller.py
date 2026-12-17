"""RecoveryController: the Part 3 runtime for the threaded parallel harness.

One controller serves every agent in a run. It plugs into the harness at three points.

1. ``InstrumentedAgent.step_hooks``. Before every step, in the agent's own thread, the hook:
   * applies pending recovery (restore a checkpoint and/or append an ``ARCADE recovery:`` notice);
   * waits while the agent is *held* behind an upstream fix;
   * takes a step-boundary checkpoint: every step by default, or when the checkpoint scheduler grants one
     under a budget (``checkpoint_policy``; see ``ckpt_schedule.py``).
   Steps are the natural unit, because between steps the conversation ends with complete tool results and
   no command is writing files. Every publish also gets a checkpoint right after it, so a crash restores
   an agent to *after* its last publish and never cascades to the consumers of that publish.
2. The agent's environment. ``ExchangeEnvironment`` routes ``arcade-publish`` and ``arcade-pull <TASK>`` to
   :meth:`publish` and :meth:`pull`. The manager tracks publications and reads. Their corresponding
   events in the :class:`EventLog` combine with checkpoints and faults for the planner.
3. :meth:`run_agent` replaces ``agent.run``. When an agent submits, its thread *parks* instead of exiting,
   because a later fault can reopen a finished task. An exception escaping the agent is an in-process
   crash: the strategy's crash planner restores it and it continues. The run ends once every agent is
   parked with nothing pending.

Faults come from the verifier or from :meth:`report_fault`. The verifier runs on a background worker,
*outside* the lock, so grading never stalls other agents.
- ``verification="gate"`` (default): a pull waits for a scheduled check on the newest version.
  Selective verification scenarios can share explicitly unchecked versions.
- ``verification="optimistic"``: versions are pullable at once. A failed verification then triggers
  recovery after consumers may already have built on the version.

The recovery strategy (``strategy``) picks the semantic and crash planners from
``baselines.RECOVERY_STRATEGIES``. ``"arcade"`` is ours; the others exist for comparison.

Durability: every mutation rewrites ``recovery/state.json`` atomically, and every agent step saves the
trajectory, ``steps.json`` and ``commands.json``. After the whole process dies, :meth:`load_state` and
:meth:`prepare_resume` rebuild the run and restore every unfinished agent to its latest checkpoint
(``run_arcade --resume``).

Two callbacks connect the run to Part 1 (``tracking.py``): ``on_state(agent, state, details)`` and
``on_files_changed(agent, reason)``, for files a pull or a restore writes outside the agent's own commands.

Slots and agents. A slot is one task's runtime: its worktree, checkpoints, conversation and exchange identity.
Slot ids are task ids, and every event in the :class:`EventLog` is keyed by slot. Part 2's manager keys agents
and tasks separately, so each slot also records the manager agent working on it (``_Slot.worker``). It is the
slot id until a *handoff*: an agent that cannot continue (its crash restarts are used up) hands its task, with
the checkpoint the crash planner chose, to a new agent through the manager's two-phase transfer
(:meth:`report_crash`, ``workers``). Calls to the manager translate slot ids with :meth:`_who`.
"""

from __future__ import annotations

import json
import os
import queue
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field
from functools import partial
from pathlib import Path
from typing import Protocol

from minisweagent.exceptions import FormatError, InterruptAgentFlow

from ..manager import AgentManager
from .baselines import RECOVERY_STRATEGIES
from .checkpoint import GitCheckpointStore, commit_with_file, delete_refs, git, git_run
from .ckpt_schedule import BUDGETED, CheckpointScheduler, Weights
from .environment import ExchangeEnvironment, _obs
from .events import Checkpoint, Event, FaultKind, Publish, Pull, RollbackPlan
from .exchange import GitExchange
from .log import EventLog
from .planner import FIX_FORWARD, plan_semantic

# on_state(agent_id, state, details): running | pulling | held | parked | exited
StateCallback = Callable[[str, str, dict], None]
# on_files_changed(agent_id, reason): "pull" or "restore" wrote files outside the agent's own commands
FilesChangedCallback = Callable[[str, str], None]
# publish hook (agent_id, nth_publish, worktree), called right before the snapshot (fault injection)
PublishHook = Callable[[str, int, Path], object]

WAITING_STATES = ("pulling", "held", "parked")


class WorkerPool(Protocol):
    """Builds the agents that take over tasks in a handoff (``run_arcade`` supplies one)."""

    def hire(self, task: str, worker: str, wire: Callable[[object], None]) -> object:
        """A new agent ``worker`` for ``task``, with its own Part 1 tracker, which stays silent until
        :meth:`begin`. Call ``wire(agent)`` where the controller's hooks belong, after the environment is set up."""

    def release(self, task: str, worker: str, reason: str) -> None:
        """Part 1: end ``worker``'s open state without finishing the task (it hands the task over)."""

    def begin(self, task: str, worker: str) -> None:
        """Part 1: ``worker`` starts working on ``task``, and from now on reports the task's states."""


def _step_tokens(agent) -> int:
    return sum(s.get("input_tokens", 0) + s.get("output_tokens", 0) for s in getattr(agent, "step_log", []))


def _message_tokens(message: dict) -> int:
    usage = ((message.get("extra") or {}).get("response") or {}).get("usage") or {}
    return int(usage.get("prompt_tokens") or 0) + int(usage.get("completion_tokens") or 0)


def write_json(path: Path, value) -> None:
    """Atomic write: a reader (or a resumed process) never sees a half-written file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(value, indent=1, default=str))
    os.replace(tmp, path)


# A rollback truncates the conversation and resets the files, so it goes first. An injected change is merged
# into whatever the rollback left, and notices come last so that nothing erases them.
DIRECTIVE_ORDER = {"rollback": 0, "absorb": 1}


@dataclass
class _Slot:
    agent_id: str
    agent: object
    worktree: Path
    state: str = "new"
    directives: list[tuple[str, dict]] = field(default_factory=list)
    ckpt_count: int = 0
    steps_since_ckpt: int = 0
    ckpt_this_step: bool = False
    ckpt_time_s: float = 0.0  # spent taking checkpoints
    ckpt_by_reason: dict[str, int] = field(default_factory=dict)
    saved_tokens: float = 0.0  # the agent's tokens at its last checkpoint or restore (unsaved work starts here)
    saved_steps: int = 0  # len(step_log) at that point
    # Unsaved tokens integrated over the agent's working time: what a crash at a random moment would lose.
    exposure: float = 0.0  # token-seconds
    active_s: float = 0.0
    max_unsaved: float = 0.0
    _exp_t: float = 0.0
    _exp_u: float = 0.0
    _exp_on: bool = False
    publishes: int = 0
    rollbacks: int = 0
    discarded_steps: int = 0
    discarded_tokens: int = 0
    crashes: int = 0
    restarts: int = 0
    notices: list[str] = field(default_factory=list)
    wait_s: dict[str, float] = field(default_factory=dict)
    resumed_parked: bool = False
    worker: str = ""  # the manager's agent working on this slot's task: the slot id, until a handoff
    handoffs: list[dict] = field(default_factory=list)
    crash_base: int = 0  # crashes before the current worker took over (each worker gets its own restarts)
    _since: float = 0.0

    def to_state(self) -> dict:
        return {
            "directives": [[k, {**p, "checkpoint": asdict(p["checkpoint"])} if "checkpoint" in p else p]
                           for k, p in self.directives],
            **{k: getattr(self, k) for k in ("ckpt_count", "publishes", "rollbacks", "discarded_steps",
                                             "discarded_tokens", "crashes", "restarts", "notices", "wait_s",
                                             "ckpt_time_s", "ckpt_by_reason", "exposure", "active_s",
                                             "max_unsaved", "worker", "handoffs", "crash_base")},
        }

    def load_state(self, s: dict) -> None:
        self.directives = [(k, {**p, "checkpoint": Checkpoint(**p["checkpoint"])} if "checkpoint" in p else p)
                           for k, p in s["directives"]]
        for k in ("ckpt_count", "publishes", "rollbacks", "discarded_steps", "discarded_tokens", "crashes",
                  "restarts", "notices", "wait_s"):
            setattr(self, k, s[k])
        self.ckpt_time_s = float(s.get("ckpt_time_s", 0.0))  # absent in runs saved before checkpoint scheduling
        self.ckpt_by_reason = dict(s.get("ckpt_by_reason", {}))
        self.exposure = float(s.get("exposure", 0.0))
        self.active_s = float(s.get("active_s", 0.0))
        self.max_unsaved = float(s.get("max_unsaved", 0.0))
        self.worker = s.get("worker") or self.agent_id  # absent before handoffs existed
        self.handoffs = list(s.get("handoffs", []))
        self.crash_base = int(s.get("crash_base", 0))


class RecoveryController:
    def __init__(self, run_dir: Path, repo: Path, base_commit: str, *, manager: AgentManager, run_id: str = "run",
                 verifier=None, strategy: str = "arcade", producer_policy: str = FIX_FORWARD,
                 verification: str = "gate", checkpoint_every: int = 1, wait_timeout_s: float = 900.0,
                 max_crash_restarts: int = 2, on_state: StateCallback | None = None,
                 on_files_changed: FilesChangedCallback | None = None,
                 publish_hooks: Iterable[PublishHook] = (), checkpoint_policy: str = "every_step",
                 checkpoint_budget: float = 0.05, checkpoint_burst_s: float = 1.0,
                 checkpoint_weights: Weights = Weights(),
                 work_source: Callable[[str], float] | None = None,
                 workers: WorkerPool | None = None, max_handoffs: int = 1) -> None:
        if strategy not in RECOVERY_STRATEGIES:
            raise ValueError(f"unknown strategy {strategy!r}; choose from {sorted(RECOVERY_STRATEGIES)}")
        if verification not in ("gate", "optimistic"):
            raise ValueError(f"unknown verification mode {verification!r}")
        self.dir = Path(run_dir) / "recovery"
        self.repo = Path(repo)
        self.namespace = f"refs/arcade/{run_id}"
        self.manager = manager
        self.log = EventLog()
        self.store = GitCheckpointStore(self.dir / "checkpoints", namespace=f"{self.namespace}/ckpt")
        self.exchange = GitExchange(self.log, self.repo, base_commit, self.dir / "exchange",
                                    namespace=f"{self.namespace}/pub")
        self.strategy = strategy
        semantic, self.crash_planner = RECOVERY_STRATEGIES[strategy]
        self.semantic_planner = partial(plan_semantic, producer_policy=producer_policy) if strategy == "arcade" \
            else semantic
        self.verifier = verifier
        self.verification = verification
        # Step checkpoints. Required ones (the first, pre-pull, post-publish) are always taken.
        # every_step (default) / interval:<k>: unbudgeted. priority / fifo / most_unsaved: a budget shared by all
        # agents, granted by rank (ckpt_schedule.py; "prioritizing expensive progress").
        self.checkpoint_policy = checkpoint_policy
        self.ckpt_sched: CheckpointScheduler | None = None
        if checkpoint_policy.startswith("interval:"):
            checkpoint_every = int(checkpoint_policy.split(":", 1)[1])
        elif checkpoint_policy in BUDGETED:
            self.ckpt_sched = CheckpointScheduler(checkpoint_policy, budget=checkpoint_budget,
                                                  burst_s=checkpoint_burst_s, weights=checkpoint_weights)
        elif checkpoint_policy != "every_step":
            raise ValueError(f"unknown checkpoint policy {checkpoint_policy!r}")
        self.checkpoint_every = max(1, checkpoint_every)
        # Tokens an agent has spent so far. Part 1's tracker in run_arcade; the agent's own step log otherwise.
        self.work_source = work_source
        self.wait_timeout_s = wait_timeout_s
        self.max_crash_restarts = max_crash_restarts
        self.workers = workers  # None: an agent whose restarts are used up exits, and its task is abandoned
        # Handoffs per task. When every agent fails on a task (an outage of the model itself, or a task that
        # breaks it), handing it on again would never end: past this many, the last agent exits.
        self.max_handoffs = max_handoffs
        self.on_state = on_state
        self.on_files_changed = on_files_changed
        self.publish_hooks = list(publish_hooks)
        self.slots: dict[str, _Slot] = {}
        self.records: list[dict] = []
        self.verify_errors: list[str] = []
        self._cv = threading.Condition(threading.RLock())
        self._verifying: set[str] = set()
        self.injections: list[dict] = []  # outside changes (fault injection) and their merges into worktrees
        self._view: tuple[tuple | None, str] = (None, "")  # (visible versions, their merge)
        self._queue: queue.Queue = queue.Queue()
        self._worker: threading.Thread | None = None

    # ---- wiring ------------------------------------------------------------------------------
    def attach(self, agent_id: str, agent, worktree: Path) -> None:
        """Register an ``InstrumentedAgent`` (or any agent with ``step_hooks``) and wrap its environment."""
        slot = _Slot(agent_id, agent, Path(worktree), worker=agent_id)
        self.slots[agent_id] = slot
        self._wire(slot, agent)

    def _wire(self, slot: _Slot, agent) -> None:
        agent.step_hooks.append(lambda _agent, _step: self._before_step(slot))
        agent.env = ExchangeEnvironment(agent.env, self, slot.agent_id)
        self._persist_steps(agent)

    def _who(self, slot_id: str) -> str:
        """The manager's agent working on a slot (the slot id itself, until a handoff)."""
        slot = self.slots.get(slot_id)
        return slot.worker if slot is not None and slot.worker else slot_id

    def _seat(self, worker: str) -> str:
        """The slot a manager agent works on: the inverse of :meth:`_who`."""
        return next((a for a, s in self.slots.items() if s.worker == worker), worker)

    @staticmethod
    def _persist_steps(agent) -> None:
        """Save ``steps.json`` / ``commands.json`` next to the trajectory whenever mini-swe-agent saves it.

        The trajectory itself is written atomically too. mini-swe-agent truncates the file before writing it, so
        a process killed in between would leave an empty trajectory that the resume cannot read.
        """
        output = getattr(agent.config, "output_path", None)
        if output is None:
            return
        folder = Path(output).parent
        original = agent.save

        def save(path, *extra):
            out = original(None, *extra)  # serialize only
            if path:
                write_json(path, out)
            write_json(folder / "steps.json", getattr(agent, "step_log", []))
            write_json(folder / "commands.json", getattr(agent.env, "commands", []))
            return out

        agent.save = save

    def _set_state(self, slot: _Slot, state: str, details: dict | None = None) -> None:
        if slot.state == state:
            return
        now = time.monotonic()
        if slot.state in WAITING_STATES:
            slot.wait_s[slot.state] = round(slot.wait_s.get(slot.state, 0.0) + now - slot._since, 3)
        slot.state, slot._since = state, now
        if self.ckpt_sched is not None and state in ("held", "parked", "exited"):
            self.ckpt_sched.withdraw(slot.agent_id)  # not working, so not accruing work to save
        self._track(slot)
        if self.on_state is not None:
            self.on_state(slot.agent_id, state, details or {})

    # ---- the step hook -----------------------------------------------------------------------
    def _before_step(self, slot: _Slot) -> None:
        with self._cv:
            if self._apply_directives(slot):
                # Save before the hold releases the lock. Other agents write state.json while this one waits,
                # and that state already records the rollback.
                self._save_slot(slot)
            self._wait_while_held(slot)
            self._apply_directives(slot)  # a newer fault may have arrived while held
            self._reopen_if_exited(slot.agent)
            self._set_state(slot, "running")
            self._track(slot)  # the step that just ended added to the unsaved work
            slot.steps_since_ckpt += 1
            if slot.ckpt_count == 0:
                slot.ckpt_this_step = True
            elif self.ckpt_sched is None:
                slot.ckpt_this_step = slot.steps_since_ckpt >= self.checkpoint_every
            else:
                slot.ckpt_this_step = self.ckpt_sched.offer(slot.agent_id, *self._unsaved(slot))
            if slot.ckpt_this_step:
                self._checkpoint(slot, "init" if slot.ckpt_count == 0 else "step")
            self._save_slot(slot)

    def _save_slot(self, slot: _Slot) -> None:
        """The conversation first, then the controller state.

        state.json is therefore never ahead of the trajectory: a recovery it records as applied is visible in
        the conversation too. If the process dies between the two writes, the directive is simply applied
        again, which is idempotent.
        """
        slot.agent.save(getattr(slot.agent.config, "output_path", None))
        self._persist()

    def _tokens(self, slot: _Slot) -> float:
        return float(self.work_source(slot.agent_id)) if self.work_source is not None else float(_step_tokens(slot.agent))

    def _unsaved(self, slot: _Slot) -> tuple[float, float, int]:
        """Tokens, working seconds and steps spent since the agent's last checkpoint or restore."""
        steps = getattr(slot.agent, "step_log", [])[slot.saved_steps:]
        return (max(0.0, self._tokens(slot) - slot.saved_tokens), sum(s.get("wall_time_s", 0.0) for s in steps),
                len(steps))

    def _mark_saved(self, slot: _Slot) -> None:
        slot.saved_tokens = self._tokens(slot)
        slot.saved_steps = len(getattr(slot.agent, "step_log", []))
        self._track(slot)

    def _track(self, slot: _Slot) -> None:
        """Integrate the agent's unsaved tokens over the time it is running (not waiting, held or parked).

        Unsaved work changes at step boundaries, checkpoints and restores, and is constant in between. The step in
        flight is not counted, as in ``ckpt_sim.py``. ``exposure / active_s`` is the expected loss if the agent
        crashed at a random moment while it was working.
        """
        now = time.monotonic()
        if slot._exp_on:
            slot.exposure += slot._exp_u * (now - slot._exp_t)
            slot.active_s += now - slot._exp_t
        slot._exp_t, slot._exp_on = now, slot.state == "running"
        slot._exp_u = self._unsaved(slot)[0]
        slot.max_unsaved = max(slot.max_unsaved, slot._exp_u)

    def _checkpoint(self, slot: _Slot, reason: str) -> Checkpoint:
        """``pre-pull`` excludes the in-flight assistant message (its actions have not run yet).

        ``post-publish`` includes it. On a restore, its missing tool results are filled in
        (:meth:`_close_dangling`), so the agent does not publish again.
        """
        agent = slot.agent
        inflight = agent.messages[-1] if reason == "pre-pull" else {}
        ckpt_id = f"c{slot.ckpt_count:03d}"
        slot.ckpt_count += 1
        slot.steps_since_ckpt = 0
        t0 = time.perf_counter()
        tree = self.store.snapshot(slot.agent_id, slot.worktree, ckpt_id)
        took = time.perf_counter() - t0
        slot.ckpt_time_s += took
        slot.ckpt_by_reason[reason] = slot.ckpt_by_reason.get(reason, 0) + 1
        self._mark_saved(slot)
        if self.ckpt_sched is not None:
            self.ckpt_sched.charge(slot.agent_id, took, required=reason != "step")
        return self.log.record_checkpoint(
            slot.agent_id, ckpt_id, msg_index=len(agent.messages) - (1 if inflight else 0),
            n_calls=agent.n_calls - (1 if inflight else 0),
            cost=agent.cost - float((inflight.get("extra") or {}).get("cost", 0.0)),
            tokens=_step_tokens(agent), tree=tree, reason=reason,
        )

    def _apply_directives(self, slot: _Slot) -> bool:
        """Rollbacks first, then injected changes, then notices. Returns whether anything was applied.

        A rollback truncates the conversation, so a notice delivered before it would be erased. One example
        is a fix-forward request that was pending when the process died, followed by the restart's own
        restore.
        """
        applied = bool(slot.directives)
        while slot.directives:
            pending, slot.directives = slot.directives, []
            for kind, payload in sorted(pending, key=lambda d: DIRECTIVE_ORDER.get(d[0], len(DIRECTIVE_ORDER))):
                if kind == "rollback":
                    self._rollback(slot, payload["checkpoint"], payload.get("notice"), payload.get("kind", "rollback"))
                elif kind == "absorb":
                    self._absorb(slot, payload, notify=True)
                else:
                    self._reopen_if_exited(slot.agent)
                    self._append_notice(slot, payload["kind"], payload["text"])
        return applied

    def _rollback(self, slot: _Slot, ckpt: Checkpoint, notice: str | None, kind: str) -> None:
        agent = slot.agent
        discarded = agent.messages[ckpt.msg_index:]
        self.store.archive_discarded(slot.agent_id, ckpt.id, discarded)
        self.store.restore(slot.worktree, ckpt.tree)
        if self.on_files_changed is not None:
            self.on_files_changed(slot.agent_id, "restore")
        agent.messages = agent.messages[: ckpt.msg_index]
        self._close_dangling(agent, "This command completed before ARCADE restored your run to this point.")
        # n_calls and cost are not rewound: discarded steps were really spent. They count against the agent's
        # limits, and Part 1's cumulative model_calls / cost metrics never go backwards.
        retracted = self.log.retract_after(slot.agent_id, ckpt.seq)  # includes the in-flight step
        self._retract_exchange(retracted)
        self._mark_saved(slot)  # the work since the checkpoint is gone, so nothing is unsaved
        if self.ckpt_sched is not None:
            self.ckpt_sched.withdraw(slot.agent_id)
        slot.rollbacks += 1
        slot.discarded_steps += sum(1 for m in discarded if m.get("role") == "assistant")
        slot.discarded_tokens += sum(_message_tokens(m) for m in discarded if m.get("role") == "assistant")
        if notice:
            self._append_notice(slot, kind, notice)

    def _append_notice(self, slot: _Slot, kind: str, text: str) -> None:
        agent = slot.agent
        agent.add_messages(agent.model.format_message(role="user", content=text, extra={"arcade_notice": kind}))
        slot.notices.append(kind)

    @staticmethod
    def _close_dangling(agent, text: str) -> None:
        """Tool-calling APIs reject an assistant tool call without a result, so add one if it is missing."""
        last = agent.messages[-1] if agent.messages else {}
        actions = (last.get("extra") or {}).get("actions") or []
        if last.get("role") == "assistant" and actions:
            outputs = [_obs(text) for _ in actions]
            agent.add_messages(*agent.model.format_observation_messages(last, outputs, agent.get_template_vars()))

    @classmethod
    def _reopen_if_exited(cls, agent) -> None:
        """Make a submitted (or crashed) conversation continuable: drop ``exit`` and close the submit call."""
        if not agent.messages or agent.messages[-1].get("role") != "exit":
            return
        while agent.messages and agent.messages[-1].get("role") == "exit":
            agent.messages.pop()
        cls._close_dangling(agent, "Recorded. ARCADE reopened this task; see the next message.")

    def _wait_while_held(self, slot: _Slot) -> None:
        deadline = time.monotonic() + self.wait_timeout_s
        while producers := self.manager.recovery_hold(self._who(slot.agent_id)):
            if self.manager.release_recovery_hold(
                self._who(slot.agent_id), exhausted=[p for p in producers if self._gave_up(self._seat(p))],
                interrupted="timed_out" if time.monotonic() > deadline else None,
            ):
                break
            self._set_state(slot, "held", {"waiting_on_agent": ",".join(sorted(self._seat(p) for p in producers)),
                                           "reason": "hold"})
            self._cv.wait(timeout=1.0)

    def _publication(self, version: str) -> Publish:
        return next(p for p in self.log.publishes() if p.version == version)

    def _available(self, producer: str, *, wait_for_latest: bool = True) -> str | None:
        return self.manager.select_version(
            producer, optimistic=self.verification == "optimistic", allow_unchecked=True,
            wait_for_latest=wait_for_latest,
        )

    def _gave_up(self, producer: str) -> bool:
        slot = self.slots[producer]
        pending = any(v.split("@")[0] == producer for v in self._verifying)
        return slot.state == "exited" or (
            slot.state == "parked" and not slot.directives and not self.manager.recovery_hold(self._who(producer))
            and not pending
        )

    @staticmethod
    def _rollback_pending(slot: _Slot) -> bool:
        return any(kind == "rollback" for kind, _ in slot.directives)

    # ---- exchange commands (called from the agent's thread via ExchangeEnvironment) -----------
    def publish(self, agent_id: str) -> dict:
        with self._cv:
            slot = self.slots[agent_id]
            if self._rollback_pending(slot):
                return _obs("ARCADE: a recovery is pending for you, so this publish was ignored. "
                            "Read the next message.", 1)
            slot.publishes += 1
            for hook in self.publish_hooks:
                hook(agent_id, slot.publishes, slot.worktree)
            version, paths = self.exchange.snapshot(agent_id, slot.worktree)
            checked = self._record_publish(agent_id, version, paths)
            self._checkpoint(slot, "post-publish")
            text = f"Published {version}. Files changed from the base commit: {', '.join(paths) or 'none'}."
            if checked:
                text += " It is being verified."
            self._persist()
            self._cv.notify_all()
            return _obs(text)

    def _record_publish(self, agent_id: str, version: str, paths: list[str]) -> bool:
        checked = self.verifier is not None and (
            self.verifier.should_check(agent_id) or self.manager.needs_recovery_verification(self._who(agent_id))
        )
        pub = self.log.record_publish(agent_id, version, paths)
        self.manager.record_publish(self._who(agent_id), version, sequence=pub.seq, paths=paths,
                                    verification_pending=checked)
        if checked:
            self._verifying.add(version)
            self._ensure_worker()
            self._queue.put(version)
        return checked

    def pull(self, agent_id: str, producer: str) -> tuple[dict, list[str]]:
        with self._cv:
            slot = self.slots[agent_id]
            if producer not in self.slots or producer == agent_id:
                valid = ", ".join(sorted(set(self.slots) - {agent_id}))
                return _obs(f"Unknown task {producer!r}. You can pull: {valid}.", 2), []
            deadline = time.monotonic() + self.wait_timeout_s
            while (version := self._available(producer)) is None:
                if self._rollback_pending(slot):
                    self._set_state(slot, "running")
                    return _obs("ARCADE: a recovery is pending for you; pull cancelled. Read the next message.", 1), []
                if self._gave_up(producer) or time.monotonic() > deadline:
                    self._set_state(slot, "running")
                    return _obs(f"No version of {producer} is available: its agent has not published one. "
                                "Continue with other work and try again later.", 1), []
                self._set_state(slot, "pulling", {"waiting_on_agent": producer, "reason": "pull"})
                self._cv.wait(timeout=1.0)
            self._set_state(slot, "running")
            if self._rollback_pending(slot):
                return _obs("ARCADE: a recovery is pending for you; pull cancelled. Read the next message.", 1), []
            if not slot.ckpt_this_step:
                self._checkpoint(slot, "pre-pull")
            changed, conflicts = self.exchange.merge_version(agent_id, producer, version, slot.worktree)
            pull = self.log.record_pull(agent_id, version, self._publication(version).agent)
            self.manager.record_pull(self._who(agent_id), version, sequence=pull.seq)
            if self.on_files_changed is not None:
                self.on_files_changed(agent_id, "pull")
            text = (f"Pulled {version} into your workspace. "
                    f"Files changed: {', '.join(changed) or 'none'}.")
            if conflicts:
                text += (f"\nMERGE CONFLICT in: {', '.join(conflicts)}. Resolve every <<<<<<< ======= >>>>>>> "
                         "block (keep both sides where the changes are independent), then run the tests.")
            self._persist()
            self._cv.notify_all()
            return _obs(text), list(changed)

    # ---- verification (background worker, outside the lock) ----------------------------------
    def _ensure_worker(self) -> None:
        if self._worker is None or not self._worker.is_alive():
            self._worker = threading.Thread(target=self._verify_loop, name="arcade-verifier", daemon=True)
            self._worker.start()

    def _verify_loop(self) -> None:
        while True:
            version = self._queue.get()
            if version is None:
                return
            with self._cv:
                active = {p.version for p in self.log.publishes()}
                if version not in active or version in self.log.blocked:
                    self._verifying.discard(version)
                    self._persist()
                    self._cv.notify_all()
                    continue
                closure = self.exchange.upstream_closure(version)
                commits = {v: self.exchange.commits[v] for v in closure}
                skip = set(self.log.blocked)
            results: list[dict] = []
            error = None
            try:
                verdict = self.verifier.verify(closure, commits, skip, on_result=results.append)
            except Exception as exc:  # noqa: BLE001  (a grading failure must not kill the run)
                verdict = None
                error = repr(exc)
            with self._cv:
                for result in results:
                    self.manager.record_version_result(result["version"],
                                                       outcome="passed" if result["pass"] else "failed",
                                                       detail=result["detail"])
                if error is not None:
                    self.verify_errors.append(f"{version}: {error}")
                    self.manager.record_version_result(version, outcome="error", detail=error)
                elif verdict is not None and verdict[0] != version:
                    self.manager.record_version_result(
                        version, outcome="inconclusive", detail=f"verification stopped at {verdict[0]}")
                self._verifying.discard(version)
                if (verdict is not None and verdict[0] not in self.log.blocked
                        and any(p.version == verdict[0] for p in self.log.publishes())):
                    self.report_fault(verdict[0], detail=verdict[1])
                self._persist()
                self._cv.notify_all()

    def drain(self, timeout_s: float = 300.0) -> bool:
        """Wait until no verification is outstanding. Returns False on timeout."""
        deadline = time.monotonic() + timeout_s
        with self._cv:
            while self._verifying and time.monotonic() < deadline:
                self._cv.wait(timeout=1.0)
            return not self._verifying

    def stop(self) -> None:
        if self._worker is not None and self._worker.is_alive():
            self._queue.put(None)
            self._worker.join(timeout=60)

    # ---- faults ------------------------------------------------------------------------------
    def report_fault(self, version: str, *, detail: str = "") -> RollbackPlan:
        """A published version is wrong. Plan the recovery with the configured strategy and schedule it."""
        with self._cv:
            fault = self.log.record_fault(FaultKind.SEMANTIC, version=version, agent=version.split("@")[0],
                                          detail=detail)
            plan = self.semantic_planner(version, self.log.active(), current_cost=self._costs(), fault=fault)
            self._execute(plan)
            return plan

    def report_crash(self, agent_id: str, error: str = "", *, handoff: bool = False) -> RollbackPlan:
        """Recover a crashed agent with the strategy's crash planner.

        With ``handoff``, the agent cannot continue (its restarts are used up). Its task then goes to a new agent
        (``workers``) through the manager's two-phase transfer, and the checkpoint the planner chose for the
        crashed slot is what the new agent continues from: ``arcade`` hands over the latest one, while
        ``restart_agent`` hands over the first one, so the new agent starts the task over.
        """
        with self._cv:
            slot = self.slots[agent_id]
            transfer = self._request_handoff(slot, error) if handoff else None
            fault = self.log.record_fault(FaultKind.CRASH, agent=agent_id, detail=error)
            try:
                plan = self.crash_planner(agent_id, self.log.active(), current_cost=self._costs(), fault=fault)
                if transfer is not None:
                    self._complete_handoff(slot, transfer, plan.targets[agent_id], error)
            except Exception as exc:
                if transfer is not None:
                    self.manager.cancel_transfer(transfer["transfer_id"], reason=f"handoff failed: {exc!r}"[:300])
                raise
            self._execute(plan, crashed=agent_id, handoff=transfer is not None)
            return plan

    # ---- handoff: a task and its checkpoint go to a new agent (Part 2's transfer protocol) -----------
    def _request_handoff(self, slot: _Slot, error: str) -> dict:
        """Phase 1: a new agent, and the manager's approval. Raises if there is no pool or it is rejected."""
        if self.workers is None:
            raise RuntimeError("no worker pool: the task cannot be handed off")
        if len(slot.handoffs) >= self.max_handoffs:
            raise RuntimeError(f"{slot.agent_id} was already handed off {len(slot.handoffs)} time(s)")
        worker = f"{slot.agent_id}-w{len(slot.handoffs) + 2}"
        self.manager.register_agent(worker)
        transfer = self.manager.request_transfer(
            slot.agent_id, source_agent=slot.worker, target_agent=worker,
            reason=f"{slot.worker} cannot continue ({slot.crashes - slot.crash_base} crashes): {error[:200]}")
        if transfer["status"] != "approved":
            raise RuntimeError(f"transfer of {slot.agent_id} rejected: {transfer['detail']}")
        return transfer

    def _complete_handoff(self, slot: _Slot, transfer: dict, ckpt: Checkpoint, error: str) -> None:
        """Phase 2: the old agent stops, the new one gets the task's conversation, and the manager records the
        handoff. The planned restore (a ``handoff`` directive) then puts the checkpoint's files and conversation
        in place before the new agent's first step."""
        old, worker = slot.agent, transfer["target_agent"]
        files = git(self.repo, "diff", "--name-only", self.exchange.base, ckpt.tree).split()
        record = {"checkpoint": ckpt.id, "tree": ckpt.tree, "reason": ckpt.reason, "workspace": str(slot.worktree),
                  "files": files, "conversation_messages": ckpt.msg_index,
                  "notes": f"{slot.worker} stopped: {error[:200]}"}
        agent = self.workers.hire(slot.agent_id, worker, lambda a: self._wire(slot, a))
        # Nothing is changed before this point. If the manager refuses now, the transfer is cancelled and the old
        # agent exits; its open state has ended, and the task stays unfinished.
        self.workers.release(slot.agent_id, slot.worker, f"handed {slot.agent_id} to {worker}")
        self.manager.complete_transfer(transfer["transfer_id"], handoff=record)
        # From here on the handoff cannot fail. Saving the state is its commit point for a process death: a resume
        # replays the manager's transfer only if state.json names the new agent (run_arcade._replay_manager).
        # The task's history carries over: its conversation (truncated to the checkpoint by the restore), its
        # step log (Part 1's token counts are cumulative per task), and what it has spent against its limits.
        agent.messages = list(old.messages)
        agent.step_log = list(getattr(old, "step_log", []))
        agent.n_calls, agent.cost = old.n_calls, old.cost
        slot.agent = agent
        slot.handoffs.append({"transfer_id": transfer["transfer_id"], "from": slot.worker, "to": worker,
                              "at": time.time(), **record})
        slot.worker, slot.crash_base = worker, slot.crashes
        self._persist()
        self.workers.begin(slot.agent_id, worker)

    def _costs(self) -> dict[str, float]:
        return {a: s.agent.cost for a, s in self.slots.items()}

    @staticmethod
    def _retracted_shares(events: Iterable[Event], *, blocked: Iterable[str] = ()) -> tuple[set[str], list[int]]:
        retracted_versions = set(blocked)
        retracted_pulls = []
        for event in events:
            if isinstance(event, Publish):
                retracted_versions.add(event.version)
            elif isinstance(event, Pull):
                retracted_pulls.append(event.seq)
        return retracted_versions, retracted_pulls

    def _retract_exchange(self, events: Iterable[Event], *, blocked: Iterable[str] = ()) -> None:
        versions, pulls = self._retracted_shares(events, blocked=blocked)
        self.manager.retract_exchange(versions=versions, pulls=pulls, reason="recovery")

    def _execute(self, plan: RollbackPlan, crashed: str | None = None, handoff: bool = False) -> None:
        pulled_bad = {a: sorted({p.version for p in self.log.pulls(a) if p.version in plan.blocked and p.seq > cp.seq})
                      for a, cp in plan.targets.items()}
        at_detection = {a: {"steps": len(getattr(s.agent, "step_log", [])), "cost": round(s.agent.cost, 6),
                            "state": s.state} for a, s in self.slots.items()}
        retracted = self.log.apply_plan(plan)
        versions, pulls = self._retracted_shares(
            (event for events in retracted.values() for event in events), blocked=plan.blocked,
        )
        summary = plan.summary()
        self.manager.apply_recovery(
            sequence=self.log.now, fault={**summary["fault"], "detail": plan.fault.detail},
            targets={self._who(a): cp.id for a, cp in plan.targets.items()},
            fix_forward=[self._who(a) for a in plan.notify],
            holds={self._who(a): [self._who(p) for p in needed] for a, needed in plan.hold.items()
                   if self.slots[a].state != "exited"},
            versions=versions, pulls=pulls,
        )
        for a in plan.order:
            slot = self.slots[a]
            if slot.state == "exited":
                continue
            if a in plan.targets:
                if a == crashed and handoff:
                    kind = "handoff"
                    notice = (f"ARCADE handoff: you are taking over task {a} from another agent, which stopped with "
                              f"an error ({plan.fault.detail[:200]}). Its workspace and conversation were restored "
                              f"to its checkpoint {plan.targets[a].id}, and they are yours now. Continue the task.")
                elif a == crashed:
                    kind = "crash"
                    notice = (f"ARCADE recovery: your run stopped with an error ({plan.fault.detail[:200]}). "
                              "Your workspace and conversation were restored to a checkpoint. Continue.")
                else:
                    kind = "rollback"
                    bad = ", ".join(pulled_bad[a]) or ", ".join(sorted(plan.blocked)) or "an upstream version"
                    notice = (f"ARCADE recovery: {bad} turned out to be faulty or was withdrawn. Your workspace and "
                              "conversation were restored to an earlier checkpoint. Continue your task; pulls now "
                              "return a valid version.")
                slot.directives.append(("rollback", {"checkpoint": plan.targets[a], "notice": notice, "kind": kind}))
            elif a in plan.notify:
                slot.directives.append(("notice", {"kind": "fix_forward", "text": (
                    f"ARCADE recovery: your published version {plan.fault.version} failed verification "
                    f"({plan.fault.detail or 'test failure'}). It was withdrawn. Fix the problem, run the tests, "
                    "and publish again with `arcade-publish`.")}))
        self.records.append({"strategy": self.strategy, "plan": summary, "pulled_bad": pulled_bad,
                             "at_detection": at_detection, "detected_at": time.time()})
        self._persist()
        self._cv.notify_all()

    # ---- outside changes (Michela's fault injection; see fault_target.py) ----------------------
    def visible_versions(self) -> dict[str, str]:
        """Each agent's most recent shareable version for the fault probe.

        The probe can display an older version while a live pull waits for the newest candidate's check.
        """
        with self._cv:
            return {a: version for a in self.slots
                    if (version := self._available(a, wait_for_latest=False)) is not None}

    def integration_view(self, deps: dict[str, list[str]]) -> str:
        """The visible versions of every agent, merged; a version that does not merge cleanly is left out.

        Cached until the set of visible versions changes.
        """
        with self._cv:
            visible = self.visible_versions()
            key = tuple(sorted(visible.items()))
            if key != self._view[0]:
                order = list(self.slots)
                sinks = [a for a in order if not any(a in deps.get(b, ()) for b in order)]
                commit, _ = self.exchange.integrate_commit(order, sinks, latest=visible, skip="all")
                self._view = (key, commit)
            return self._view[1]

    def owners(self, path: str, deps: dict[str, list[str]]) -> list[str]:
        """Who an outside change to ``path`` lands on.

        The most upstream agents that have changed ``path``, in their latest version or in their worktree (work
        in progress); the DAG's sources if nobody has. Agents downstream of an owner get the change through it.
        """
        def upstream(a: str) -> set[str]:
            seen, todo = set(), list(deps.get(a, ()))
            while todo:
                d = todo.pop()
                if d not in seen:
                    seen.add(d)
                    todo.extend(deps.get(d, ()))
            return seen

        def changed(a: str) -> bool:
            version = self.manager.select_version(a, optimistic=True)
            if version is not None and path in self._publication(version).paths:
                return True
            return bool(git_run(self.slots[a].worktree, "status", "--porcelain", "--", path).stdout.strip())

        touched = {a for a in self.slots if changed(a)}
        owners = {a for a in touched if not upstream(a) & touched}
        return sorted(owners or {a for a in self.slots if not deps.get(a)})

    def inject(self, action: dict, apply, *, deps: dict[str, list[str]], build_dir: Path) -> dict:
        """A change made from outside the run to code that agents publish (fault injection).

        For each owner of ``action["file"]`` (see :meth:`owners`), ``apply(directory)`` edits that file as it is in
        the owner's latest unblocked version, or at the base commit if the owner has not published. The change is
        merged into the owner's worktree, and if the owner has published, the result also becomes its next
        version, verified like any publish. (An owner that has not published shares the change with its next
        publish, as part of its own work.) Returns a ``repo_ops.py``-style ``{"status", "detail"}``.
        """
        path = action["file"]
        with self._cv:
            outcomes: dict[str, dict] = {}
            for owner in self.owners(path, deps):
                built_on = self.manager.select_version(owner, optimistic=True)
                base = self.exchange.commits[built_on] if built_on else self.exchange.base
                work = Path(build_dir) / f"{owner}-{len(self.injections)}"
                (work / path).parent.mkdir(parents=True, exist_ok=True)
                original = git_run(self.repo, "show", f"{base}:{path}")
                if original.returncode == 0:
                    (work / path).write_text(original.stdout)
                res = apply(work)
                outcomes[owner] = {"status": res.get("status", "error"), "detail": res.get("detail", ""),
                                   "built_on": built_on}
                if res.get("status") != "applied":
                    continue
                commit = commit_with_file(self.repo, base, path, work / path,
                                          self.dir / "exchange" / f"index-inject-{owner}",
                                          f"arcade: outside change to {path}")
                version = None
                if built_on is not None:
                    version, paths = self.exchange.store_commit(owner, commit)
                    outcomes[owner]["version"] = version
                    outcomes[owner]["verified"] = self._record_publish(owner, version, paths)
                payload = {"base": base, "theirs": commit, "version": version, "file": path}
                slot = self.slots[owner]
                if slot.state == "parked":  # not stepping: merge it now, without waking the agent
                    self._absorb(slot, payload, notify=False)
                elif slot.state != "exited":
                    slot.directives.append(("absorb", payload))
            statuses = {o["status"] for o in outcomes.values()}
            status = ("applied" if "applied" in statuses else "already_applied" if statuses == {"already_applied"}
                      else next((s for s in statuses if s not in ("applied", "already_applied")), "error"))
            entry = {"at": time.time(), "file": path, "type": action.get("type"), "status": status,
                     "outcomes": outcomes}
            self.injections.append(entry)
            self._persist()
            self._cv.notify_all()
            detail = "; ".join(f"{a}: {o.get('version') or ('worktree only' if o['status'] == 'applied' else o['status'])}"
                               + (f" ({o['detail']})" if o["detail"] else "") for a, o in outcomes.items())
            return {"status": status, "detail": detail}

    def _absorb(self, slot: _Slot, payload: dict, notify: bool) -> None:
        """Merge an injected version of this agent's code into its worktree."""
        changed, conflicts = self.exchange.merge_into(slot.worktree, payload["base"], payload["theirs"],
                                                      f"index-absorb-{slot.agent_id}")
        if self.on_files_changed is not None:
            self.on_files_changed(slot.agent_id, "outside_change")
        self.injections.append({"at": time.time(), "absorbed": payload["version"] or payload["file"], "agent": slot.agent_id,
                                "changed": list(changed), "conflicts": list(conflicts)})
        if notify:
            self._reopen_if_exited(slot.agent)
            now = (f" Your latest version is now {payload['version']}." if payload["version"] else "")
            text = (f"ARCADE: {payload['file']} was changed from outside this run.{now} The change was merged into "
                    f"your workspace (files changed: {', '.join(changed) or 'none'}).")
            if conflicts:
                text += (f"\nMERGE CONFLICT in: {', '.join(conflicts)}. Resolve every <<<<<<< ======= >>>>>>> block, "
                         "then run the tests.")
            self._append_notice(slot, "outside_change", text)

    # ---- running an agent --------------------------------------------------------------------
    def run_agent(self, agent_id: str, task: str, *, resume: bool = False) -> dict:
        """``agent.run(task)``, but it parks after submitting and recovers from crashes.

        Call it in the agent's thread. With ``resume=True`` it continues a conversation that
        :meth:`prepare_resume` restored, instead of starting a new one.
        """
        slot = self.slots[agent_id]
        agent = slot.agent
        started = resume
        step_now = not slot.resumed_parked
        result: dict = (agent.messages[-1].get("extra") or {}) if slot.resumed_parked else {}
        while True:
            agent = slot.agent  # a handoff gives the task to a new agent
            if step_now:
                try:
                    result = continue_run(agent) if started else agent.run(task)
                    started = True
                except Exception as exc:  # noqa: BLE001  (an agent "crash": API error, harness bug, injected)
                    started = True
                    with self._cv:
                        slot.crashes += 1
                        # Each agent gets max_crash_restarts restarts; after that, its task is handed off.
                        handoff = slot.crashes - slot.crash_base > self.max_crash_restarts
                        recoverable = slot.ckpt_count > 0 and (not handoff or self.workers is not None)
                        if recoverable:
                            try:
                                self.report_crash(agent_id, repr(exc), handoff=handoff)
                            except Exception:  # noqa: BLE001  (no usable checkpoint or handoff: give up)
                                recoverable = False
                        if not recoverable:
                            # Exit, so that pulls and holds waiting on this agent stop waiting for it.
                            self.manager.release_recovery_hold(self._who(agent_id), interrupted="agent_exited")
                            self._set_state(slot, "exited", {"error": repr(exc)})
                            self._persist()
                            self._cv.notify_all()
                            raise exc
                    continue
            step_now = True
            with self._cv:
                self._set_state(slot, "parked", {"exit_status": result.get("exit_status", "")})
                self._persist()
                self._cv.notify_all()
                deadline = time.monotonic() + self.wait_timeout_s
                while not slot.directives and not self.manager.recovery_hold(self._who(agent_id)) \
                        and not self.quiescent():
                    if time.monotonic() > deadline:
                        break
                    self._cv.wait(timeout=1.0)
                if not slot.directives and not self.manager.recovery_hold(self._who(agent_id)):
                    self._set_state(slot, "exited", {"exit_status": result.get("exit_status", "")})
                    self._persist()
                    self._cv.notify_all()
                    return result
                self._set_state(slot, "running", {"reason": "scheduled recovery"})

    def quiescent(self) -> bool:
        """Every agent is parked or exited, nothing is pending, and no verification is outstanding."""
        with self._cv:
            return not self._verifying and all(
                s.state in ("parked", "exited") and not s.directives and not self.manager.recovery_hold(self._who(a))
                for a, s in self.slots.items())

    # ---- durability and resume ---------------------------------------------------------------
    def _persist(self) -> None:
        write_json(self.dir / "state.json", {
            "strategy": self.strategy, "verification": self.verification,
            "log": self.log.to_state(), "exchange": self.exchange.to_state(),
            "manager_exchange": self.manager.exchange_state(),
            "manager_recovery": self.manager.recovery_state(),
            "slots": {a: s.to_state() for a, s in self.slots.items()},
            "records": self.records, "verifying": sorted(self._verifying),
            "verifier": self.verifier.to_state() if self.verifier is not None else None,
            "verify_errors": self.verify_errors,
        })

    def load_state(self) -> bool:
        """Read ``state.json`` from a run whose process died. Call after every agent is attached."""
        path = self.dir / "state.json"
        if not path.is_file():
            return False
        state = json.loads(path.read_text())
        with self._cv:
            self.log = EventLog.from_state(state["log"])
            self.exchange.log = self.log
            self.exchange.load_state(state["exchange"])
            for a, s in state["slots"].items():
                if a in self.slots:
                    self.slots[a].load_state(s)
            self.records = list(state["records"])
            self.verify_errors = list(state.get("verify_errors", []))
            self._verifying = set(state.get("verifying", []))
            if self.verifier is not None and state.get("verifier"):
                self.verifier.load_state(state["verifier"])
            if "manager_exchange" in state:
                self.manager.restore_exchange(state["manager_exchange"])
            else:
                self._restore_legacy_exchange((state.get("verifier") or {}).get("cache", {}))
            if "manager_recovery" in state:
                self.manager.restore_recovery(state["manager_recovery"])
            else:
                holds = {}
                blocks: dict[str, int] = {}
                for a, saved in state["slots"].items():
                    if saved.get("hold"):
                        producers, since = saved["hold"]
                        holds[a] = dict.fromkeys(producers, since)
                        for producer in producers:
                            blocks[producer] = max(since, blocks.get(producer, 0))
                self.manager.restore_recovery({"holds": holds, "sharing_blocks": blocks})
        return True

    def _restore_legacy_exchange(self, verifications: dict) -> None:
        """Import version records from pre-v2 recovery state."""
        for event in self.log.events:
            if isinstance(event, Publish):
                self.manager.record_publish(self._who(event.agent), event.version, sequence=event.seq,
                                            paths=event.paths, verification_pending=event.version in self._verifying)
            elif isinstance(event, Pull):
                self.manager.record_pull(self._who(event.agent), event.version, sequence=event.seq)
        for version, result in verifications.items():
            if version in self.exchange.commits and version not in self._verifying:
                self.manager.record_version_result(version, outcome="passed" if result["pass"] else "failed",
                                                   detail=result["detail"])
        self._retract_exchange([e for e in self.log.events if e.seq in self.log.retracted],
                               blocked=self.log.blocked)

    def prepare_resume(self) -> dict[str, str]:
        """After the process died: decide, for each agent, how it continues. Returns agent -> how.

        - ``parked``: it had submitted and nothing is pending. It keeps its conversation and parks again.
        - ``fresh``: it never reached its first checkpoint. It starts from the beginning.
        - ``pending``: a recovery was already scheduled for it. The directives run at its next step.
        - ``restored``: anything else. The crash planner restores it to its latest checkpoint, through the
          normal recovery path, so a retracted publish still cascades correctly.
        Verifications that were in flight are queued again.
        """
        how: dict[str, str] = {}
        with self._cv:
            for a, slot in self.slots.items():
                self._mark_saved(slot)  # unsaved work is counted afresh from the resume
                msgs = slot.agent.messages
                submitted = bool(msgs) and msgs[-1].get("role") == "exit" and \
                    (msgs[-1].get("extra") or {}).get("exit_status") == "Submitted"
                if slot.ckpt_count == 0:
                    how[a] = "fresh"
                elif submitted and not slot.directives and not self.manager.recovery_hold(self._who(a)):
                    slot.resumed_parked = True
                    how[a] = "parked"
                elif slot.directives:
                    how[a] = "pending"
                else:
                    slot.restarts += 1
                    self.report_crash(a, "the run's process died and was restarted")
                    how[a] = "restored"
            if self.verifier is not None:
                self._verifying.update(self.manager.unchecked_replacements())
            for version in sorted(self._verifying):
                self._ensure_worker()
                self._queue.put(version)
            self.records.append({"resume": how, "at": time.time()})
            self._persist()
        return how

    # ---- results -----------------------------------------------------------------------------
    def latest_versions(self) -> dict[str, str]:
        """Latest non-withdrawn candidates for final integration and grading."""
        with self._cv:
            return {a: version for a in self.slots
                    if (version := self.manager.select_version(a, optimistic=True)) is not None}

    def summary(self) -> dict:
        with self._cv:
            return {
                "strategy": self.strategy, "verification": self.verification,
                "agents": {a: {"rollbacks": s.rollbacks, "discarded_steps": s.discarded_steps,
                               "discarded_tokens": s.discarded_tokens, "crashes": s.crashes,
                               "restarts": s.restarts, "notices": list(s.notices), "checkpoints": s.ckpt_count,
                               "checkpoints_by_reason": dict(s.ckpt_by_reason),
                               "checkpoint_s": round(s.ckpt_time_s, 4),
                               "unsaved": {"mean_tokens": round(s.exposure / s.active_s, 1) if s.active_s else 0.0,
                                           "max_tokens": round(s.max_unsaved), "active_s": round(s.active_s, 3)},
                               "publishes": s.publishes, "wait_s": dict(s.wait_s), "worker": s.worker,
                               "handoffs": [{k: h[k] for k in ("from", "to", "checkpoint", "files", "transfer_id")}
                                            for h in s.handoffs]}
                           for a, s in self.slots.items()},
                "checkpoint_policy": self.checkpoint_policy,
                "checkpoint_schedule": self.ckpt_sched.stats() if self.ckpt_sched is not None else None,
                "faults": sum(1 for r in self.records if "plan" in r),
                "recoveries": self.records,
                "latest_versions": self.latest_versions(),
                "blocked_versions": sorted(self.log.blocked),
                "verify_errors": list(self.verify_errors),
                "checkpoint_ms": _stats(self.store.snapshot_ms),
                "restore_ms": _stats(self.store.restore_ms),
            }

    def save(self) -> None:
        with self._cv:
            self.dir.mkdir(parents=True, exist_ok=True)
            write_json(self.dir / "events.json", self.log.to_json())
            write_json(self.dir / "summary.json", self.summary())
            self._persist()

    def cleanup_refs(self) -> int:
        """Delete this run's checkpoint and version refs from the testbed repo."""
        return delete_refs(self.repo, self.namespace)


def continue_run(agent) -> dict:
    """``DefaultAgent.run`` without the reset: keep stepping the existing conversation until it exits."""
    while True:
        try:
            agent.step()
            agent.n_consecutive_format_errors = 0
        except FormatError as e:
            agent.cost += e.messages[0].get("extra", {}).get("cost", 0.0)
            agent.n_consecutive_format_errors += 1
            if 0 < agent.config.max_consecutive_format_errors <= agent.n_consecutive_format_errors:
                agent.add_messages(*e.messages, {"role": "exit", "content": "RepeatedFormatError",
                                                 "extra": {"exit_status": "RepeatedFormatError", "submission": ""}})
            else:
                agent.add_messages(*e.messages)
        except InterruptAgentFlow as e:
            agent.add_messages(*e.messages)
        except Exception as e:
            agent.handle_uncaught_exception(e)
            raise
        finally:
            agent.save(agent.config.output_path)
        if agent.messages[-1].get("role") == "exit":
            break
    return agent.messages[-1].get("extra", {})


def _stats(values: list[float]) -> dict:
    if not values:
        return {"n": 0}
    ordered = sorted(values)
    return {"n": len(values), "median": round(ordered[len(ordered) // 2], 2), "max": round(ordered[-1], 2)}
