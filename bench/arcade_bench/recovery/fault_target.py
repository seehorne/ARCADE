"""Michela's fault injection (``arcade_faults``) on ARCADE: the ``Target`` for the versioned exchange.

``arcade_faults`` lands the same fault schedule on every system through a ``Target``. A Target says where
the integration point is, how to run a command there, and which directories the agents work in. In
shared mode and STORM the integration point is one working tree that every agent edits. In CAID it is a
branch that engineers merge into. ARCADE has neither: each agent works in its own worktree, and code moves
between agents only as published versions. So the ARCADE Target maps the three pieces like this.

* **Integration point.** ``integration_dir`` is a worktree holding what a pull of everything would deliver right
  now: every agent's latest *visible* version, merged the way the final integration merges them. A withdrawn
  version is never visible, and in gate mode neither is one still being verified. A version that does not
  merge cleanly is left out (before D publishes, B's and C's ``table.py`` changes conflict; resolving them is
  D's task). The injector's progress fingerprint, fault signature and line counts read this worktree, so a
  progress event is a change to what agents can pull.
* **Task status.** In ARCADE a task is as good as its published version, so the probe's "task X passes" means
  X's visible version passes X's hidden test. Each version is tested once and the verdict cached. A task with
  no visible version fails.
* **Activity triggers** (lines added to a file, a symbol being present) look at every agent's own worktree as
  well, where the unpublished work is.
* **Injection.** An ``apply`` is not run on the integration point. In ARCADE, code reaches other agents only
  through the exchange, so an injected change becomes a new version of the agent that owns the file. The
  owners are the most upstream agents whose latest version or worktree changed the file (``utils.py`` is A's,
  ``table.py`` is B's and C's), or the DAG's sources if nobody has touched the file yet. For each owner, the
  file is taken from its latest version (or the base commit), the action is applied, and the change is merged
  into the owner's worktree. If the owner has published, the result is also published as ``<owner>@v<n>`` and
  verified like any other publish. From there ARCADE recovers through its normal path: a version that fails
  verification is withdrawn, its consumers are rolled back, and its owner is asked to fix it.

The injector itself needs no change. ``exec`` recognises its ``repo_ops.py apply`` and ``repo_ops.py probe``
commands, does the above, and returns the same result line that ``repo_ops.py`` prints.
"""

from __future__ import annotations

import io
import json
import shlex
import subprocess
import tarfile
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path

from arcade_faults.repo_ops import SENTINEL
from arcade_faults.target import LocalTarget

from .checkpoint import write_tree


@dataclass
class ArcadeTarget(LocalTarget):
    controller: object = None  # RecoveryController
    deps: dict = field(default_factory=dict)  # task -> its dependencies
    build_dir: str = ""  # scratch worktrees for building injected versions

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.write_mode != "working_tree":
            raise ValueError("ARCADE's integration point is a worktree that ARCADE rewrites (write_mode=working_tree)")
        self._lock = threading.RLock()
        self._shown: str | None = None
        self._verdicts: dict[str, bool] = {}  # version -> passes its task's hidden test
        self.injections: list[dict] = []

    def agent_dirs(self) -> list[str]:
        return [self.integration_dir, *(str(s.worktree) for s in self.controller.slots.values())]

    def exec(self, cmd: str, timeout: int = 180) -> tuple[int, str]:
        with self._lock:
            self.refresh()
            argv = shlex.split(cmd)
            op = argv[2] if len(argv) >= 4 and argv[1].endswith("repo_ops.py") else None
            if op == "apply" and len(argv) >= 5:
                result = self._inject(argv)
                self.refresh()
                return 0, SENTINEL + json.dumps(result)
            if op == "probe":
                return 0, SENTINEL + json.dumps(self._probe(argv))
            return super().exec(cmd, timeout)

    def refresh(self) -> str:
        """Make ``integration_dir`` match what a pull would deliver now."""
        with self._lock:
            commit = self.controller.integration_view(self.deps)
            if commit != self._shown:
                write_tree(Path(self.integration_dir), commit)
                self._shown = commit
            return commit

    def _inject(self, argv: list[str]) -> dict:
        python, ops, _, _, request = argv[:5]
        action = json.loads(Path(request).read_text())

        def apply(worktree: Path) -> dict:
            rc, out = LocalTarget.exec(self, shlex.join([python, ops, "apply", str(worktree), request]))
            for line in reversed(out.splitlines()):
                if line.startswith(SENTINEL):
                    return json.loads(line[len(SENTINEL):])
            return {"status": "error", "detail": f"rc={rc}: {out[-500:]}"}

        result = self.controller.inject(action, apply, deps=self.deps, build_dir=Path(self.build_dir))
        self.injections.append({"action": {k: v for k, v in action.items() if k != "source"}, **result})
        return result

    def _probe(self, argv: list[str]) -> dict:
        python, ops, _, request = argv[:4]
        query = json.loads(Path(request).read_text())
        visible = self.controller.visible_versions()
        tests = {}
        for tid, test in query["hidden_tests"].items():
            version = visible.get(tid)
            if version is not None and version not in self._verdicts:
                self._verdicts[version] = self._test_version(python, ops, query, tid, test, version)
            tests[tid] = self._verdicts.get(version, False)
        view = self._ops(python, ops, "probe", None, query | {"hidden_tests": {}}, "probe_view")
        return view | {"tests": tests, "task_versions": {tid: visible.get(tid) for tid in query["hidden_tests"]}}

    def _test_version(self, python: str, ops: str, query: dict, tid: str, test: str, version: str) -> bool:
        commit = self.controller.exchange.commits[version]
        archive = subprocess.run(["git", "-C", str(self.controller.repo), "archive", commit],
                                 capture_output=True, check=True).stdout
        with tempfile.TemporaryDirectory(dir=self.scratch_dir) as tree, \
                tempfile.TemporaryDirectory(dir=self.scratch_dir) as work:
            with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
                tar.extractall(tree, filter="data")
            res = self._ops(python, ops, "probe", None, query | {
                "integration_dir": tree, "scratch_dir": work, "mode": "working_tree",
                "hidden_tests": {tid: test}, "signature": None}, "probe_version")
        return bool(res.get("tests", {}).get(tid))

    def _ops(self, python: str, ops: str, cmd: str, repo: str | None, payload: dict, name: str) -> dict:
        request = Path(self.scratch_dir) / f"req_{name}.json"
        request.write_text(json.dumps(payload))
        args = [python, ops, cmd, *([repo] if repo else []), str(request)]
        rc, out = LocalTarget.exec(self, shlex.join(args))
        for line in reversed(out.splitlines()):
            if line.startswith(SENTINEL):
                return json.loads(line[len(SENTINEL):])
        return {"error": f"rc={rc}: {out[-500:]}"}
