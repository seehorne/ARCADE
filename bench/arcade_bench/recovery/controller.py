"""RecoveryController: the Part 3 runtime for the threaded parallel harness.

One controller serves every agent in a run. It plugs into the harness at three points.

1. ``InstrumentedAgent.step_hooks``. Before every step, in the agent's own thread, the hook:
   * applies pending recovery (restore a checkpoint and/or append an ``ARCADE recovery:`` notice);
   * waits while the agent is *held* behind an upstream fix;
   * takes a step-boundary checkpoint.
   Steps are the natural unit, because between steps the conversation ends with complete tool results
   and the files are not being written to.
2. The agent's environment. ``ExchangeEnvironment`` routes ``arcade-publish`` and ``arcade-pull <TASK>`` to
   :meth:`publish` and :meth:`pull`. Their record in the :class:`EventLog` is the planner's dependency input.
3. :meth:`run_agent` replaces ``agent.run``. When an agent submits, its thread *parks* instead of exiting,
   because a later fault can reopen a finished task (roll back B after it submitted, or tell A to fix
   forward). An exception escaping the agent is treated as a crash. The agent is restored to its latest
   checkpoint and continues, which never cascades to other agents (see ``plan_crash``). The run ends once
   every agent is parked with nothing pending.

Faults come from ``verifier(controller, publish)``, which runs inside :meth:`publish` before any consumer
can see the new version, or from an explicit :meth:`report_fault` call (for example on a failed
verification result from the Part 2 manager). Each one becomes a :class:`RollbackPlan` from the pure planner.

Two callbacks connect the run to Part 1 (see ``tracking.py``):

* ``on_state(agent, state, details)`` reports running, pulling, held, parked and exited.
* ``on_files_changed(agent, reason)`` fires after a pull or a restore writes into an agent's worktree. Those
  files change outside any of the agent's own commands, so the tracker must not count them as the agent's work.

All state lives behind one re-entrant lock. Agents block on its condition variable while a pull waits for
a version, while held, and while parked.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from minisweagent.exceptions import FormatError, InterruptAgentFlow

from .checkpoint import GitCheckpointStore, delete_refs
from .environment import ExchangeEnvironment, _obs
from .events import Checkpoint, FaultKind, Publish, RollbackPlan
from .exchange import GitExchange
from .log import EventLog
from .planner import FIX_FORWARD, plan_crash, plan_semantic

# verifier(controller, publish) -> (faulty_version, detail) or None
Verifier = Callable[["RecoveryController", Publish], "tuple[str, str] | None"]
# on_state(agent_id, state, details): running | pulling | held | parked | exited
StateCallback = Callable[[str, str, dict], None]
# on_files_changed(agent_id, reason): "pull" or "restore" wrote files outside the agent's own commands
FilesChangedCallback = Callable[[str, str], None]

WAITING_STATES = ("pulling", "held", "parked")


def _step_tokens(agent) -> int:
    return sum(s.get("input_tokens", 0) + s.get("output_tokens", 0) for s in getattr(agent, "step_log", []))


def _message_tokens(message: dict) -> int:
    usage = ((message.get("extra") or {}).get("response") or {}).get("usage") or {}
    return int(usage.get("prompt_tokens") or 0) + int(usage.get("completion_tokens") or 0)


@dataclass
class _Slot:
    agent_id: str
    agent: object
    worktree: Path
    state: str = "new"
    directives: list[tuple[str, dict]] = field(default_factory=list)
    hold: tuple[frozenset[str], int] | None = None  # (producers, log seq when the hold started)
    ckpt_count: int = 0
    steps_since_ckpt: int = 0
    ckpt_this_step: bool = False
    rollbacks: int = 0
    discarded_steps: int = 0
    discarded_tokens: int = 0
    crashes: int = 0
    notices: list[str] = field(default_factory=list)
    wait_s: dict[str, float] = field(default_factory=dict)
    _since: float = 0.0


class RecoveryController:
    def __init__(self, run_dir: Path, repo: Path, base_commit: str, *, run_id: str = "run",
                 verifier: Verifier | None = None, producer_policy: str = FIX_FORWARD,
                 checkpoint_every: int = 1, wait_timeout_s: float = 900.0, max_crash_restarts: int = 2,
                 on_state: StateCallback | None = None,
                 on_files_changed: FilesChangedCallback | None = None) -> None:
        self.dir = Path(run_dir) / "recovery"
        self.repo = Path(repo)
        self.namespace = f"refs/arcade/{run_id}"
        self.log = EventLog()
        self.store = GitCheckpointStore(self.dir / "checkpoints", namespace=f"{self.namespace}/ckpt")
        self.exchange = GitExchange(self.log, self.repo, base_commit, self.dir / "exchange",
                                    namespace=f"{self.namespace}/pub")
        self.verifier = verifier
        self.producer_policy = producer_policy
        self.checkpoint_every = max(1, checkpoint_every)
        self.wait_timeout_s = wait_timeout_s
        self.max_crash_restarts = max_crash_restarts
        self.on_state = on_state
        self.on_files_changed = on_files_changed
        self.slots: dict[str, _Slot] = {}
        self.records: list[dict] = []
        self._cv = threading.Condition(threading.RLock())

    # ---- wiring ------------------------------------------------------------------------------
    def attach(self, agent_id: str, agent, worktree: Path) -> None:
        """Register an ``InstrumentedAgent`` (or any agent with ``step_hooks``) and wrap its environment."""
        slot = _Slot(agent_id, agent, Path(worktree))
        self.slots[agent_id] = slot
        agent.step_hooks.append(lambda _agent, _step: self._before_step(slot))
        agent.env = ExchangeEnvironment(agent.env, self, agent_id)

    def _set_state(self, slot: _Slot, state: str, details: dict | None = None) -> None:
        if slot.state == state:
            return
        now = time.monotonic()
        if slot.state in WAITING_STATES:
            slot.wait_s[slot.state] = round(slot.wait_s.get(slot.state, 0.0) + now - slot._since, 3)
        slot.state, slot._since = state, now
        if self.on_state is not None:
            self.on_state(slot.agent_id, state, details or {})

    # ---- the step hook -----------------------------------------------------------------------
    def _before_step(self, slot: _Slot) -> None:
        with self._cv:
            self._apply_directives(slot)
            self._wait_while_held(slot)
            self._apply_directives(slot)  # a newer fault may have arrived while held
            self._reopen_if_exited(slot.agent)
            self._set_state(slot, "running")
            slot.steps_since_ckpt += 1
            slot.ckpt_this_step = slot.ckpt_count == 0 or slot.steps_since_ckpt >= self.checkpoint_every
            if slot.ckpt_this_step:
                self._checkpoint(slot, "init" if slot.ckpt_count == 0 else "step")

    def _checkpoint(self, slot: _Slot, reason: str, *, exclude_last: bool = False) -> Checkpoint:
        """``exclude_last``: the newest message is the in-flight assistant message that issued a pull."""
        agent = slot.agent
        last = agent.messages[-1] if exclude_last else {}
        ckpt_id = f"c{slot.ckpt_count:03d}"
        slot.ckpt_count += 1
        slot.steps_since_ckpt = 0
        tree = self.store.snapshot(slot.agent_id, slot.worktree, ckpt_id)
        return self.log.record_checkpoint(
            slot.agent_id, ckpt_id, msg_index=len(agent.messages) - (1 if exclude_last else 0),
            n_calls=agent.n_calls - (1 if exclude_last else 0),
            cost=agent.cost - float((last.get("extra") or {}).get("cost", 0.0)),
            tokens=_step_tokens(agent), tree=tree, reason=reason,
        )

    def _apply_directives(self, slot: _Slot) -> None:
        while slot.directives:
            kind, payload = slot.directives.pop(0)
            if kind == "rollback":
                self._rollback(slot, payload["checkpoint"], payload.get("notice"), payload.get("kind", "rollback"))
            else:
                self._reopen_if_exited(slot.agent)
                self._append_notice(slot, payload["kind"], payload["text"])

    def _rollback(self, slot: _Slot, ckpt: Checkpoint, notice: str | None, kind: str) -> None:
        agent = slot.agent
        discarded = agent.messages[ckpt.msg_index:]
        self.store.archive_discarded(slot.agent_id, ckpt.id, discarded)
        self.store.restore(slot.worktree, ckpt.tree)
        if self.on_files_changed is not None:
            self.on_files_changed(slot.agent_id, "restore")
        agent.messages = agent.messages[: ckpt.msg_index]
        # n_calls and cost are not rewound: discarded steps were really spent. They count against the agent's
        # limits, and Part 1's cumulative model_calls / cost metrics never go backwards.
        self.log.retract_after(slot.agent_id, ckpt.seq)  # also covers events from the in-flight step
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
    def _reopen_if_exited(agent) -> None:
        """Make a submitted (or crashed) conversation continuable.

        It drops the trailing ``exit`` message. If the last assistant message then has actions without
        results (a submit command raises before its observation is added), results are added, because
        tool-calling APIs reject a tool call with no result.
        """
        if not agent.messages or agent.messages[-1].get("role") != "exit":
            return
        while agent.messages and agent.messages[-1].get("role") == "exit":
            agent.messages.pop()
        last = agent.messages[-1] if agent.messages else {}
        actions = (last.get("extra") or {}).get("actions") or []
        if last.get("role") == "assistant" and actions:
            outputs = [_obs("Recorded. ARCADE reopened this task; see the next message.") for _ in actions]
            agent.add_messages(*agent.model.format_observation_messages(last, outputs, agent.get_template_vars()))

    def _wait_while_held(self, slot: _Slot) -> None:
        deadline = time.monotonic() + self.wait_timeout_s
        while slot.hold is not None:
            producers, since = slot.hold
            if all(self._producer_ready(p, since) for p in producers) or time.monotonic() > deadline:
                slot.hold = None
                break
            self._set_state(slot, "held", {"waiting_on_agent": ",".join(sorted(producers)), "reason": "hold"})
            self._cv.wait(timeout=1.0)

    def _producer_ready(self, producer: str, since: int) -> bool:
        pub = self.log.latest_unblocked_version(producer)
        return (pub is not None and pub.seq > since) or self._gave_up(self.slots[producer])

    @staticmethod
    def _gave_up(slot: _Slot) -> bool:
        return slot.state in ("parked", "exited") and not slot.directives and slot.hold is None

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
            pub = self.exchange.publish(agent_id, slot.worktree)
            text = f"Published {pub.version}. Files changed from the base commit: {', '.join(pub.paths) or 'none'}."
            verdict = self.verifier(self, pub) if self.verifier is not None else None
            if verdict is not None:
                bad, detail = verdict
                self.report_fault(bad, detail=detail)
                text += (f"\nARCADE verification: {bad} is faulty ({detail}), so {pub.version} was withdrawn. "
                         "Recovery instructions follow.")
            self._cv.notify_all()
            return _obs(text)

    def pull(self, agent_id: str, producer: str) -> tuple[dict, list[str]]:
        with self._cv:
            slot = self.slots[agent_id]
            if producer not in self.slots or producer == agent_id:
                valid = ", ".join(sorted(set(self.slots) - {agent_id}))
                return _obs(f"Unknown task {producer!r}. You can pull: {valid}.", 2), []
            deadline = time.monotonic() + self.wait_timeout_s
            while self.exchange.available(producer) is None:
                if self._rollback_pending(slot):
                    self._set_state(slot, "running")
                    return _obs("ARCADE: a recovery is pending for you; pull cancelled. Read the next message.", 1), []
                if self._gave_up(self.slots[producer]) or time.monotonic() > deadline:
                    self._set_state(slot, "running")
                    return _obs(f"No version of {producer} is available: its agent has not published one. "
                                "Continue with other work and try again later.", 1), []
                self._set_state(slot, "pulling", {"waiting_on_agent": producer, "reason": "pull"})
                self._cv.wait(timeout=1.0)
            self._set_state(slot, "running")
            if self._rollback_pending(slot):
                return _obs("ARCADE: a recovery is pending for you; pull cancelled. Read the next message.", 1), []
            if not slot.ckpt_this_step:
                self._checkpoint(slot, "pre-pull", exclude_last=True)
            res = self.exchange.pull(agent_id, producer, slot.worktree)
            if self.on_files_changed is not None:
                self.on_files_changed(agent_id, "pull")
            text = (f"Pulled {res.pull.version} into your workspace. "
                    f"Files changed: {', '.join(res.changed) or 'none'}.")
            if res.conflicts:
                text += (f"\nMERGE CONFLICT in: {', '.join(res.conflicts)}. Resolve every <<<<<<< ======= >>>>>>> "
                         "block (keep both sides where the changes are independent), then run the tests.")
            self._cv.notify_all()
            return _obs(text), list(res.changed)

    # ---- faults ------------------------------------------------------------------------------
    def report_fault(self, version: str, *, detail: str = "") -> RollbackPlan:
        """A published version is wrong. Plan and schedule the dependency-aware recovery."""
        with self._cv:
            fault = self.log.record_fault(FaultKind.SEMANTIC, version=version, agent=version.split("@")[0],
                                          detail=detail)
            plan = plan_semantic(version, self.log.active(), producer_policy=self.producer_policy,
                                 current_cost=self._costs(), fault=fault)
            self._execute(plan)
            return plan

    def report_crash(self, agent_id: str, error: str = "") -> RollbackPlan:
        with self._cv:
            fault = self.log.record_fault(FaultKind.CRASH, agent=agent_id, detail=error)
            plan = plan_crash(agent_id, self.log.active(), current_cost=self._costs(), fault=fault)
            self._execute(plan, crashed=agent_id)
            return plan

    def _costs(self) -> dict[str, float]:
        return {a: s.agent.cost for a, s in self.slots.items()}

    def _execute(self, plan: RollbackPlan, crashed: str | None = None) -> None:
        pulled_bad = {a: sorted({p.version for p in self.log.pulls(a) if p.version in plan.blocked and p.seq > cp.seq})
                      for a, cp in plan.targets.items()}
        at_detection = {a: {"steps": len(getattr(s.agent, "step_log", [])), "cost": round(s.agent.cost, 6),
                            "state": s.state} for a, s in self.slots.items()}
        self.log.apply_plan(plan)
        for a in plan.order:
            slot = self.slots[a]
            if a in plan.targets:
                if a == crashed:
                    kind = "crash"
                    notice = (f"ARCADE recovery: your run stopped with an error ({plan.fault.detail[:200]}). "
                              f"Your workspace and conversation were restored to your latest checkpoint. Continue.")
                else:
                    kind = "rollback"
                    bad = ", ".join(pulled_bad[a]) or ", ".join(sorted(plan.blocked))
                    notice = (f"ARCADE recovery: {bad} turned out to be faulty and was withdrawn. Your workspace and "
                              "conversation were restored to just before you pulled it. Continue your task; pulls "
                              "now return a fixed version.")
                slot.directives.append(("rollback", {"checkpoint": plan.targets[a], "notice": notice, "kind": kind}))
            elif a in plan.notify:
                slot.directives.append(("notice", {"kind": "fix_forward", "text": (
                    f"ARCADE recovery: your published version {plan.fault.version} failed verification "
                    f"({plan.fault.detail or 'test failure'}). It was withdrawn. Fix the problem, run the tests, "
                    "and publish again with `arcade-publish`.")}))
            if a in plan.hold:
                slot.hold = (frozenset(plan.hold[a]), self.log.now)
        self.records.append({"plan": plan.summary(), "pulled_bad": pulled_bad, "at_detection": at_detection,
                             "detected_at": time.time()})
        self._cv.notify_all()

    # ---- running an agent --------------------------------------------------------------------
    def run_agent(self, agent_id: str, task: str) -> dict:
        """``agent.run(task)``, but it parks after submitting and recovers from crashes. Call it in the agent's thread."""
        slot = self.slots[agent_id]
        result: dict = {}
        started = False
        while True:
            try:
                result = continue_run(slot.agent) if started else slot.agent.run(task)
                started = True
            except Exception as exc:  # noqa: BLE001  (an agent "crash": API error, harness bug, injected)
                started = True
                with self._cv:
                    slot.crashes += 1
                    recoverable = slot.crashes <= self.max_crash_restarts and slot.ckpt_count > 0
                    if recoverable:
                        try:
                            self.report_crash(agent_id, repr(exc))
                        except Exception:  # noqa: BLE001  (no usable checkpoint: give up on this agent)
                            recoverable = False
                    if not recoverable:
                        # Exit, so that pulls and holds waiting on this agent stop waiting for it.
                        self._set_state(slot, "exited", {"error": repr(exc)})
                        self._cv.notify_all()
                        raise exc
                continue
            with self._cv:
                self._set_state(slot, "parked", {"reason": "submitted"})
                self._cv.notify_all()
                deadline = time.monotonic() + self.wait_timeout_s
                while not slot.directives and slot.hold is None and not self.quiescent():
                    if time.monotonic() > deadline:
                        break
                    self._cv.wait(timeout=1.0)
                if not slot.directives and slot.hold is None:
                    self._set_state(slot, "exited", {"exit_status": result.get("exit_status", "")})
                    self._cv.notify_all()
                    return result
                self._set_state(slot, "running")

    def quiescent(self) -> bool:
        """Every agent is parked or exited, with nothing pending: nobody can produce new work."""
        with self._cv:
            return all(s.state in ("parked", "exited") and not s.directives and s.hold is None
                       for s in self.slots.values())

    # ---- results -----------------------------------------------------------------------------
    def latest_versions(self) -> dict[str, str]:
        out = {}
        for a in self.slots:
            pub = self.log.latest_unblocked_version(a)
            if pub is not None:
                out[a] = pub.version
        return out

    def summary(self) -> dict:
        with self._cv:
            return {
                "agents": {a: {"rollbacks": s.rollbacks, "discarded_steps": s.discarded_steps,
                               "discarded_tokens": s.discarded_tokens, "crashes": s.crashes,
                               "notices": list(s.notices), "checkpoints": s.ckpt_count, "wait_s": dict(s.wait_s)}
                           for a, s in self.slots.items()},
                "faults": len(self.records),
                "recoveries": self.records,
                "latest_versions": self.latest_versions(),
                "blocked_versions": sorted(self.log.blocked),
                "checkpoint_ms": _stats(self.store.snapshot_ms),
                "restore_ms": _stats(self.store.restore_ms),
            }

    def save(self) -> None:
        with self._cv:
            self.dir.mkdir(parents=True, exist_ok=True)
            (self.dir / "events.json").write_text(json.dumps(self.log.to_json(), indent=2, default=str))
            (self.dir / "summary.json").write_text(json.dumps(self.summary(), indent=2, default=str))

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
