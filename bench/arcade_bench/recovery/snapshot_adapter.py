"""Read both versions of the Part 2 manager snapshot for Part 3.

Version 2 adds publication and pull history. The live planner pairs that history with the recovery
timeline's fault and checkpoint events. ``task_level_rollback`` provides the coarse DAG comparison.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

SUPPORTED_SCHEMAS = (1, 2)


@dataclass(frozen=True)
class TaskView:
    id: str
    dependencies: tuple[str, ...]
    owner: str | None
    status: str  # failed | completed | transferring | blocked | ready | active
    result: str | None  # succeeded | failed | done | None
    metrics: dict = field(default_factory=dict)
    state_durations: dict = field(default_factory=dict)
    latest_verified_version: str | None = None

    @property
    def started(self) -> bool:
        return self.status in ("active", "completed", "failed", "transferring") or bool(self.state_durations)

    @property
    def working_seconds(self) -> float:
        return float(self.state_durations.get("working_codebase", 0.0))


@dataclass
class ManagerView:
    tasks: dict[str, TaskView]
    agents: dict[str, dict]
    next_actions: dict
    schema_version: int
    versions: dict[str, dict] = field(default_factory=dict)
    pulls: list[dict] = field(default_factory=list)
    readiness_policy: str = "task_completion"

    @classmethod
    def from_snapshot(cls, snapshot: dict) -> "ManagerView":
        version = snapshot.get("schema_version")
        if version not in SUPPORTED_SCHEMAS:
            raise ValueError(f"unsupported manager snapshot schema {version!r} (expected 1 or 2)")
        tasks = {
            tid: TaskView(tid, tuple(t.get("dependencies", ())), t.get("owner"), t.get("status", ""),
                          t.get("result"), dict(t.get("metrics") or {}), dict(t.get("state_durations_seconds") or {}),
                          t.get("latest_verified_version"))
            for tid, t in snapshot["tasks"].items()
        }
        return cls(tasks, dict(snapshot.get("agents", {})), dict(snapshot.get("next_actions", {})), version,
                   dict(snapshot.get("versions", {})), list(snapshot.get("pulls", [])),
                   snapshot.get("readiness_policy", "task_completion"))

    @classmethod
    def load(cls, path: Path) -> "ManagerView":
        return cls.from_snapshot(json.loads(Path(path).read_text()))

    def topo_order(self) -> list[str]:
        order: list[str] = []

        def visit(tid: str) -> None:
            if tid in order:
                return
            for dep in self.tasks[tid].dependencies:
                visit(dep)
            order.append(tid)

        for tid in sorted(self.tasks):
            visit(tid)
        return order

    def descendants(self, task_id: str) -> list[str]:
        """Every task downstream of ``task_id`` in topological order (``task_id`` excluded)."""
        down: set[str] = set()
        for tid in self.topo_order():
            if any(dep == task_id or dep in down for dep in self.tasks[tid].dependencies):
                down.add(tid)
        return [t for t in self.topo_order() if t in down]

    def failed_tasks(self) -> list[str]:
        return [t for t in self.topo_order() if self.tasks[t].result == "failed"]

    def task_level_rollback(self, failed: str) -> dict[str, list[str]]:
        """Recovery without version information: redo ``failed`` and every started descendant."""
        redo = [failed] + [t for t in self.descendants(failed) if self.tasks[t].started]
        return {"redo": self.recovery_order(redo), "untouched": [t for t in self.topo_order() if t not in redo]}

    def recovery_order(self, task_ids: list[str]) -> list[str]:
        """Upstream first; among tasks at the same depth, the most work at stake first (planner's rule).

        Work at stake is what redoing the task would throw away, read from Part 1's cumulative metrics:
        ``estimated_lost_cost`` if anyone reports it, then ``cost_usd``, then ``tokens_total``, and then time
        spent working on the codebase. The keys are compared in that order, so a scripted run with zero
        cost and zero tokens falls back to working time.
        """
        depth: dict[str, int] = {}
        for tid in self.topo_order():
            depth[tid] = 1 + max((depth[d] for d in self.tasks[tid].dependencies), default=-1)

        def stake(tid: str) -> tuple[float, ...]:
            t, m = self.tasks[tid], self.tasks[tid].metrics
            return (float(m.get("estimated_lost_cost", 0.0)), float(m.get("cost_usd", 0.0)),
                    float(m.get("tokens_total", 0)), t.working_seconds)

        return sorted(task_ids, key=lambda t: (depth[t], tuple(-x for x in stake(t)), t))
