"""Zero-cost scripted agents for recovery scenarios on the real TinyDB testbed.

``ScriptedToolcallModel`` returns tool calls in the same format as ``arcade_bench.scripted``. Its next
command is a pure function of the conversation:

* If the most recent ``ARCADE recovery:`` notice has a branch script (for example ``fix_forward``), the
  model plays that branch. It indexes the branch by the number of assistant messages after the notice.
* Otherwise it plays the main script, indexed by the number of assistant messages so far.

A rollback truncates the conversation, so the script replays from exactly the step the checkpoint was
taken at, just as a real model would continue from the restored context. After a script ends, the model
submits.

Scenario T1 is the TinyDB version of the planner's "C keeps its work" case:

    A publishes a correct flatten (A@v1); C pulls A@v1.
    A then "refactors" flatten and drops the key separator; it publishes A@v2 and does not run its tests.
    B pulls A@v2, builds select on top of it, and publishes B@v1.
    Verifying B@v1 fails; the blame walk finds A@v2. B rolls back to just before its pull and is held;
    A is told to fix forward (A@v3); C is untouched.
    D pulls C@v1 and the fixed B@v2, and resolves the real table.py conflict between B and C.
"""

from __future__ import annotations

import shlex
from pathlib import Path

from minisweagent.models.test_models import DeterministicToolcallModel

from ..scripted import SUBMIT, _turn
from ..tasks import TaskSet

Step = tuple[str, str]  # (thought, command)


class ScriptedToolcallModel(DeterministicToolcallModel):
    def __init__(self, script: list[Step], branches: dict[str, list[Step]] | None = None) -> None:
        super().__init__(outputs=[], cost_per_call=0.0)
        self.script = list(script)
        self.branches = dict(branches or {})
        self._calls = 0

    def next_step(self, messages: list[dict]) -> Step:
        start, kind = 0, None
        for i, m in enumerate(messages):
            notice = (m.get("extra") or {}).get("arcade_notice")
            if notice in self.branches:
                start, kind = i, notice
        active = self.branches[kind] if kind is not None else self.script
        n = sum(1 for m in messages[start:] if m.get("role") == "assistant")
        return active[n] if n < len(active) else ("Done.", SUBMIT)

    def query(self, messages: list[dict], **kwargs) -> dict:
        thought, command = self.next_step(messages)
        self._calls += 1
        return _turn(self._calls, thought, command)


def wait_for(path: Path, timeout_s: float = 60) -> str:
    """A bash command that blocks until ``path`` exists (cross-agent ordering in scripted scenarios)."""
    code = (f"import time; from pathlib import Path; p=Path({str(path)!r}); d=time.monotonic()+{timeout_s}\n"
            "while not p.exists():\n"
            " if time.monotonic()>d: raise TimeoutError(str(p))\n"
            " time.sleep(0.02)\n")
    return f"python -c {shlex.quote(code)}"


def _replace(path: str, old: str, new: str) -> str:
    code = (f"from pathlib import Path; p=Path({path!r}); s=p.read_text(); "
            f"assert {old!r} in s; p.write_text(s.replace({old!r}, {new!r}))")
    return f"python -c {shlex.quote(code)}"


GOOD_SEP = "f'{prefix}{sep}{k}'"
BAD_SEP = "f'{prefix}{k}'"


def t1_models(ts: TaskSet, coord: Path) -> dict[str, ScriptedToolcallModel]:
    coord.mkdir(parents=True, exist_ok=True)
    patch = {t: shlex.quote(str(ts.tasks[t].dir / "oracle.patch")) for t in "ABCD"}
    merge_bc = shlex.quote(str(ts.tasks["D"].dir / "merge_BC.patch"))
    sig = {name: shlex.quote(str(coord / name)) for name in ("C_pulled", "A_v2")}
    return {
        "A": ScriptedToolcallModel(
            [("Implement flatten.", f"git apply {patch['A']}"),
             ("Share it.", "arcade-publish"),
             ("Wait for C to pick it up.", wait_for(coord / "C_pulled")),
             ("Refactor the key join.", _replace("tinydb/utils.py", GOOD_SEP, BAD_SEP)),
             ("Share the refactor.", "arcade-publish"),
             ("Signal.", f"touch {sig['A_v2']}")],
            {"fix_forward": [("Restore the separator.", _replace("tinydb/utils.py", BAD_SEP, GOOD_SEP)),
                             ("Run my tests.", "python -m pytest -q -o addopts= tests | tail -1"),
                             ("Republish.", "arcade-publish")]},
        ),
        "B": ScriptedToolcallModel(
            [("Wait for A's latest.", wait_for(coord / "A_v2")),
             ("Get flatten from A.", "arcade-pull A"),
             ("Implement select.", f"git apply {patch['B']}"),
             ("Share it.", "arcade-publish")],
            {"rollback": [("Get the fixed flatten.", "arcade-pull A"),
                          ("Implement select again.", f"git apply {patch['B']}"),
                          ("Share it.", "arcade-publish")]},
        ),
        "C": ScriptedToolcallModel(
            [("Get flatten from A.", "arcade-pull A"),
             ("Signal.", f"touch {sig['C_pulled']}"),
             ("Implement distinct.", f"git apply {patch['C']}"),
             ("Share it.", "arcade-publish")],
        ),
        "D": ScriptedToolcallModel(
            [("Get distinct from C.", "arcade-pull C"),
             ("Get select from B.", "arcade-pull B"),
             ("Resolve the table.py conflict between B and C.",
              f"git show HEAD:tinydb/table.py > tinydb/table.py && git apply {patch['B']} {merge_bc}"),
             ("Implement summary.", f"git apply {patch['D']}"),
             ("Share it.", "arcade-publish")],
        ),
    }


SCENARIOS = {"T1": {"models": t1_models, "verify": {"B", "C", "D"}}}
