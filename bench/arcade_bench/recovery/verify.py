"""Fault detection for published versions, using the harness's own hidden-test grading.

``HiddenTestVerifier`` grades a version with its task's hidden test and the regression suite
(``tasks.grade``), in a throwaway worktree checked out at the version's commit. Regression is the original
suite as of the base commit; tests the agents wrote (golden snapshots) do not decide the verdict.
Each version is graded at most once.

When an agent in ``check`` publishes, :meth:`verify` walks the new version's *upstream closure*, upstream
first, and blames the earliest failing version. So B's publish failing because of A's broken ``flatten``
reports A's version, and a publish that passes its own check still catches an unverified upstream version.
``check`` decides *when* faults are found. A scenario uses it to model a bug that slips past its author's
checks and is caught only downstream, earlier or later.

The controller runs :meth:`verify` on a background worker, outside its lock (see ``controller.py``).
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterable
from pathlib import Path

from ..tasks import TaskSet, create_worktree, grade, remove_worktree


def _detail(result: dict) -> str:
    for part in ("hidden", "regression"):
        if not result[part]["ok"]:
            lines = result[part]["tail"].strip().splitlines()
            return f"{part} tests failed: {lines[-1] if lines else 'no output'}"
    return "ok"


class HiddenTestVerifier:
    def __init__(self, ts: TaskSet, scratch_dir: Path, *, check: Iterable[str] | None = None,
                 task_of: dict[str, str] | None = None) -> None:
        self.ts = ts
        self.scratch = Path(scratch_dir)
        self.check = set(check) if check is not None else None
        self.task_of = task_of or {}
        self.cache: dict[str, dict] = {}
        self.history: list[dict] = []
        self._lock = threading.Lock()

    def should_check(self, agent: str) -> bool:
        return self.check is None or agent in self.check

    def result(self, version: str, commit: str) -> dict:
        with self._lock:
            if version in self.cache:
                return self.cache[version]
        agent = version.split("@")[0]
        task = self.task_of.get(agent, agent)
        wd = create_worktree(self.scratch / version.replace("@", "-"), commit)
        try:
            graded = grade(self.ts, task, wd)
        finally:
            remove_worktree(wd)
        entry = {"version": version, "task": task, "pass": graded["pass"], "detail": _detail(graded)}
        with self._lock:
            self.cache[version] = entry
            self.history.append(entry)
        return entry

    def verify(self, closure: list[str], commits: dict[str, str], skip: set[str] = frozenset(), *,
               on_result: Callable[[dict], None] | None = None) -> tuple[str, str] | None:
        """``closure`` is upstream first, ending with the new version. Returns ``(faulty, detail)`` or None."""
        for version in closure:
            if version in skip:
                continue
            entry = self.result(version, commits[version])
            if on_result is not None:
                on_result(entry)
            if not entry["pass"]:
                return version, entry["detail"]
        return None

    def to_state(self) -> dict:
        with self._lock:
            return {"cache": dict(self.cache), "history": list(self.history)}

    def load_state(self, state: dict) -> None:
        with self._lock:
            self.cache = dict(state.get("cache", {}))
            self.history = list(state.get("history", []))
