"""Alternative recovery strategies, used only for comparison.

They are drop-in replacements for ``plan_semantic`` (``Coordinator(semantic_planner=...)``). They are
simulated *approximations* of how each kind of system recovers, not reimplementations of the systems:

no_cascade     ARCADE without the cascade: roll back only the direct consumers of the faulty version.
time_cut       Per-agent C/R with no dependency graph (single-agent C/R). The fault time is known but
               not who used what, so every agent goes back to its latest checkpoint before the faulty
               version was published. Pair it with ``EveryStepPolicy``, which is the most favourable
               setting for it.
restart_all    Coordinated restart (the naive baselines): every agent restarts from its task start.
forward_only   No rollback. Only the producer is told to fix and republish, as with CAID/STORM-style
               "fix task" recovery.

Crashes (``plan_crash`` is ARCADE's answer: latest checkpoint, cascade only for retracted publishes):

restart_agent  The crashed agent restarts its task from scratch (no checkpoints, as in "fix task" systems).
               Everything it published is retracted, so its consumers cascade.
restart_all    Every agent restarts from its task start.

``RECOVERY_STRATEGIES`` maps a strategy name to its (semantic planner, crash planner) pair.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from .events import AgentId, Checkpoint, Event, Fault, FaultKind, RollbackPlan, VersionId
from .planner import FIX_FORWARD, _cascade, _finish, _Index, plan_crash, plan_semantic


def _fault(idx: _Index, bad: VersionId, fault: Fault | None) -> Fault:
    return fault or Fault(idx.max_seq + 1, FaultKind.SEMANTIC, version=bad)


def _bad_set(idx: _Index, bad: VersionId, taint_later_versions: bool) -> tuple[set[VersionId], object]:
    pub = idx.pub_by_version.get(bad)
    bad_set = {bad}
    if pub is not None and taint_later_versions:
        bad_set |= {p.version for p in idx.pubs_by_agent[pub.agent] if p.seq > pub.seq}
    return bad_set, pub


def _no_hold(plan: RollbackPlan) -> RollbackPlan:
    """Strategies without a dependency graph cannot know who must wait for whom."""
    plan.hold = {}
    plan.order = sorted(set(plan.targets) | set(plan.notify))
    return plan


def plan_arcade(bad: VersionId, events: Iterable[Event], **kw) -> RollbackPlan:
    return plan_semantic(bad, events, **kw)


def plan_no_cascade(bad: VersionId, events: Iterable[Event], *, current_cost: Mapping[AgentId, float] | None = None,
                    fault: Fault | None = None, taint_later_versions: bool = True) -> RollbackPlan:
    idx = _Index(list(events))
    bad_set, pub = _bad_set(idx, bad, taint_later_versions)
    targets: dict[AgentId, Checkpoint] = {}
    for v in bad_set:
        for pull in idx.pulls_by_version.get(v, ()):
            cp = idx.latest_before(pull.agent, pull.seq)
            if pull.agent not in targets or cp.seq < targets[pull.agent].seq:
                targets[pull.agent] = cp
    notify = {pub.agent: FIX_FORWARD} if pub is not None and pub.agent not in targets else {}
    return _finish(_fault(idx, bad, fault), idx, targets, set(bad_set), notify, current_cost)


def plan_time_cut(bad: VersionId, events: Iterable[Event], *, current_cost: Mapping[AgentId, float] | None = None,
                  fault: Fault | None = None) -> RollbackPlan:
    idx = _Index(list(events))
    pub = idx.pub_by_version.get(bad)
    cut = pub.seq if pub is not None else idx.max_seq + 1
    targets = {a: idx.latest_before(a, cut) for a in idx.ckpts}
    blocked = {p.version for ps in idx.pubs_by_agent.values() for p in ps if p.seq >= cut}
    return _no_hold(_finish(_fault(idx, bad, fault), idx, targets, blocked | {bad}, {}, current_cost))


def plan_restart_all(bad: VersionId, events: Iterable[Event], *, current_cost: Mapping[AgentId, float] | None = None,
                     fault: Fault | None = None) -> RollbackPlan:
    idx = _Index(list(events))
    targets = {a: cps[0] for a, cps in idx.ckpts.items()}  # the init checkpoint
    blocked = set(idx.pub_by_version) | {bad}
    return _no_hold(_finish(_fault(idx, bad, fault), idx, targets, blocked, {}, current_cost))


def plan_forward_only(bad: VersionId, events: Iterable[Event], *, current_cost: Mapping[AgentId, float] | None = None,
                      fault: Fault | None = None, taint_later_versions: bool = True) -> RollbackPlan:
    idx = _Index(list(events))
    bad_set, pub = _bad_set(idx, bad, taint_later_versions)
    notify = {pub.agent: FIX_FORWARD} if pub is not None else {}
    return _no_hold(_finish(_fault(idx, bad, fault), idx, {}, bad_set, notify, current_cost))


def plan_crash_restart_agent(agent: AgentId, events: Iterable[Event], *,
                             current_cost: Mapping[AgentId, float] | None = None,
                             fault: Fault | None = None) -> RollbackPlan:
    idx = _Index(list(events))
    targets = {agent: idx.ckpts[agent][0]}  # the init checkpoint
    tainted: set[VersionId] = set()
    _cascade(idx, targets, tainted)
    fault = fault or Fault(idx.max_seq + 1, FaultKind.CRASH, agent=agent)
    return _finish(fault, idx, targets, tainted, {}, current_cost)


def plan_crash_restart_all(agent: AgentId, events: Iterable[Event], *,
                           current_cost: Mapping[AgentId, float] | None = None,
                           fault: Fault | None = None) -> RollbackPlan:
    idx = _Index(list(events))
    targets = {a: cps[0] for a, cps in idx.ckpts.items()}
    fault = fault or Fault(idx.max_seq + 1, FaultKind.CRASH, agent=agent)
    return _no_hold(_finish(fault, idx, targets, set(idx.pub_by_version), {}, current_cost))


STRATEGIES = {
    "arcade": plan_arcade,
    "no_cascade": plan_no_cascade,
    "time_cut": plan_time_cut,
    "restart_all": plan_restart_all,
    "forward_only": plan_forward_only,
}

# name -> (semantic planner, crash planner). Single-agent C/R (time_cut) restores a crashed agent to its own
# latest checkpoint, like ARCADE; "fix task" systems (forward_only) restart the crashed task.
RECOVERY_STRATEGIES = {
    "arcade": (plan_arcade, plan_crash),
    "no_cascade": (plan_no_cascade, plan_crash),
    "time_cut": (plan_time_cut, plan_crash),
    "restart_all": (plan_restart_all, plan_crash_restart_all),
    "forward_only": (plan_forward_only, plan_crash_restart_agent),
    "restart_agent": (plan_forward_only, plan_crash_restart_agent),
}
