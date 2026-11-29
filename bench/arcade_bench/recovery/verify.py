"""Fault detection for published versions, using the harness's own hidden-test grading.

``HiddenTestVerifier`` is a ``Verifier`` for :class:`RecoveryController`. It grades a newly published
version with that task's hidden test and the 228-test regression suite (``tasks.grade``), in a
throwaway worktree checked out at the version's commit. If the grade fails, it blames the *earliest*
failing version in the upstream closure. B failing because A's ``flatten`` is broken therefore
reports A's version, not B's.

``check`` limits which agents' publishes are verified. This is how a scenario models a bug that slips
past its own author's checks and is only caught downstream.
"""

from __future__ import annotations

from collections.abc import Iterable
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
        self.history: list[dict] = []

    def grade_version(self, ctl, version: str) -> dict:
        agent = version.split("@")[0]
        task = self.task_of.get(agent, agent)
        wd = create_worktree(self.scratch / version.replace("@", "-"), ctl.exchange.commits[version])
        try:
            result = grade(self.ts, task, wd)
        finally:
            remove_worktree(wd)
        self.history.append({"version": version, "task": task, "pass": result["pass"], "detail": _detail(result)})
        return result

    def __call__(self, ctl, pub) -> tuple[str, str] | None:
        if self.check is not None and pub.agent not in self.check:
            return None
        result = self.grade_version(ctl, pub.version)
        if result["pass"]:
            return None
        for upstream in ctl.exchange.upstream_closure(pub.version)[:-1]:
            if upstream in ctl.log.blocked:
                continue
            up = self.grade_version(ctl, upstream)
            if not up["pass"]:
                return upstream, _detail(up)
        return pub.version, _detail(result)
