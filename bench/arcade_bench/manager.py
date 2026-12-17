"""DAG-aware manager for agent state, decisions, and task transfers.

Part 1 owns observing agents and producing state-change events.  This module is
Part 2: it validates and aggregates those events, derives dependency decisions,
and keeps task ownership changes auditable.  It deliberately does not choose a
post-crash recovery order; the recovery mechanism consumes :meth:`snapshot`.
"""

from __future__ import annotations

import json
import threading
import uuid
from collections import defaultdict
from collections.abc import Iterable
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Literal, Mapping


SCHEMA_VERSION = 2


class ManagerError(ValueError):
    """An invalid DAG, lifecycle transition, assignment, or transfer."""


class AgentState(str, Enum):
    WORKING_CODEBASE = "working_codebase"
    WAITING_AGENT = "waiting_agent"
    WAITING_IO = "waiting_io"
    DONE = "done"
    WORKING_NON_CODEBASE = "working_non_codebase"


class EventKind(str, Enum):
    START = "start"
    END = "end"
    REOPEN = "reopen"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(value: datetime | str | int | float) -> datetime:
    if isinstance(value, (int, float)):
        parsed = datetime.fromtimestamp(value, timezone.utc)
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ManagerError(f"invalid event timestamp {value!r}") from exc
    elif isinstance(value, datetime):
        parsed = value
    else:
        raise ManagerError(f"unsupported event timestamp {value!r}")
    if parsed.tzinfo is None:
        raise ManagerError("event timestamps must include a timezone")
    return parsed.astimezone(timezone.utc)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


@dataclass(frozen=True)
class StateEvent:
    """One Part 1 state-log entry.

    A transition consists of an ``end`` for the previous state followed by a
    ``start`` for the new state. ``done`` has no matching end event. An explicit
    ``reopen`` of ``done`` clears the completion before work starts again.
    """

    agent_id: str
    task_id: str
    kind: EventKind
    state: AgentState
    timestamp: datetime
    details: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "timestamp", _as_utc(self.timestamp))
        object.__setattr__(self, "details", dict(self.details))
        if not self.agent_id or not self.task_id:
            raise ManagerError("agent_id and task_id must be non-empty")

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "StateEvent":
        try:
            return cls(
                agent_id=str(raw["agent_id"]),
                task_id=str(raw["task_id"]),
                kind=EventKind(raw["kind"]),
                state=AgentState(raw["state"]),
                timestamp=_as_utc(raw["timestamp"]),
                details=raw.get("details") or {},
            )
        except KeyError as exc:
            raise ManagerError(f"missing event field {exc.args[0]!r}") from exc
        except (TypeError, ValueError) as exc:
            if isinstance(exc, ManagerError):
                raise
            raise ManagerError(f"invalid state event: {exc}") from exc

    def to_dict(self) -> dict[str, Any]:
        return {
            "agent_id": self.agent_id,
            "task_id": self.task_id,
            "kind": self.kind.value,
            "state": self.state.value,
            "timestamp": _iso(self.timestamp),
            "details": dict(self.details),
        }


@dataclass
class _AgentRuntime:
    agent_id: str
    current_task: str | None = None
    current_state: AgentState | None = None
    state_started_at: datetime | None = None
    last_event_at: datetime | None = None
    durations: dict[str, float] = field(default_factory=lambda: defaultdict(float))
    state_starts: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    files: dict[str, dict[str, int]] = field(default_factory=dict)
    metrics: dict[str, Any] = field(default_factory=dict)
    wait: dict[str, Any] | None = None


@dataclass
class _TaskRuntime:
    task_id: str
    deps: tuple[str, ...]
    owner: str | None = None
    finished_at: datetime | None = None
    result: str | None = None
    active_transfer: str | None = None
    durations: dict[str, float] = field(default_factory=lambda: defaultdict(float))
    files: dict[str, dict[str, int]] = field(default_factory=dict)
    metrics: dict[str, Any] = field(default_factory=dict)


@dataclass
class _Transfer:
    transfer_id: str
    task_id: str
    source_agent: str
    target_agent: str
    reason: str
    status: str
    requested_at: datetime
    decided_at: datetime
    completed_at: datetime | None = None
    handoff: dict[str, Any] | None = None
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "transfer_id": self.transfer_id,
            "task_id": self.task_id,
            "source_agent": self.source_agent,
            "target_agent": self.target_agent,
            "reason": self.reason,
            "status": self.status,
            "requested_at": _iso(self.requested_at),
            "decided_at": _iso(self.decided_at),
            "completed_at": _iso(self.completed_at),
            "handoff": self.handoff,
            "detail": self.detail,
        }


class ManagerJournal:
    """Append-only JSONL journal plus an atomic current snapshot."""

    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def append(self, stream: str, value: Mapping[str, Any]) -> None:
        line = json.dumps(dict(value), sort_keys=True, separators=(",", ":"))
        with self._lock:
            with (self.root / f"{stream}.jsonl").open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
                handle.flush()

    def write_snapshot(self, value: Mapping[str, Any]) -> Path:
        destination = self.root / "snapshot.json"
        temporary = self.root / ".snapshot.json.tmp"
        body = json.dumps(dict(value), indent=2, sort_keys=True) + "\n"
        with self._lock:
            temporary.write_text(body, encoding="utf-8")
            temporary.replace(destination)
        return destination


class AgentManager:
    """Thread-safe controller over a task DAG and its assigned agents."""

    def __init__(
        self,
        dependencies: Mapping[str, list[str] | tuple[str, ...]],
        *,
        assignments: Mapping[str, str] | None = None,
        journal: ManagerJournal | None = None,
        clock: Callable[[], datetime] = _utc_now,
        version_readiness: bool = False,
    ):
        self._lock = threading.RLock()
        self._clock = clock
        self._journal = journal
        self._sequence = 0
        self._events: list[dict[str, Any]] = []
        self._decisions: list[dict[str, Any]] = []
        self._transfers: dict[str, _Transfer] = {}
        self._ready_announced: set[str] = set()
        self._version_readiness = version_readiness
        self._versions: dict[str, dict[str, Any]] = {}
        self._pulls: dict[int, dict[str, Any]] = {}
        self._recovery_holds: dict[str, dict[str, int]] = {}
        self._sharing_blocks: dict[str, int] = {}
        self._tasks = {
            task_id: _TaskRuntime(task_id, tuple(deps))
            for task_id, deps in dependencies.items()
        }
        self._agents: dict[str, _AgentRuntime] = {}
        self._validate_dag()
        for agent_id, task_id in (assignments or {}).items():
            self.register_agent(agent_id)
            self.assign_task(agent_id, task_id, reason="initial assignment")

    def _validate_dag(self) -> None:
        for task in self._tasks.values():
            unknown = set(task.deps) - self._tasks.keys()
            if unknown:
                raise ManagerError(
                    f"task {task.task_id!r} has unknown dependencies {sorted(unknown)}"
                )
            if task.task_id in task.deps:
                raise ManagerError(f"task {task.task_id!r} depends on itself")
        visiting: set[str] = set()
        visited: set[str] = set()

        def visit(task_id: str) -> None:
            if task_id in visiting:
                raise ManagerError(f"task dependency cycle includes {task_id!r}")
            if task_id in visited:
                return
            visiting.add(task_id)
            for dep in self._tasks[task_id].deps:
                visit(dep)
            visiting.remove(task_id)
            visited.add(task_id)

        for task_id in self._tasks:
            visit(task_id)

    def register_agent(self, agent_id: str) -> None:
        with self._lock:
            if not agent_id:
                raise ManagerError("agent_id must be non-empty")
            self._agents.setdefault(agent_id, _AgentRuntime(agent_id))

    def assign_task(self, agent_id: str, task_id: str, *, reason: str) -> None:
        """Create an initial assignment; live reassignment uses the transfer API."""
        with self._lock:
            if agent_id not in self._agents:
                raise ManagerError(f"unknown agent {agent_id!r}")
            if task_id not in self._tasks:
                raise ManagerError(f"unknown task {task_id!r}")
            agent = self._agents[agent_id]
            task = self._tasks[task_id]
            target_reservation = self._target_reservation(agent_id)
            if target_reservation is not None:
                raise ManagerError(
                    f"agent {agent_id!r} is reserved by transfer {target_reservation!r}"
                )
            if task.owner is not None and task.owner != agent_id:
                raise ManagerError(f"task {task_id!r} is already owned by {task.owner!r}")
            if agent.current_task is not None and agent.current_task != task_id:
                current = self._tasks[agent.current_task]
                if current.finished_at is None:
                    raise ManagerError(
                        f"agent {agent_id!r} already owns unfinished task {agent.current_task!r}"
                    )
            task.owner = agent_id
            agent.current_task = task_id
            self._decision(
                "assignment", "approved", reason,
                {"agent_id": agent_id, "task_id": task_id},
            )
            self._persist_snapshot()

    def ingest(self, raw_event: StateEvent | Mapping[str, Any]) -> dict[str, Any]:
        """Validate and aggregate one Part 1 event, returning its journal record."""
        event = raw_event if isinstance(raw_event, StateEvent) else StateEvent.from_dict(raw_event)
        with self._lock:
            if event.agent_id not in self._agents:
                raise ManagerError(f"unknown agent {event.agent_id!r}")
            if event.task_id not in self._tasks:
                raise ManagerError(f"unknown task {event.task_id!r}")
            agent = self._agents[event.agent_id]
            if agent.current_task != event.task_id:
                raise ManagerError(
                    f"agent {event.agent_id!r} owns {agent.current_task!r}, not {event.task_id!r}"
                )
            if agent.last_event_at is not None and event.timestamp < agent.last_event_at:
                raise ManagerError(
                    f"out-of-order event for agent {event.agent_id!r}: "
                    f"{_iso(event.timestamp)} < {_iso(agent.last_event_at)}"
                )
            enriched = event.to_dict()
            metrics = event.details.get("metrics")
            if metrics is not None and not isinstance(metrics, Mapping):
                raise ManagerError("details.metrics must be a mapping")
            file_changes = None
            if event.kind is EventKind.END and event.state is AgentState.WORKING_CODEBASE:
                # Validate detail payloads before changing duration/state totals.
                file_changes = self._file_changes(event.details)
            if event.kind is EventKind.START:
                self._start_state(agent, event, enriched)
            elif event.kind is EventKind.END:
                self._end_state(agent, event, enriched, file_changes=file_changes)
            else:
                self._reopen(agent, event)
            if metrics:
                collected = {str(key): value for key, value in metrics.items()}
                agent.metrics.update(collected)
                self._tasks[event.task_id].metrics.update(collected)
                enriched.setdefault("manager", {})["collected_metrics"] = collected
            agent.last_event_at = event.timestamp
            self._sequence += 1
            enriched["sequence"] = self._sequence
            self._events.append(enriched)
            if self._journal:
                self._journal.append("events", enriched)
            self._persist_snapshot()
            return dict(enriched)

    def _start_state(
        self, agent: _AgentRuntime, event: StateEvent, enriched: dict[str, Any]
    ) -> None:
        if agent.current_state is not None:
            raise ManagerError(
                f"agent {agent.agent_id!r} started {event.state.value!r} before ending "
                f"{agent.current_state.value!r}"
            )
        agent.current_state = event.state
        agent.state_started_at = event.timestamp
        agent.state_starts[event.state.value] += 1
        agent.wait = None
        if event.state in (AgentState.WAITING_AGENT, AgentState.WAITING_IO):
            agent.wait = self._classify_wait(agent, event)
            enriched["manager"] = {"wait": agent.wait}
        if event.state is AgentState.DONE:
            task = self._tasks[event.task_id]
            task.finished_at = event.timestamp
            successful = event.details.get("successful")
            task.result = (
                "succeeded" if successful is True
                else "failed" if successful is False
                else "done"
            )
            self._decision(
                "task_finished", task.result, "agent finished the current attempt",
                {"agent_id": event.agent_id, "task_id": event.task_id},
                timestamp=event.timestamp,
            )
            self._announce_newly_ready(event.timestamp)

    def reopen_task(self, task_id: str, *, reason: str) -> dict[str, Any]:
        """Reopen a finished task that still belongs to its current agent."""
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None or task.owner is None:
                raise ManagerError(f"task {task_id!r} has no owner")
            return self.ingest(StateEvent(task.owner, task_id, EventKind.REOPEN, AgentState.DONE,
                                          self._clock(), {"reason": reason}))

    def _reopen(self, agent: _AgentRuntime, event: StateEvent) -> None:
        if event.state is not AgentState.DONE or agent.current_state is not AgentState.DONE:
            raise ManagerError(f"task {event.task_id!r} must be done before it can be reopened")
        task = self._tasks[event.task_id]
        self._decision(
            "task_reopened", "reopened", event.details.get("reason", "recovery"),
            {"agent_id": agent.agent_id, "task_id": event.task_id,
             "previous_result": task.result, "previous_finished_at": _iso(task.finished_at)},
            timestamp=event.timestamp,
        )
        task.finished_at = None
        task.result = None
        agent.current_state = None
        agent.state_started_at = None
        agent.wait = None
        self._reconcile_dependencies(event.timestamp)

    def _end_state(
        self,
        agent: _AgentRuntime,
        event: StateEvent,
        enriched: dict[str, Any],
        *,
        file_changes: list[dict[str, Any]] | None,
    ) -> None:
        if event.state is AgentState.DONE:
            raise ManagerError("done has no end event and must be reopened explicitly")
        if agent.current_state is None:
            raise ManagerError(f"agent {agent.agent_id!r} ended a state when none was active")
        if agent.current_state is not event.state:
            raise ManagerError(
                f"agent {agent.agent_id!r} ended {event.state.value!r}, but "
                f"{agent.current_state.value!r} is active"
            )
        assert agent.state_started_at is not None
        elapsed = (event.timestamp - agent.state_started_at).total_seconds()
        if elapsed < 0:
            raise ManagerError("state end precedes its start")
        agent.durations[event.state.value] += elapsed
        task = self._tasks[event.task_id]
        task.durations[event.state.value] += elapsed
        enriched["manager"] = {"elapsed_seconds": elapsed}
        if event.state is AgentState.WORKING_CODEBASE:
            changes = file_changes or []
            enriched["manager"]["file_changes"] = changes
            for change in changes:
                for files in (agent.files, task.files):
                    totals = files.setdefault(change["path"], {"added": 0, "deleted": 0})
                    totals["added"] += change["added"]
                    totals["deleted"] += change["deleted"]
        agent.current_state = None
        agent.state_started_at = None
        agent.wait = None

    @staticmethod
    def _file_changes(details: Mapping[str, Any]) -> list[dict[str, Any]]:
        raw = details.get("files", [])
        if isinstance(raw, Mapping):
            raw = [{"path": path, **counts} for path, counts in raw.items()]
        if not isinstance(raw, list):
            raise ManagerError("details.files must be a list or path-to-counts mapping")
        changes = []
        for item in raw:
            if not isinstance(item, Mapping) or not item.get("path"):
                raise ManagerError("every file change needs a non-empty path")
            added, deleted = item.get("added"), item.get("deleted")
            if not isinstance(added, int) or not isinstance(deleted, int):
                raise ManagerError("file added/deleted counts must be integers")
            if added < 0 or deleted < 0:
                raise ManagerError("file added/deleted counts must be non-negative")
            changes.append({"path": str(item["path"]), "added": added, "deleted": deleted})
        return changes

    def _classify_wait(self, agent: _AgentRuntime, event: StateEvent) -> dict[str, Any]:
        blockers = self._unfinished_dependencies(event.task_id)
        if blockers:
            classification = "dependency"
            agents = sorted(
                {self._tasks[task_id].owner for task_id in blockers if self._tasks[task_id].owner}
            )
        elif event.state is AgentState.WAITING_AGENT or event.details.get("waiting_on_agent"):
            classification = "agent"
            waiting_on = event.details.get("waiting_on_agent")
            agents = [str(waiting_on)] if waiting_on else []
        else:
            classification = "io"
            agents = []
        wait = {
            "classification": classification,
            "blocking_tasks": blockers,
            "blocking_agents": agents,
            "ready": not blockers,
        }
        self._decision(
            "wait_classification", classification,
            "classified from the task DAG and wrapper-provided wait details",
            {"agent_id": agent.agent_id, "task_id": event.task_id, **wait},
            timestamp=event.timestamp,
        )
        return wait

    def _dependency_satisfied(self, task_id: str) -> bool:
        if self._version_readiness:
            return task_id not in self._sharing_blocks and self._verified_version(task_id) is not None
        task = self._tasks[task_id]
        return task.finished_at is not None and task.result != "failed"

    def _verified_version(self, task_id: str, *, after: int = -1) -> str | None:
        return next((version for version, record in reversed(self._versions.items())
                     if record["task_id"] == task_id and record["status"] == "available"
                     and record["sequence"] > after), None)

    def _unfinished_dependencies(self, task_id: str) -> list[str]:
        return [dep for dep in self._tasks[task_id].deps if not self._dependency_satisfied(dep)]

    def _announce_newly_ready(self, timestamp: datetime) -> None:
        for task_id, task in self._tasks.items():
            if task.finished_at is not None or task_id in self._ready_announced:
                continue
            if task.deps and not self._unfinished_dependencies(task_id):
                self._ready_announced.add(task_id)
                rationale = ("all direct dependencies have verified versions" if self._version_readiness
                             else "all direct dependencies are finished")
                self._decision(
                    "task_ready", "ready", rationale,
                    {"task_id": task_id, "owner": task.owner}, timestamp=timestamp,
                )
                if task.owner:
                    agent = self._agents[task.owner]
                    if agent.wait and agent.wait["classification"] == "dependency":
                        agent.wait = {
                            **agent.wait,
                            "blocking_tasks": [],
                            "blocking_agents": [],
                            "ready": True,
                        }

    def record_task_result(
        self,
        task_id: str,
        *,
        successful: bool,
        details: Mapping[str, Any] | None = None,
        timestamp: datetime | str | int | float | None = None,
    ) -> None:
        """Attach a later test result to a completed attempt."""
        with self._lock:
            if task_id not in self._tasks:
                raise ManagerError(f"unknown task {task_id!r}")
            task = self._tasks[task_id]
            if task.finished_at is None:
                raise ManagerError(f"task {task_id!r} is not finished")
            task.result = "succeeded" if successful else "failed"
            when = _as_utc(timestamp if timestamp is not None else self._clock())
            self._decision(
                "task_result", task.result, "recorded task verification result",
                {"task_id": task_id, "details": dict(details or {})}, timestamp=when,
            )
            self._reconcile_dependencies(when)
            self._persist_snapshot()

    def record_publish(
        self, agent_id: str, version: str, *, sequence: int, paths: Iterable[str] = (),
        verification_pending: bool = True,
    ) -> None:
        """Register an immutable publication under the agent's current task."""
        with self._lock:
            task_id = self._assigned_task(agent_id)
            if version in self._versions:
                raise ManagerError(f"version {version!r} is already published")
            self._versions[version] = {
                "task_id": task_id, "agent_id": agent_id, "sequence": sequence,
                "published_at": _iso(self._clock()), "paths": list(paths),
                "status": "pending", "withdrawal_reason": None,
                "verification": {"status": "pending" if verification_pending else "unchecked"},
            }
            self._persist_snapshot()

    def record_version_result(self, version: str, *, outcome: str, detail: str = "") -> None:
        """Attach a test outcome to a publication, even while its task is running."""
        if outcome not in ("passed", "failed", "error", "inconclusive"):
            raise ManagerError(f"invalid version verification outcome {outcome!r}")
        with self._lock:
            record = self._versions[version]
            if record["verification"]["status"] == outcome:
                return
            now = self._clock()
            record["verification"] = {"status": outcome, "detail": detail, "recorded_at": _iso(now)}
            if record["status"] != "withdrawn":
                if outcome == "failed":
                    record.update(status="withdrawn", withdrawal_reason="verification_failed")
                else:
                    record["status"] = "available" if outcome == "passed" else "pending"
            self._resume_sharing(record["task_id"], now)
            self._reconcile_dependencies(now)
            self._persist_snapshot()

    def select_version(
        self, task_id: str, *, optimistic: bool = False, allow_unchecked: bool = False,
        wait_for_latest: bool = True,
    ) -> str | None:
        """Choose code for a pull according to the configured verification policy."""
        with self._lock:
            if task_id in self._sharing_blocks:
                return None
            for version, record in reversed(self._versions.items()):
                if record["task_id"] != task_id or record["status"] == "withdrawn":
                    continue
                verification = record["verification"]["status"]
                if record["status"] == "available" or optimistic or (
                    allow_unchecked and verification == "unchecked"
                ):
                    return version
                if verification == "pending" and wait_for_latest:
                    return None
            return None

    def record_pull(self, agent_id: str, version: str, *, sequence: int) -> None:
        """Record the exact version a successful merge delivered to a consumer."""
        with self._lock:
            task_id = self._assigned_task(agent_id)
            if version not in self._versions or self._versions[version]["status"] == "withdrawn":
                raise ManagerError(f"version {version!r} cannot be pulled")
            if self._versions[version]["task_id"] in self._sharing_blocks:
                raise ManagerError(f"sharing is paused for version {version!r}")
            if sequence in self._pulls:
                raise ManagerError(f"pull sequence {sequence} is already recorded")
            self._pulls[sequence] = {
                "agent_id": agent_id, "task_id": task_id, "version": version,
                "sequence": sequence, "pulled_at": _iso(self._clock()), "retracted": False,
            }
            self._persist_snapshot()

    def _assigned_task(self, agent_id: str) -> str:
        agent = self._agents.get(agent_id)
        if agent is None or agent.current_task is None:
            raise ManagerError(f"agent {agent_id!r} has no task assignment")
        return agent.current_task

    def retract_exchange(
        self, *, versions: Iterable[str] = (), pulls: Iterable[int] = (), reason: str,
    ) -> None:
        """Apply recovery's timeline changes while retaining the published and read history."""
        with self._lock:
            if self._retract(versions, pulls, reason):
                self._reconcile_dependencies(self._clock())
                self._persist_snapshot()

    def _retract(self, versions: Iterable[str], pulls: Iterable[int], reason: str) -> bool:
        version_records = [self._versions[v] for v in versions]
        pull_records = [self._pulls[s] for s in pulls]
        changed = False
        for record in version_records:
            if record["status"] != "withdrawn":
                record.update(status="withdrawn", withdrawal_reason=reason)
                changed = True
        for record in pull_records:
            changed |= not record["retracted"]
            record["retracted"] = True
        return changed

    def apply_recovery(
        self, *, sequence: int, fault: Mapping[str, Any], targets: Mapping[str, str],
        fix_forward: Iterable[str], holds: Mapping[str, Iterable[str]],
        versions: Iterable[str], pulls: Iterable[int],
    ) -> None:
        """Adopt Part 3's plan and enforce its withdrawals and holds."""
        with self._lock:
            versions, pulls = sorted(versions), sorted(pulls)
            waits = {agent: {p: sequence for p in producers} for agent, producers in holds.items()}
            repairs = {self._assigned_task(p) for wait in waits.values() for p in wait}
            if fault.get("version") is not None:
                repairs.add(self._versions[fault["version"]]["task_id"])
            now = self._clock()
            self._retract(versions, pulls, "recovery")
            self._decision(
                "recovery_plan", "applied", "accepted recovery plan",
                {"sequence": sequence, "fault": dict(fault), "targets": dict(targets),
                 "fix_forward": sorted(fix_forward), "withdrawn_versions": versions,
                 "retracted_pulls": pulls},
                timestamp=now,
            )
            for task_id in sorted(repairs):
                self._sharing_blocks[task_id] = sequence
                self._decision("sharing_paused", "paused", "waiting for a verified replacement",
                               {"task_id": task_id, "sequence": sequence}, timestamp=now)
            for agent, wait in waits.items():
                self._recovery_holds.setdefault(agent, {}).update(wait)
                self._decision("recovery_pause", "paused", "waiting for upstream repairs",
                               {"agent_id": agent, "requirements": wait}, timestamp=now)
            self._reconcile_dependencies(now)
            self._persist_snapshot()

    def _resume_sharing(self, task_id: str, timestamp: datetime) -> None:
        since = self._sharing_blocks.get(task_id)
        if since is None or (version := self._verified_version(task_id, after=since)) is None:
            return
        del self._sharing_blocks[task_id]
        self._decision("sharing_resumed", "verified", "replacement passed verification",
                       {"task_id": task_id, "version": version, "sequence": since}, timestamp=timestamp)

    def needs_recovery_verification(self, agent_id: str) -> bool:
        with self._lock:
            return self._assigned_task(agent_id) in self._sharing_blocks

    def unchecked_replacements(self) -> list[str]:
        """Find replacement publications saved before recovery checks became mandatory."""
        with self._lock:
            latest = {}
            for version, record in self._versions.items():
                task_id = record["task_id"]
                if (task_id in self._sharing_blocks and record["status"] != "withdrawn"
                        and record["sequence"] > self._sharing_blocks[task_id]):
                    latest[task_id] = version
            return [v for v in latest.values() if self._versions[v]["verification"]["status"] == "unchecked"]

    def recovery_hold(self, agent_id: str) -> dict[str, int]:
        with self._lock:
            return dict(self._recovery_holds.get(agent_id, {}))

    def release_recovery_hold(
        self, agent_id: str, *, exhausted: Iterable[str] = (),
        interrupted: Literal["timed_out", "agent_exited"] | None = None,
    ) -> bool:
        """Resume the agent when upstream fixes pass or the runtime reports its wait ended."""
        with self._lock:
            hold = self._recovery_holds.get(agent_id)
            if not hold:
                return True
            verified = {}
            for producer, since in hold.items():
                task = self._assigned_task(producer)
                if task not in self._sharing_blocks and (version := self._verified_version(task, after=since)):
                    verified[producer] = version
            missing = hold.keys() - verified.keys()
            if missing and interrupted is None and not missing.issubset(exhausted):
                return False
            del self._recovery_holds[agent_id]
            kind = "recovery_cancelled" if interrupted == "agent_exited" else "recovery_resume"
            outcome = "verified"
            if kind == "recovery_cancelled" or missing:
                outcome = interrupted or "upstream_exhausted"
            self._decision(kind, outcome, "upstream recovery wait ended",
                           {"agent_id": agent_id, "requirements": hold, "versions": verified,
                            "unresolved": sorted(missing)})
            self._persist_snapshot()
            return True

    def recovery_state(self) -> dict[str, Any]:
        with self._lock:
            return deepcopy({
                "holds": self._recovery_holds, "sharing_blocks": self._sharing_blocks,
                "decisions": [d for d in self._decisions if d["kind"].startswith(("recovery_", "sharing_"))],
            })

    def restore_recovery(self, state: Mapping[str, Any]) -> None:
        with self._lock:
            self._recovery_holds = deepcopy(state.get("holds", {}))
            self._sharing_blocks = deepcopy(state.get("sharing_blocks", {}))
            for d in state.get("decisions", []):
                self._decision(d["kind"], d["outcome"], d["rationale"], d["context"],
                               timestamp=_as_utc(d["timestamp"]))
            now = self._clock()
            for task_id in list(self._sharing_blocks):
                self._resume_sharing(task_id, now)
            self._reconcile_dependencies(now)
            self._persist_snapshot()

    def exchange_state(self) -> dict[str, Any]:
        with self._lock:
            return deepcopy({"versions": self._versions, "pulls": list(self._pulls.values())})

    def restore_exchange(self, state: Mapping[str, Any]) -> None:
        """Restore the version records saved alongside the recovery timeline."""
        with self._lock:
            # Snapshot JSON sorts keys, so restore by publication order.
            self._versions = dict(sorted(deepcopy(state["versions"]).items(),
                                         key=lambda item: item[1]["sequence"]))
            self._pulls = {p["sequence"]: p for p in deepcopy(state["pulls"])}
            self._reconcile_dependencies(self._clock())
            self._persist_snapshot()

    def _reconcile_dependencies(self, timestamp: datetime) -> None:
        """Refresh readiness and active dependency waits after verification changes."""
        for task_id, task in self._tasks.items():
            if task.finished_at is not None:
                continue
            blockers = self._unfinished_dependencies(task_id)
            if blockers and task_id in self._ready_announced:
                self._ready_announced.remove(task_id)
                self._decision(
                    "task_blocked", "blocked",
                    ("a prerequisite no longer satisfies verified-version readiness" if self._version_readiness
                     else "a dependency no longer has a successful result"),
                    {"task_id": task_id, "blocking_tasks": blockers},
                    timestamp=timestamp,
                )
            if task.owner:
                agent = self._agents[task.owner]
                if agent.wait and agent.wait["classification"] == "dependency":
                    agent.wait = {
                        **agent.wait,
                        "blocking_tasks": blockers,
                        "blocking_agents": sorted({
                            self._tasks[dep].owner
                            for dep in blockers
                            if self._tasks[dep].owner
                        }),
                        "ready": not blockers,
                    }
        self._announce_newly_ready(timestamp)

    def request_transfer(
        self,
        task_id: str,
        *,
        source_agent: str,
        target_agent: str,
        reason: str,
        timestamp: datetime | str | int | float | None = None,
    ) -> dict[str, Any]:
        """Validate a proposed transfer without changing task ownership.

        An approved request reserves the task/target. Ownership changes only in
        :meth:`complete_transfer`, after the source has closed its current state
        and a handoff record is supplied.
        """
        with self._lock:
            when = _as_utc(timestamp if timestamp is not None else self._clock())
            transfer_id = f"transfer-{uuid.uuid4().hex[:12]}"
            detail = self._transfer_rejection(task_id, source_agent, target_agent)
            status = "rejected" if detail else "approved"
            transfer = _Transfer(
                transfer_id, task_id, source_agent, target_agent, reason,
                status, when, when, detail=detail,
            )
            self._transfers[transfer_id] = transfer
            if status == "approved":
                self._tasks[task_id].active_transfer = transfer_id
            self._transfer_update(transfer)
            self._decision(
                "transfer_request", status, detail or "task and target are eligible",
                {"transfer_id": transfer_id, "task_id": task_id,
                 "source_agent": source_agent, "target_agent": target_agent},
                timestamp=when,
            )
            self._persist_snapshot()
            return transfer.to_dict()

    def _transfer_rejection(self, task_id: str, source: str, target: str) -> str:
        if task_id not in self._tasks:
            return f"unknown task {task_id!r}"
        if source not in self._agents:
            return f"unknown source agent {source!r}"
        if target not in self._agents:
            return f"unknown target agent {target!r}"
        task = self._tasks[task_id]
        if source == target:
            return "source and target must differ"
        if task.owner != source:
            return f"source does not own task (owner is {task.owner!r})"
        if task.finished_at is not None:
            return "finished tasks cannot be transferred"
        if task.active_transfer is not None:
            return f"task already has active transfer {task.active_transfer!r}"
        target_reservation = self._target_reservation(target)
        if target_reservation is not None:
            return f"target is reserved by transfer {target_reservation!r}"
        target_runtime = self._agents[target]
        if target_runtime.current_task is not None:
            target_task = self._tasks[target_runtime.current_task]
            if target_task.finished_at is None:
                return f"target owns unfinished task {target_runtime.current_task!r}"
        return ""

    def _target_reservation(self, agent_id: str) -> str | None:
        return next((
            transfer.transfer_id
            for transfer in self._transfers.values()
            if transfer.status == "approved" and transfer.target_agent == agent_id
        ), None)

    def complete_transfer(
        self,
        transfer_id: str,
        *,
        handoff: Mapping[str, Any],
        timestamp: datetime | str | int | float | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            transfer = self._require_approved_transfer(transfer_id)
            if not handoff:
                raise ManagerError("a non-empty handoff record is required")
            source = self._agents[transfer.source_agent]
            target = self._agents[transfer.target_agent]
            if source.current_state is not None:
                raise ManagerError(
                    f"source agent {source.agent_id!r} must end its active state before handoff"
                )
            if target.current_state not in (None, AgentState.DONE):
                raise ManagerError(
                    f"target agent {target.agent_id!r} must be idle or done before handoff"
                )
            if target.current_task is not None:
                target_task = self._tasks[target.current_task]
                if target_task.finished_at is None:
                    raise ManagerError(
                        f"target agent {target.agent_id!r} now owns unfinished task "
                        f"{target.current_task!r}"
                    )
            task = self._tasks[transfer.task_id]
            when = _as_utc(timestamp if timestamp is not None else self._clock())
            task.owner = target.agent_id
            task.active_transfer = None
            source.current_task = None
            target.current_task = task.task_id
            # Recovery holds name agents: the one waiting, and the producers it waits on. Both follow the task.
            if source.agent_id in self._recovery_holds:
                self._recovery_holds[target.agent_id] = self._recovery_holds.pop(source.agent_id)
            for wait in self._recovery_holds.values():
                if source.agent_id in wait:
                    wait[target.agent_id] = wait.pop(source.agent_id)
            if target.current_state is AgentState.DONE:
                target.current_state = None
                target.state_started_at = None
                target.wait = None
            transfer.status = "completed"
            transfer.completed_at = when
            transfer.handoff = dict(handoff)
            self._transfer_update(transfer)
            self._decision(
                "transfer_complete", "completed", "target accepted the recorded handoff",
                {"transfer_id": transfer_id, "task_id": task.task_id,
                 "source_agent": source.agent_id, "target_agent": target.agent_id},
                timestamp=when,
            )
            self._persist_snapshot()
            return transfer.to_dict()

    def cancel_transfer(
        self,
        transfer_id: str,
        *,
        reason: str,
        timestamp: datetime | str | int | float | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            transfer = self._require_approved_transfer(transfer_id)
            when = _as_utc(timestamp if timestamp is not None else self._clock())
            self._tasks[transfer.task_id].active_transfer = None
            transfer.status = "cancelled"
            transfer.completed_at = when
            transfer.detail = reason
            self._transfer_update(transfer)
            self._decision(
                "transfer_cancel", "cancelled", reason,
                {"transfer_id": transfer_id, "task_id": transfer.task_id}, timestamp=when,
            )
            self._persist_snapshot()
            return transfer.to_dict()

    def _require_approved_transfer(self, transfer_id: str) -> _Transfer:
        if transfer_id not in self._transfers:
            raise ManagerError(f"unknown transfer {transfer_id!r}")
        transfer = self._transfers[transfer_id]
        if transfer.status != "approved":
            raise ManagerError(f"transfer {transfer_id!r} is {transfer.status}, not approved")
        return transfer

    def _transfer_update(self, transfer: _Transfer) -> None:
        if self._journal:
            self._journal.append("transfers", transfer.to_dict())

    def _decision(
        self,
        kind: str,
        outcome: str,
        rationale: str,
        context: Mapping[str, Any],
        *,
        timestamp: datetime | None = None,
    ) -> dict[str, Any]:
        decision = {
            "decision_id": f"decision-{len(self._decisions) + 1:06d}",
            "timestamp": _iso(_as_utc(timestamp if timestamp is not None else self._clock())),
            "kind": kind,
            "outcome": outcome,
            "rationale": rationale,
            "context": dict(context),
        }
        self._decisions.append(decision)
        if self._journal:
            self._journal.append("decisions", decision)
        return decision

    def snapshot(
        self, *, timestamp: datetime | str | int | float | None = None
    ) -> dict[str, Any]:
        """Return the stable Part 2 -> Part 3 recovery contract."""
        with self._lock:
            now = _as_utc(timestamp if timestamp is not None else self._clock())
            tasks = {}
            for task_id, task in self._tasks.items():
                blockers = self._unfinished_dependencies(task_id)
                status = self._task_status(task, blockers)
                tasks[task_id] = {
                    "dependencies": list(task.deps),
                    "blocking_tasks": blockers,
                    "latest_verified_version": self._verified_version(task_id),
                    "owner": task.owner,
                    "status": status,
                    "finished_at": _iso(task.finished_at),
                    "result": task.result,
                    "active_transfer": task.active_transfer,
                    "sharing_paused": task_id in self._sharing_blocks,
                    "state_durations_seconds": dict(sorted(task.durations.items())),
                    "file_changes": dict(sorted(task.files.items())),
                    "metrics": dict(sorted(task.metrics.items())),
                }
            agents = {}
            for agent_id, agent in self._agents.items():
                current_elapsed = None
                if agent.state_started_at is not None:
                    current_elapsed = max(0.0, (now - agent.state_started_at).total_seconds())
                agents[agent_id] = {
                    "task_id": agent.current_task,
                    "state": agent.current_state.value if agent.current_state else None,
                    "state_started_at": _iso(agent.state_started_at),
                    "current_state_elapsed_seconds": current_elapsed,
                    "last_event_at": _iso(agent.last_event_at),
                    "state_durations_seconds": dict(sorted(agent.durations.items())),
                    "state_start_counts": dict(sorted(agent.state_starts.items())),
                    "file_changes": dict(sorted(agent.files.items())),
                    "metrics": dict(sorted(agent.metrics.items())),
                    "wait": agent.wait,
                    "recovery_hold": dict(self._recovery_holds.get(agent_id, {})),
                }
            return {
                "schema_version": SCHEMA_VERSION,
                "readiness_policy": "verified_versions" if self._version_readiness else "task_completion",
                **self.exchange_state(),
                "generated_at": _iso(now),
                "agents": agents,
                "tasks": tasks,
                "next_actions": {
                    "ready_unassigned_tasks": sorted(
                        task_id for task_id, task in self._tasks.items()
                        if tasks[task_id]["status"] == "ready" and task.owner is None
                    ),
                    "dependency_blocked_agents": sorted(
                        agent_id for agent_id, agent in self._agents.items()
                        if agent.wait and agent.wait["classification"] == "dependency"
                        and not agent.wait["ready"]
                    ),
                    "available_agents": sorted(
                        agent_id for agent_id, agent in self._agents.items()
                        if agent.current_task is None
                        or self._tasks[agent.current_task].finished_at is not None
                    ),
                },
                "event_count": len(self._events),
                "decision_count": len(self._decisions),
                "transfer_count": len(self._transfers),
                "decisions": list(self._decisions),
                "transfers": [transfer.to_dict() for transfer in self._transfers.values()],
            }

    @staticmethod
    def _task_status(task: _TaskRuntime, blockers: list[str]) -> str:
        if task.result == "failed":
            return "failed"
        if task.finished_at is not None:
            return "completed"
        if task.active_transfer:
            return "transferring"
        if blockers:
            return "blocked"
        if task.owner is None:
            return "ready"
        return "active"

    def write_snapshot(self) -> Path | None:
        with self._lock:
            return self._journal.write_snapshot(self.snapshot()) if self._journal else None

    def _persist_snapshot(self) -> None:
        if self._journal:
            self._journal.write_snapshot(self.snapshot())
