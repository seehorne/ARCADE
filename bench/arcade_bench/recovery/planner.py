"""Rollback planning (pure functions).

Given the *active* events and a fault, compute the greatest consistent cut. Each agent either keeps
running or restores to one of its checkpoints, so that no agent keeps a pull of a tainted version.
A version is tainted if it is the faulty version (or, optionally, a later version by the same producer),
or if it was published by a rolled-back agent after its restore point (the cascade).

Consistent cuts form a lattice (closed under component-wise max), so the greatest one is unique. The
fixpoint below computes it. ``tests/test_planner_properties.py`` checks it against a brute-force oracle.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping

from .events import AgentId, Checkpoint, Event, Fault, FaultKind, Publish, Pull, RollbackPlan, VersionId

FIX_FORWARD = "fix_forward"
ROLLBACK = "rollback"


class _Index:
    def __init__(self, events: Iterable[Event]):
        self.pulls_by_version: dict[VersionId, list[Pull]] = defaultdict(list)
        self.pulls_by_agent: dict[AgentId, list[Pull]] = defaultdict(list)
        self.pubs_by_agent: dict[AgentId, list[Publish]] = defaultdict(list)
        self.pub_by_version: dict[VersionId, Publish] = {}
        self.ckpts: dict[AgentId, list[Checkpoint]] = defaultdict(list)
        self.max_seq = 0
        for e in events:
            self.max_seq = max(self.max_seq, e.seq)
            if isinstance(e, Pull):
                self.pulls_by_version[e.version].append(e)
                self.pulls_by_agent[e.agent].append(e)
            elif isinstance(e, Publish):
                self.pubs_by_agent[e.agent].append(e)
                self.pub_by_version[e.version] = e
            elif isinstance(e, Checkpoint):
                self.ckpts[e.agent].append(e)
        for d in (self.pulls_by_version, self.pulls_by_agent, self.pubs_by_agent, self.ckpts):
            for lst in d.values():
                lst.sort(key=lambda x: x.seq)

    def latest_before(self, agent: AgentId, seq: int) -> Checkpoint:
        best = None
        for c in self.ckpts.get(agent, ()):
            if c.seq < seq:
                best = c
            else:
                break
        if best is None:
            raise ValueError(f"agent {agent!r} has no checkpoint before seq {seq}; record an 'init' checkpoint first")
        return best

    def latest(self, agent: AgentId) -> Checkpoint:
        cps = self.ckpts.get(agent)
        if not cps:
            raise ValueError(f"agent {agent!r} has no checkpoint")
        return cps[-1]


def _cascade(idx: _Index, targets: dict[AgentId, Checkpoint], tainted: set[VersionId]) -> None:
    """Grow ``targets`` and ``tainted`` to their fixpoint (mutates both)."""
    frontier: list[VersionId] = list(tainted)

    def taint_publishes_after(agent: AgentId, seq: int) -> None:
        for p in idx.pubs_by_agent.get(agent, ()):
            if p.seq > seq and p.version not in tainted:
                tainted.add(p.version)
                frontier.append(p.version)

    for agent, cp in list(targets.items()):
        taint_publishes_after(agent, cp.seq)

    while frontier:
        v = frontier.pop()
        for pull in idx.pulls_by_version.get(v, ()):
            cp = idx.latest_before(pull.agent, pull.seq)
            cur = targets.get(pull.agent)
            if cur is not None and cur.seq <= cp.seq:
                continue  # already restored at least this far back
            targets[pull.agent] = cp
            taint_publishes_after(pull.agent, cp.seq)


def _reaches(hold: Mapping[AgentId, set[AgentId]], src: AgentId, dst: AgentId) -> bool:
    seen, stack = set(), [src]
    while stack:
        n = stack.pop()
        if n == dst:
            return True
        if n in seen:
            continue
        seen.add(n)
        stack.extend(hold.get(n, ()))
    return False


def _finish(fault: Fault, idx: _Index, targets: dict[AgentId, Checkpoint], tainted: set[VersionId],
            notify: dict[AgentId, str], current_cost: Mapping[AgentId, float] | None) -> RollbackPlan:
    resumers = set(targets) | set(notify)

    # An agent must wait for every producer whose tainted version it pulled after its restore point,
    # provided that producer is itself recovering (rolled back or told to fix forward).
    hold: dict[AgentId, set[AgentId]] = {}
    for a, cp in targets.items():
        need = {p.producer for p in idx.pulls_by_agent.get(a, ())
                if p.seq > cp.seq and p.version in tainted and p.producer in resumers and p.producer != a}
        if need:
            hold[a] = need
    # Break cycles: drop a->b if b already (transitively) waits for a.
    for a in sorted(hold):
        for b in sorted(hold[a]):
            if _reaches(hold, b, a):
                hold[a].discard(b)
    hold = {a: h for a, h in hold.items() if h}

    est = ({a: max(0.0, float(current_cost.get(a, cp.cost)) - cp.cost) for a, cp in targets.items()}
           if current_cost is not None else {})

    order: list[AgentId] = []
    remaining = set(resumers)
    while remaining:
        ready = [n for n in remaining if not (hold.get(n, set()) & remaining)] or sorted(remaining)
        ready.sort(key=lambda n: (-est.get(n, 0.0), n))
        order.extend(ready)
        remaining -= set(ready)

    return RollbackPlan(
        fault=fault,
        targets=dict(sorted(targets.items())),
        blocked=frozenset(tainted),
        notify=dict(sorted(notify.items())),
        hold={a: frozenset(h) for a, h in sorted(hold.items())},
        order=order,
        est_lost_cost=est,
    )


def plan_semantic(bad: VersionId, events: Iterable[Event], *, producer_policy: str = FIX_FORWARD,
                  taint_later_versions: bool = True, current_cost: Mapping[AgentId, float] | None = None,
                  fault: Fault | None = None) -> RollbackPlan:
    """Plan recovery after ``bad`` was found faulty.

    producer_policy      ``fix_forward`` (default; the producer is told to fix and republish) or
                         ``rollback`` (the producer is restored to before it published ``bad``).
    taint_later_versions also block versions the producer published after ``bad`` (they were built on
                         the same code), default True.
    """
    events = list(events)
    idx = _Index(events)
    fault = fault or Fault(idx.max_seq + 1, FaultKind.SEMANTIC, version=bad)
    targets: dict[AgentId, Checkpoint] = {}
    tainted: set[VersionId] = {bad}
    notify: dict[AgentId, str] = {}

    pub = idx.pub_by_version.get(bad)
    if pub is not None:
        if taint_later_versions:
            tainted |= {p.version for p in idx.pubs_by_agent[pub.agent] if p.seq > pub.seq}
        if producer_policy == ROLLBACK:
            targets[pub.agent] = idx.latest_before(pub.agent, pub.seq)
        elif producer_policy == FIX_FORWARD:
            notify[pub.agent] = FIX_FORWARD
        else:
            raise ValueError(f"unknown producer_policy {producer_policy!r}")

    _cascade(idx, targets, tainted)
    for a in targets:
        notify.pop(a, None)  # a rolled-back producer learns about the fault from its rollback notice
    return _finish(fault, idx, targets, tainted, notify, current_cost)


def plan_crash(agent: AgentId, events: Iterable[Event], *, current_cost: Mapping[AgentId, float] | None = None,
               fault: Fault | None = None) -> RollbackPlan:
    """Plan recovery after ``agent`` crashed: restore it to its latest checkpoint.

    Anything it published after that checkpoint is retracted, which cascades to consumers. With the
    default checkpoint-after-publish rule, that set is empty, so a crash never cascades.
    """
    events = list(events)
    idx = _Index(events)
    fault = fault or Fault(idx.max_seq + 1, FaultKind.CRASH, agent=agent)
    targets = {agent: idx.latest(agent)}
    tainted: set[VersionId] = set()
    _cascade(idx, targets, tainted)
    return _finish(fault, idx, targets, tainted, {}, current_cost)
