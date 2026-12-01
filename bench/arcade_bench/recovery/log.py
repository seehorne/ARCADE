"""Append-only event log with timeline retraction.

When an agent is restored to a checkpoint taken at ``seq = s``, everything it did after ``s`` never
happened in the new timeline. Those events are marked *retracted*. They stay in the log for metrics,
but the planner only sees *active* events.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import asdict
from pathlib import Path

from .events import AgentId, Checkpoint, Event, Fault, FaultKind, Publish, Pull, RollbackPlan, VersionId


class EventLog:
    def __init__(self) -> None:
        self._seq = 0
        self.events: list[Event] = []
        self.retracted: set[int] = set()  # seq numbers
        self.blocked: set[VersionId] = set()
        self.plans: list[RollbackPlan] = []

    # ---- clock -------------------------------------------------------------------------------
    def next_seq(self) -> int:
        self._seq += 1
        return self._seq

    @property
    def now(self) -> int:
        return self._seq

    # ---- recording ---------------------------------------------------------------------------
    def _append(self, ev: Event) -> Event:
        self.events.append(ev)
        return ev

    def record_publish(self, agent: AgentId, version: VersionId, paths: Iterable[str] = ()) -> Publish:
        return self._append(Publish(self.next_seq(), agent, version, tuple(paths)))  # type: ignore[return-value]

    def record_pull(self, agent: AgentId, version: VersionId, producer: AgentId) -> Pull:
        return self._append(Pull(self.next_seq(), agent, version, producer))  # type: ignore[return-value]

    def record_checkpoint(self, agent: AgentId, ckpt_id: str, **fields) -> Checkpoint:
        return self._append(Checkpoint(self.next_seq(), agent, ckpt_id, **fields))  # type: ignore[return-value]

    def record_fault(self, kind: FaultKind, *, version: VersionId | None = None, agent: AgentId | None = None,
                     detail: str = "") -> Fault:
        return self._append(Fault(self.next_seq(), kind, version, agent, detail))  # type: ignore[return-value]

    # ---- queries -----------------------------------------------------------------------------
    def active(self) -> list[Event]:
        return [e for e in self.events if e.seq not in self.retracted]

    def publishes(self, agent: AgentId | None = None) -> list[Publish]:
        return [e for e in self.active() if isinstance(e, Publish) and (agent is None or e.agent == agent)]

    def pulls(self, agent: AgentId | None = None) -> list[Pull]:
        return [e for e in self.active() if isinstance(e, Pull) and (agent is None or e.agent == agent)]

    def checkpoints(self, agent: AgentId | None = None) -> list[Checkpoint]:
        return [e for e in self.active() if isinstance(e, Checkpoint) and (agent is None or e.agent == agent)]

    def latest_checkpoint(self, agent: AgentId) -> Checkpoint | None:
        cps = self.checkpoints(agent)
        return max(cps, key=lambda c: c.seq) if cps else None

    def latest_unblocked_version(self, producer: AgentId) -> Publish | None:
        pubs = [p for p in self.publishes(producer) if p.version not in self.blocked]
        return max(pubs, key=lambda p: p.seq) if pubs else None

    # ---- applying recovery -------------------------------------------------------------------
    def retract_after(self, agent: AgentId, seq: int) -> list[Event]:
        """Retract ``agent``'s events with ``seq`` greater than ``seq``. Faults are never retracted."""
        out = []
        for e in self.events:
            if (not isinstance(e, Fault) and e.agent == agent and e.seq > seq and e.seq not in self.retracted):
                self.retracted.add(e.seq)
                out.append(e)
        return out

    def apply_plan(self, plan: RollbackPlan) -> dict[AgentId, list[Event]]:
        """Retract rolled-back timelines and block tainted versions. Returns the retracted events per agent."""
        retracted = {a: self.retract_after(a, cp.seq) for a, cp in plan.targets.items()}
        self.blocked |= set(plan.blocked)
        self.plans.append(plan)
        return retracted

    # ---- persistence -------------------------------------------------------------------------
    def to_state(self) -> dict:
        """Everything needed to rebuild this log in a new process (see ``from_state``)."""
        return {"seq": self._seq, "events": [_encode(e) for e in self.events], "retracted": sorted(self.retracted),
                "blocked": sorted(self.blocked), "plans": [p.summary() for p in self.plans]}

    @classmethod
    def from_state(cls, state: dict) -> "EventLog":
        log = cls()
        log._seq = int(state["seq"])
        log.events = [_decode(d) for d in state["events"]]
        log.retracted = set(state["retracted"])
        log.blocked = set(state["blocked"])
        log.plans = [_LoadedPlan(s) for s in state.get("plans", [])]
        return log

    def to_json(self) -> dict:
        def enc(e: Event) -> dict:
            d = asdict(e)
            d["type"] = type(e).__name__
            if isinstance(e, Fault):
                d["kind"] = e.kind.value
            d["retracted"] = e.seq in self.retracted
            return d

        return {
            "events": [enc(e) for e in self.events],
            "blocked": sorted(self.blocked),
            "plans": [p.summary() for p in self.plans],
        }

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.to_json(), indent=2))


_TYPES = {"Publish": Publish, "Pull": Pull, "Checkpoint": Checkpoint, "Fault": Fault}


def _encode(e: Event) -> dict:
    d = asdict(e)
    d["type"] = type(e).__name__
    if isinstance(e, Fault):
        d["kind"] = e.kind.value
    return d


def _decode(d: dict) -> Event:
    d = dict(d)
    cls = _TYPES[d.pop("type")]
    if cls is Fault:
        d["kind"] = FaultKind(d["kind"])
    if cls is Publish:
        d["paths"] = tuple(d.get("paths", ()))
    return cls(**d)


class _LoadedPlan:
    """A plan summary read back from disk; only ``summary()`` is needed after a restart."""

    def __init__(self, summary: dict) -> None:
        self._summary = summary

    def summary(self) -> dict:
        return self._summary
