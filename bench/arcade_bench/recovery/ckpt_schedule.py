"""Checkpoint scheduling: prioritizing expensive progress.

The proposal's rule ("Prioritizing expensive progress"): periodic checkpoints protect work between code
exchanges. When several agents want one, rank them by the time and tokens spent since their last checkpoint,
the estimated cost of saving their current state, and how long they have waited. Substantial unsaved work and a
cheap snapshot rank high. Waiting raises a request's rank, so none starves. Checkpoints required before sharing
or receiving code take precedence.

Every checkpoint costs time: Part 3's are git snapshots of a worktree, about 0.1 s on TinyDB, and more on a large
workspace or in a container. Checkpointing every step (the default, ``every_step``) is affordable on TinyDB but
not in general. Under a budget, the question is whose work to save first.

**Budget.** A bucket of snapshot seconds fills at ``budget`` seconds per wall-clock second (0.05: at most 5% of
the run spent snapshotting) up to ``burst_s``. Every checkpoint is charged its measured duration. Required ones
(the first checkpoint, ``pre-pull``, ``post-publish``) are always taken and may drive the bucket negative.

**Requests.** At each step boundary an agent with unsaved work *offers* a request: its unsaved tokens and working
seconds. The request is granted when the bucket covers its estimated cost plus the estimated costs of every pending
request that ranks above it. Budget is thereby reserved for higher-ranked agents that are still in the middle of a
step. A request leaves the queue when it is granted, when a required checkpoint or a restore saves or discards
the agent's work, or when the agent stops working (held, parked or exited).

**Ranking** (the policy):

``priority`` (ours)
    ``(tokens + tokens_per_s * seconds) * step_s / estimated_cost_s * (1 + waited_s / aging_s)``.
    Granting a checkpoint now instead of at the agent's next step boundary keeps its unsaved work safe for
    about one more step, so the benefit per second of budget is the unsaved work times the agent's step length
    (``step_s``, its mean over the unsaved steps), divided by the snapshot's cost. The estimated cost is a
    moving average of the agent's measured snapshot times. Waiting multiplies the rank, so no request starves.
    In simulation (``ckpt_sim.py``), the step-length factor made priority lose to ``fifo`` on fewer random
    fleets than the proposal's rule without it.
``fifo``
    Oldest request first. With every agent asking at each boundary, this amounts to taking turns.
``most_unsaved``
    Ablation: unsaved work only, without snapshot cost or aging.

Unbudgeted references, handled by the controller: ``every_step`` and ``interval:<k>`` (every k steps).
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace

BUDGETED = ("priority", "fifo", "most_unsaved")


@dataclass(frozen=True)
class Weights:
    tokens_per_s: float = 100.0  # one second of an agent's working time counts as this many tokens of work
    aging_s: float = 30.0  # a request that has waited this long has its priority doubled


@dataclass(frozen=True)
class Request:
    agent: str
    tokens: float  # unsaved tokens: spent since the agent's last checkpoint or restore
    seconds: float  # unsaved working seconds
    step_s: float  # mean seconds per step over the unsaved steps
    cost_s: float  # estimated cost of saving the agent's state now
    since: float  # when this request was first made
    seq: int  # arrival order, for ties


class CheckpointScheduler:
    def __init__(self, policy: str = "priority", *, budget: float = 0.05, burst_s: float = 1.0,
                 weights: Weights = Weights(), default_cost_s: float = 0.1, smoothing: float = 0.3,
                 clock: Callable[[], float] = time.monotonic) -> None:
        if policy not in BUDGETED:
            raise ValueError(f"unknown checkpoint policy {policy!r}; choose from {BUDGETED}")
        if budget <= 0 or burst_s <= 0:
            raise ValueError("budget and burst_s must be positive")
        self.policy, self.budget, self.burst_s, self.weights = policy, budget, burst_s, weights
        self.default_cost_s, self.smoothing, self.clock = default_cost_s, smoothing, clock
        self._lock = threading.Lock()
        self._level = burst_s
        self._t = clock()
        self._pending: dict[str, Request] = {}
        self._cost: dict[str, float] = {}
        self._seq = 0
        self.granted_waits: list[float] = []  # seconds each granted request had waited
        self.deferrals = 0
        self.charged_s = 0.0
        self.required = 0

    # ---- ranking ---------------------------------------------------------------------------------
    def estimate(self, agent: str) -> float:
        if agent in self._cost:
            return self._cost[agent]
        return sum(self._cost.values()) / len(self._cost) if self._cost else self.default_cost_s

    def rank(self, r: Request, now: float) -> tuple[float, int]:
        """Larger ranks first."""
        if self.policy == "fifo":
            return (-r.since, -r.seq)
        value = r.tokens + self.weights.tokens_per_s * r.seconds
        if self.policy == "most_unsaved":
            return (value, -r.seq)
        aging = 1.0 + max(0.0, now - r.since) / self.weights.aging_s
        return (value * max(r.step_s, 1e-3) / max(r.cost_s, 1e-3) * aging, -r.seq)

    # ---- the protocol ----------------------------------------------------------------------------
    def offer(self, agent: str, tokens: float, seconds: float, steps: int = 1) -> bool:
        """At a step boundary, with the agent's unsaved tokens, working seconds and steps.

        True means: take a scheduled checkpoint now, then :meth:`charge` it.
        """
        with self._lock:
            now = self._refill()
            if tokens <= 0 and seconds <= 0:
                self._pending.pop(agent, None)
                return False
            step_s = seconds / max(1, steps)
            old = self._pending.get(agent)
            if old is None:
                self._seq += 1
                r = Request(agent, tokens, seconds, step_s, self.estimate(agent), now, self._seq)
            else:
                r = replace(old, tokens=tokens, seconds=seconds, step_s=step_s, cost_s=self.estimate(agent))
            self._pending[agent] = r
            mine = self.rank(r, now)
            ahead = [p for a, p in self._pending.items() if a != agent and self.rank(p, now) > mine]
            need = r.cost_s + sum(p.cost_s for p in ahead)
            # A snapshot dearer than the whole burst can still go once the bucket is full and nobody ranks above.
            if self._level >= need - 1e-9 or (not ahead and self._level >= self.burst_s - 1e-9):
                del self._pending[agent]
                self.granted_waits.append(now - r.since)
                return True
            self.deferrals += 1
            return False

    def charge(self, agent: str, duration_s: float, *, required: bool) -> None:
        """A checkpoint of ``agent`` took ``duration_s``. Required checkpoints also save the agent's work."""
        with self._lock:
            self._refill()
            self._level -= duration_s
            self.charged_s += duration_s
            prev = self._cost.get(agent)
            self._cost[agent] = duration_s if prev is None else (1 - self.smoothing) * prev + self.smoothing * duration_s
            if required:
                self.required += 1
                self._pending.pop(agent, None)

    def withdraw(self, agent: str) -> None:
        """The agent's unsaved work was discarded (a restore), or it stopped working (held, parked, exited)."""
        with self._lock:
            self._pending.pop(agent, None)

    def _refill(self) -> float:
        now = self.clock()
        self._level = min(self.burst_s, self._level + max(0.0, now - self._t) * self.budget)
        self._t = now
        return now

    # ---- reporting -------------------------------------------------------------------------------
    def stats(self) -> dict:
        with self._lock:
            waits = sorted(self.granted_waits)
            return {"policy": self.policy, "budget": self.budget, "burst_s": self.burst_s,
                    "weights": {"tokens_per_s": self.weights.tokens_per_s, "aging_s": self.weights.aging_s},
                    "scheduled": len(waits), "required": self.required, "deferrals": self.deferrals,
                    "charged_s": round(self.charged_s, 4),
                    "wait_s": {"max": round(waits[-1], 3), "p50": round(waits[len(waits) // 2], 3)} if waits else {},
                    "estimated_cost_s": {a: round(c, 4) for a, c in sorted(self._cost.items())}}
