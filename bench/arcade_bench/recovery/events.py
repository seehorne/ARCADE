"""Event and plan records that Part 3 consumes and produces.

Every event carries a ``seq`` from one global, strictly increasing logical clock assigned by the
coordinator. ``n_calls`` cannot serve as a clock because it repeats after a rollback.

A checkpoint taken at ``seq = s`` captures everything the agent did at ``seq < s`` and nothing after.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum

AgentId = str
VersionId = str  # e.g. "A@v2"


@dataclass(frozen=True)
class Publish:
    """``agent`` published ``version`` (a copy of ``paths`` from its worktree)."""

    seq: int
    agent: AgentId
    version: VersionId
    paths: tuple[str, ...] = ()


@dataclass(frozen=True)
class Pull:
    """``agent`` (the consumer) pulled ``version`` from ``producer``."""

    seq: int
    agent: AgentId
    version: VersionId
    producer: AgentId


@dataclass(frozen=True)
class Checkpoint:
    """A restorable point in one agent's timeline.

    ``msg_index``/``n_calls`` restore the conversation (messages are append-only), ``tree`` names the
    git commit holding the file snapshot, and ``cost``/``tokens`` are the cumulative spend of the live
    timeline at that point (used to estimate lost work).
    """

    seq: int
    agent: AgentId
    id: str
    msg_index: int = 0
    n_calls: int = 0
    cost: float = 0.0
    tokens: int = 0
    tree: str = ""
    reason: str = ""  # init | pre-pull | post-publish | policy | manual


class FaultKind(str, Enum):
    SEMANTIC = "semantic"  # a published version is wrong (e.g. a flipped sign that visible tests miss)
    CRASH = "crash"  # an agent process died


@dataclass(frozen=True)
class Fault:
    seq: int
    kind: FaultKind
    version: VersionId | None = None  # for SEMANTIC
    agent: AgentId | None = None  # for CRASH (or the producer of ``version``)
    detail: str = ""


Event = Publish | Pull | Checkpoint | Fault


@dataclass
class RollbackPlan:
    """What recovery must do.

    targets   agent -> checkpoint it must be restored to (agents not listed keep running)
    blocked   versions that must never be handed out again
    notify    agents that are *not* rolled back but must be told something (fix-forward producer)
    hold      agent -> agents that must publish a fresh, unblocked version before it may resume
    order     resume order: upstream first, then larger lost work first
    est_lost_cost  agent -> cost of the work its rollback discards (if current cost was supplied)
    """

    fault: Fault
    targets: dict[AgentId, Checkpoint] = field(default_factory=dict)
    blocked: frozenset[VersionId] = frozenset()
    notify: dict[AgentId, str] = field(default_factory=dict)
    hold: dict[AgentId, frozenset[AgentId]] = field(default_factory=dict)
    order: list[AgentId] = field(default_factory=list)
    est_lost_cost: dict[AgentId, float] = field(default_factory=dict)

    @property
    def affected(self) -> frozenset[AgentId]:
        return frozenset(self.targets)

    def summary(self) -> dict:
        return {
            "fault": {"kind": self.fault.kind.value, "version": self.fault.version, "agent": self.fault.agent},
            "targets": {a: {"checkpoint": c.id, "seq": c.seq, "reason": c.reason} for a, c in sorted(self.targets.items())},
            "blocked": sorted(self.blocked),
            "notify": dict(sorted(self.notify.items())),
            "hold": {a: sorted(h) for a, h in sorted(self.hold.items())},
            "order": list(self.order),
            "est_lost_cost": dict(sorted(self.est_lost_cost.items())),
        }
