"""Part 1: individual agent tracking (wrapper + log).

An :class:`AgentTracker` wraps one agent. It watches the agent's model steps and
shell commands, decides which of the five Part 2 states the agent is in, and on
every *state change* emits two :class:`~arcade_bench.manager.StateEvent` records:
an ``end`` for the old state and a ``start`` for the new one. Each event is
appended to the agent's own JSONL log and forwarded to a sink (normally
``AgentManager.ingest``).

Start entries                          End entries
- working_codebase: time, command      - per-file lines added/deleted
- waiting_agent / waiting_io: time,    - time elapsed while waiting
  what it is waiting on
- done: time, exit status              - (explicit reopen before another attempt)
- working_non_codebase: time, command  - time elapsed

Activity start/end events carry cumulative ``details.metrics`` (tokens, cost, steps,
commands, lines, files, code complexity, static DAG position). The manager keeps
the latest value of each metric in its snapshot for Part 3. End events also carry
the tokens spent inside that interval under ``details.tokens``.

Time attribution: a model step's thinking time and tokens belong to the state of
the command that step produces. The transition is therefore back-dated to the
start of the step once its first command is known.
"""

from __future__ import annotations

import ast
import difflib
import json
import re
import subprocess
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping

from .manager import AgentState, EventKind, StateEvent

SUBMIT_MARKER = "COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"
TOKEN_KEYS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


# --------------------------------------------------------------------------- #
# Command classification
# --------------------------------------------------------------------------- #

_SEG = r"(?:^|[;&|(`]\s*|\$\(\s*)"  # start of a shell command segment
_MUTATION = re.compile(
    _SEG + r"(?:git\s+(?:apply|am|checkout|restore|mv|rm|stash)|patch|sed\s+(?:-\w*\s+)*-i"
    r"|perl\s+-\w*i|mv|cp|rm|touch|mkdir|rmdir|tee|truncate|ln)\b"
    r"|(?<![0-9&])>>?\s*(?!&|/dev/null)\S"  # output redirection to a file
    r"|<<"                                   # heredoc, usually `python - <<EOF` or `cat <<EOF >`
    r"|" + _SEG + r"python[0-9.]*\s+(?!-m\s+pytest)(?!-c\b)\S+\.py\b"
)
_IO = re.compile(
    _SEG + r"(?:timeout\s+\S+\s+)?(?P<r>pytest|python[0-9.]*\s+-m\s+(?:pytest|pip|unittest)|pip3?|uv"
    r"|sleep|curl|wget|tox|nox|make|npm|yarn|apt(?:-get)?|brew"
    r"|git\s+(?:fetch|clone|pull|push|submodule))\b"
)
_NON_CODEBASE = {
    "echo", "printf", "env", "printenv", "which", "type", "whoami", "date", "pwd",
    "uname", "hostname", "true", "false", "id", "nproc", "df", "free", "ps",
}


@dataclass(frozen=True)
class Classification:
    state: AgentState
    details: dict[str, Any]


def classify_command(command: str, workdir: Path | None = None) -> Classification:
    """Pre-execution guess of the state a command puts the agent in.

    Order matters: anything that may write files is codebase work, even if it
    also sleeps or runs tests. Read-only inspection of the repo (cat, grep, ls,
    git diff, ...) is also codebase work. File changes observed afterwards are
    authoritative; see :meth:`AgentTracker.command_finished`.
    """
    text = command.strip()
    if _MUTATION.search(text):
        return Classification(AgentState.WORKING_CODEBASE, {})
    io = _IO.search(text)
    if io:
        resource = re.sub(r"\s+", " ", io.group("r"))
        resource = "pytest" if "pytest" in resource else resource.split()[0]
        return Classification(AgentState.WAITING_IO, {"resource": resource})
    first = text.split(maxsplit=1)[0] if text else ""
    if first in _NON_CODEBASE:
        return Classification(AgentState.WORKING_NON_CODEBASE, {})
    cd = re.match(r"cd\s+(\S+)", text)
    if cd and workdir is not None and cd.group(1).startswith("/"):
        target = Path(cd.group(1))
        if target != workdir and workdir not in target.parents:
            return Classification(AgentState.WORKING_NON_CODEBASE, {"cwd": str(target)})
    return Classification(AgentState.WORKING_CODEBASE, {})


# --------------------------------------------------------------------------- #
# Workspace observation (per-file line deltas)
# --------------------------------------------------------------------------- #

@dataclass
class _FileState:
    stamp: tuple[int, int]
    lines: list[str] | None  # None: binary or unreadable


def line_delta(before: list[str] | None, after: list[str] | None) -> tuple[int, int]:
    a, b = before or [], after or []
    added = deleted = 0
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if op in ("replace", "delete"):
            deleted += i2 - i1
        if op in ("replace", "insert"):
            added += j2 - j1
    return added, deleted


def cyclomatic_complexity(source: str) -> int | None:
    """McCabe-style count for a whole module: 1 + functions + decision points."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return None
    score = 1
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.If, ast.IfExp,
                             ast.For, ast.AsyncFor, ast.While, ast.ExceptHandler, ast.Assert)):
            score += 1
        elif isinstance(node, ast.BoolOp):
            score += len(node.values) - 1
        elif isinstance(node, ast.comprehension):
            score += 1 + len(node.ifs)
        elif hasattr(ast, "match_case") and isinstance(node, ast.match_case):
            score += 1
    return score


class WorkspaceObserver:
    """Line-level view of a workspace, shared by every agent that writes to it.

    Each change is reported exactly once, to the first command that finishes
    after it happened. If another command overlapped that window (shared mode),
    the attribution is reported as ``ambiguous`` rather than guessed.
    """

    def __init__(self, root: Path):
        self.root = Path(root).resolve()
        self._lock = threading.Lock()
        self._next_window = 0
        self._active: set[int] = set()
        self._overlapped: set[int] = set()
        self._files = self._scan({})
        self._baseline = {path: state.lines for path, state in self._files.items()}

    def _paths(self) -> set[str]:
        proc = subprocess.run(
            ["git", "ls-files", "-z", "-c", "-o", "--exclude-standard"],
            cwd=self.root, capture_output=True, text=True,
        )
        if proc.returncode == 0:
            return {p for p in proc.stdout.split("\0") if p}
        return {
            str(p.relative_to(self.root)) for p in self.root.rglob("*")
            if p.is_file() and ".git" not in p.relative_to(self.root).parts
        }

    def _scan(self, previous: Mapping[str, _FileState]) -> dict[str, _FileState]:
        current = {}
        for rel in self._paths() | previous.keys():
            path = self.root / rel
            try:
                st = path.stat()
            except OSError:
                continue  # deleted
            if not path.is_file():
                continue
            stamp = (st.st_mtime_ns, st.st_size)
            old = previous.get(rel)
            if old is not None and old.stamp == stamp:
                current[rel] = old
                continue
            try:
                lines = path.read_text(encoding="utf-8").splitlines()
            except (OSError, UnicodeDecodeError):
                lines = None
            current[rel] = _FileState(stamp, lines)
        return current

    def begin(self) -> int:
        with self._lock:
            window = self._next_window
            self._next_window += 1
            if self._active:
                self._overlapped.update(self._active)
                self._overlapped.add(window)
            self._active.add(window)
            return window

    def end(self, window: int) -> tuple[dict[str, dict[str, Any]], bool]:
        """Return ``(changes since the last observation, exclusive?)``."""
        with self._lock:
            self._active.discard(window)
            exclusive = window not in self._overlapped
            self._overlapped.discard(window)
            new = self._scan(self._files)
            changes: dict[str, dict[str, Any]] = {}
            for rel in sorted(new.keys() | self._files.keys()):
                old, cur = self._files.get(rel), new.get(rel)
                if old is not None and cur is not None and (
                    old is cur or (old.lines is not None and old.lines == cur.lines)
                ):
                    continue  # untouched, or touched with identical content
                added, deleted = line_delta(old.lines if old else [], cur.lines if cur else [])
                change: dict[str, Any] = {"added": added, "deleted": deleted}
                if (old and old.lines is None) or (cur and cur.lines is None):
                    change["binary"] = True
                if old is None:
                    change["created"] = True
                if cur is None:
                    change["removed"] = True
                changes[rel] = change
            self._files = new
            return changes, exclusive

    def complexity(self, paths: set[str]) -> tuple[int, int]:
        """``(current, current - baseline)`` complexity summed over Python ``paths``."""
        with self._lock:
            current = delta = 0
            for rel in paths:
                if not rel.endswith(".py"):
                    continue
                state = self._files.get(rel)
                now = cyclomatic_complexity("\n".join(state.lines)) if state and state.lines is not None else 0
                base_lines = self._baseline.get(rel)
                base = cyclomatic_complexity("\n".join(base_lines)) if base_lines is not None else 0
                current += now or 0
                delta += (now or 0) - (base or 0)
            return current, delta


# --------------------------------------------------------------------------- #
# Token accounting
# --------------------------------------------------------------------------- #

def agent_token_source(agent) -> Callable[[], dict[str, Any]]:
    """Live cumulative tokens/cost for an ``InstrumentedAgent``, including the in-flight step."""
    from .agent import _usage

    def totals() -> dict[str, Any]:
        tokens = {k: sum(s.get(k, 0) for s in agent.step_log) for k in TOKEN_KEYS}
        responses = sum(m.get("role") == "assistant" for m in agent.messages)
        if responses > len(agent.step_log) and agent.messages and agent.messages[-1].get("role") == "assistant":
            for key, value in _usage(agent.messages[-1]).items():
                tokens[key] += value
        tokens["total_tokens"] = tokens["input_tokens"] + tokens["output_tokens"]
        return {"tokens": tokens, "cost_usd": round(agent.cost, 6), "model_calls": agent.n_calls}

    return totals


def _zero_tokens() -> dict[str, Any]:
    return {"tokens": {**{k: 0 for k in TOKEN_KEYS}, "total_tokens": 0}, "cost_usd": 0.0, "model_calls": 0}


# --------------------------------------------------------------------------- #
# Tracker
# --------------------------------------------------------------------------- #

@dataclass
class _Command:
    window: int | None
    state: AgentState
    started_at: datetime


class AgentTracker:
    """State-change wrapper and log for one agent working on one task."""

    def __init__(
        self,
        agent_id: str,
        task_id: str,
        *,
        sink: Callable[[StateEvent], Any] | None = None,
        log_path: Path | None = None,
        observer: WorkspaceObserver | None = None,
        token_source: Callable[[], Mapping[str, Any]] | None = None,
        static_metrics: Mapping[str, Any] | None = None,
        classifier: Callable[[str, Path | None], Classification] = classify_command,
        clock: Callable[[], datetime] = _utc_now,
    ):
        self.agent_id = agent_id
        self.task_id = task_id
        self.sink = sink
        self.log_path = Path(log_path) if log_path else None
        self.observer = observer
        self.token_source = token_source or _zero_tokens
        self.static_metrics = dict(static_metrics or {})
        self.classifier = classifier
        self.clock = clock
        self.errors: list[dict[str, Any]] = []
        self.events: list[dict[str, Any]] = []
        self._lock = threading.RLock()
        self._state: AgentState | None = None
        self._state_started: datetime | None = None
        self._last_ts: datetime | None = None
        self._interval_files: dict[str, dict[str, int]] = {}
        self._interval_ambiguous = False
        self._interval_commands = 0
        self._interval_tokens: dict[str, Any] = _zero_tokens()
        self._step_started: datetime | None = None
        self._step_tokens: dict[str, Any] = _zero_tokens()
        self._step_transitioned = False
        self._finished = False
        self.commands = 0
        self.failed_commands = 0
        self.reclassified_commands = 0
        self.files: dict[str, dict[str, int]] = {}
        if self.log_path:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)

    # ---- public lifecycle ------------------------------------------------ #

    @property
    def state(self) -> AgentState | None:
        return self._state

    def begin(self, details: Mapping[str, Any] | None = None) -> None:
        """The agent starts its task; before any command it is planning codebase work."""
        with self._lock:
            self._transition(AgentState.WORKING_CODEBASE, self.clock(), {"trigger": "begin", **(details or {})})

    def on_step(self, agent=None, step_index: int | None = None) -> None:
        """``InstrumentedAgent`` step hook: remember when the model step began."""
        with self._lock:
            self._step_started = self.clock()
            self._step_tokens = self.token_source()
            self._step_transitioned = False

    def command_started(self, command: str, *, workdir: Path | None = None) -> _Command:
        with self._lock:
            now = self.clock()
            if SUBMIT_MARKER in command:
                state, details = self._state or AgentState.WORKING_CODEBASE, {}
            else:
                guess = self.classifier(command, workdir or (self.observer.root if self.observer else None))
                state, details = guess.state, guess.details
            # Back-date only the first transition of a step to the step's start, so
            # the step's thinking time and tokens go to the state it chose.
            when, tokens_at = now, None
            if self._step_started is not None and not self._step_transitioned:
                when, tokens_at = self._step_started, self._step_tokens
            self._step_transitioned = True
            self._transition(state, when, {"trigger": "command", "command": command[:500], **details},
                             tokens_at=tokens_at)
            self.commands += 1
            self._interval_commands += 1
            window = self.observer.begin() if self.observer else None
            return _Command(window, state, now)

    def command_finished(self, handle: _Command, output: Mapping[str, Any] | None = None) -> None:
        with self._lock:
            now = self.clock()
            returncode = (output or {}).get("returncode")
            if returncode not in (0, None):
                self.failed_commands += 1
            if handle.window is None:
                return
            changes, exclusive = self.observer.end(handle.window)
            if not changes:
                return
            if self._state is not AgentState.WORKING_CODEBASE:
                # The pre-execution guess missed a write; the observed change wins.
                self.reclassified_commands += 1
                self._transition(AgentState.WORKING_CODEBASE, now,
                                 {"trigger": "reclassified", "reclassified_from": self._state.value})
            self._interval_ambiguous |= not exclusive
            for path, change in changes.items():
                for bucket in (self._interval_files, self.files):
                    totals = bucket.setdefault(path, {"added": 0, "deleted": 0})
                    totals["added"] += change["added"]
                    totals["deleted"] += change["deleted"]

    @contextmanager
    def track_command(self, command: str, *, workdir: Path | None = None) -> Iterator[dict]:
        """Wrap one command; put its output dict in the yielded mapping as ``output``."""
        handle = self.command_started(command, workdir=workdir)
        result: dict[str, Any] = {}
        try:
            yield result
        finally:
            self.command_finished(handle, result.get("output"))

    @contextmanager
    def waiting_on_agent(self, other_agent: str, *, reason: str = "") -> Iterator[None]:
        """Explicit wait on another agent (e.g. for its output or a lock)."""
        with self._lock:
            resume = self._state if self._state not in (None, AgentState.WAITING_AGENT) else AgentState.WORKING_CODEBASE
            self._transition(AgentState.WAITING_AGENT, self.clock(),
                             {"waiting_on_agent": other_agent, "reason": reason})
        try:
            yield
        finally:
            with self._lock:
                self._transition(resume, self.clock(), {"trigger": "wait_ended"})

    def finish(self, *, exit_status: str = "", successful: bool | None = None,
               error: str | None = None) -> None:
        """End the current state and mark this attempt done."""
        with self._lock:
            if self._finished:
                return
            details: dict[str, Any] = {"exit_status": exit_status, "error": error}
            if successful is not None:
                details["successful"] = successful
            self._transition(AgentState.DONE, self.clock(), details)
            self._finished = True

    def release(self, *, reason: str) -> None:
        """End the current state without finishing: the agent hands its unfinished task to another agent.

        Part 2's transfer protocol needs the source agent idle (no open state) while the task stays unfinished,
        so that the agent taking it over can continue it. Once the transfer completes, this tracker is not used
        again. If it does not complete, the agent can still :meth:`finish`.
        """
        with self._lock:
            if self._finished or self._state is None:
                return
            now = self.clock()
            when = max(now, self._last_ts) if self._last_ts is not None else now
            details = self._end_details(when, self.token_source(), self.metrics())
            self._emit(EventKind.END, self._state, when, {**details, "released": reason})
            self._state = None
            self._state_started = None

    def reopen(self, *, reason: str) -> bool:
        """Clear a completed attempt and emit a replayable reopening event."""
        with self._lock:
            if not self._finished:
                return False
            now = self.clock()
            when = max(now, self._last_ts) if self._last_ts is not None else now
            self._emit(EventKind.REOPEN, AgentState.DONE, when, {"reason": reason})
            self._finished = False
            self._state = None
            self._state_started = None
            self._step_started = None
            return True

    def restore_completion(self, finished_at: datetime) -> None:
        """Seed a new tracker from a replayed done event without writing it twice."""
        with self._lock:
            self._finished = True
            self._state = AgentState.DONE
            self._state_started = self._last_ts = finished_at

    def metrics(self) -> dict[str, Any]:
        live = self.token_source()
        tokens = dict(live.get("tokens", {}))
        out: dict[str, Any] = {
            **self.static_metrics,
            "model_calls": live.get("model_calls", 0),
            "cost_usd": live.get("cost_usd", 0.0),
            **{f"tokens_{k.removesuffix('_tokens')}": v for k, v in tokens.items()},
            "commands": self.commands,
            "failed_commands": self.failed_commands,
            "files_touched": len(self.files),
            "lines_added": sum(f["added"] for f in self.files.values()),
            "lines_deleted": sum(f["deleted"] for f in self.files.values()),
        }
        if self.observer:
            current, delta = self.observer.complexity(set(self.files))
            out["code_complexity_touched"] = current
            out["code_complexity_delta"] = delta
        return out

    def summary(self) -> dict[str, Any]:
        with self._lock:
            return {
                "state": self._state.value if self._state else None,
                "event_count": len(self.events),
                "sink_errors": list(self.errors),
                "reclassified_commands": self.reclassified_commands,
                "file_changes": dict(sorted(self.files.items())),
                "metrics": self.metrics(),
            }

    # ---- internals -------------------------------------------------------- #

    def _transition(self, new: AgentState, when: datetime, start_details: Mapping[str, Any],
                    *, tokens_at: Mapping[str, Any] | None = None) -> None:
        """``tokens_at``: cumulative token totals as of ``when`` (defaults to now)."""
        if self._finished:
            return
        if self._last_ts is not None and when < self._last_ts:
            when = self._last_ts  # keep per-agent timestamps monotonic
        if self._state is new:
            return
        metrics = self.metrics()
        tokens_at = dict(tokens_at) if tokens_at is not None else self.token_source()
        if self._state is not None:
            self._emit(EventKind.END, self._state, when, self._end_details(when, tokens_at, metrics))
        self._state = new
        self._state_started = when
        self._interval_files = {}
        self._interval_ambiguous = False
        self._interval_commands = 0
        self._interval_tokens = tokens_at
        self._emit(EventKind.START, new, when, {**start_details, "metrics": metrics})

    def _end_details(self, when: datetime, tokens_at: Mapping[str, Any], metrics: Mapping[str, Any]) -> dict[str, Any]:
        assert self._state_started is not None
        end_details: dict[str, Any] = {
            "elapsed_seconds": round((when - self._state_started).total_seconds(), 6),
            "commands": self._interval_commands,
            "tokens": self._token_delta(self._interval_tokens, tokens_at),
            "metrics": metrics,
        }
        if self._state is AgentState.WORKING_CODEBASE:
            end_details["files"] = [
                {"path": path, **counts} for path, counts in sorted(self._interval_files.items())
            ]
            end_details["attribution"] = "ambiguous" if self._interval_ambiguous else "exclusive"
        return end_details

    @staticmethod
    def _token_delta(start: Mapping[str, Any], now: Mapping[str, Any]) -> dict[str, Any]:
        delta = {k: now["tokens"].get(k, 0) - start["tokens"].get(k, 0) for k in now.get("tokens", {})}
        delta["cost_usd"] = round(now.get("cost_usd", 0.0) - start.get("cost_usd", 0.0), 6)
        delta["model_calls"] = now.get("model_calls", 0) - start.get("model_calls", 0)
        return delta

    def _emit(self, kind: EventKind, state: AgentState, when: datetime, details: Mapping[str, Any]) -> None:
        event = StateEvent(agent_id=self.agent_id, task_id=self.task_id, kind=kind,
                           state=state, timestamp=when, details=details)
        record = event.to_dict()
        self._last_ts = when
        if self.sink is not None:
            try:
                self.sink(event)
            except Exception as exc:  # tracking must never crash the agent
                record["sink_error"] = repr(exc)
                self.errors.append({"event": event.to_dict(), "error": repr(exc)})
        self.events.append(record)
        if self.log_path:
            with self.log_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, sort_keys=True) + "\n")
                handle.flush()


def dag_metrics(dependencies: Mapping[str, list[str]], task_id: str) -> dict[str, int]:
    """Static priority/complexity signals: how much of the DAG sits above and below a task."""
    def closure(start: str, edges: Mapping[str, list[str]]) -> set[str]:
        seen: set[str] = set()
        stack = list(edges.get(start, []))
        while stack:
            node = stack.pop()
            if node not in seen:
                seen.add(node)
                stack.extend(edges.get(node, []))
        return seen

    dependents: dict[str, list[str]] = {t: [] for t in dependencies}
    for task, deps in dependencies.items():
        for dep in deps:
            dependents[dep].append(task)
    return {
        "dag_upstream_tasks": len(closure(task_id, dependencies)),
        "dag_downstream_tasks": len(closure(task_id, dependents)),
        "dag_direct_dependents": len(dependents[task_id]),
    }
