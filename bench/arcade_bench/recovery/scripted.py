"""Zero-cost scripted agents and recovery scenarios on the real TinyDB testbed.

``ScriptedToolcallModel`` returns tool calls in the same format as ``arcade_bench.scripted``. Its next
command is a pure function of the conversation:

* If the most recent ``ARCADE recovery:`` notice has a branch script (e.g. ``fix_forward``), the model plays
  that branch. It indexes the branch by the number of assistant messages after the notice.
* Otherwise it plays the main script, indexed by the number of assistant messages so far.

A rollback truncates the conversation, so the main script replays from exactly the step the checkpoint was
taken at, just as a real model would continue from the restored context. After a script ends, the model
submits.

The faults are **injected** (``faults.py``), not scripted. They fire once, so a replay after a rollback
produces correct code, which is fair to every recovery strategy.

**Contamination.** Every consumer writes a *golden snapshot test* of its own feature
(``tests/test_golden_<X>.py``), computed with whatever upstream code it has at that moment. This is a common
agent habit. If the upstream code was wrong, the consumer's own work now encodes the wrong behaviour. It
fails once the upstream is fixed, unless the consumer is rolled back and redoes it.

**Conflict rule.** On a ``utils.py`` conflict, D keeps the side it just pulled, i.e. it trusts its newest
input. It rebuilds ``table.py`` from B's and C's specs. All strategies get the same rule.

Scenarios. "Needs" is the ground truth: agents whose own work the fault actually corrupts.

======  =====================================================================  ==========
T1      A@v2 drops the key separator; only B pulled it; caught at B's publish   needs B
T2      Same fault, caught late at D's publish, after B and D built on it       needs B, D
T3      A@v2 drops empty mappings, a bug no consumer's work depends on          needs none
T4      B crashes before publishing                                             needs B
T5      A crashes after B and C built on its published version                  needs A
======  =====================================================================  ==========

In T1, T2 and T3, C pulls only the correct A@v1, so C is clean.
"""

from __future__ import annotations

import shlex
import time
from dataclasses import dataclass, field
from pathlib import Path

from minisweagent.models.test_models import DeterministicToolcallModel

from ..scripted import SUBMIT, _turn
from ..tasks import TaskSet

Step = tuple[str, str]  # (thought, command)
PUBLISH = "arcade-publish"


class ScriptedToolcallModel(DeterministicToolcallModel):
    def __init__(self, script: list[Step], branches: dict[str, list[Step]] | None = None) -> None:
        super().__init__(outputs=[], cost_per_call=0.0)
        self.script = list(script)
        self.branches = dict(branches or {})
        self._calls = 0
        self.pace_s = 0.0  # seconds to "think" before each step (fault-injection runs)
        self.tokens_per_step = 0  # reported usage per step (checkpoint scheduling runs); nothing is spent
        self.fail_from: int | None = None  # from this step of the main script on, every call fails (an outage)

    def position(self, messages: list[dict]) -> tuple[str | None, int]:
        """(branch, steps taken in it): the latest branch notice decides which script is running."""
        start, kind = 0, None
        for i, m in enumerate(messages):
            notice = (m.get("extra") or {}).get("arcade_notice")
            if notice in self.branches:
                start, kind = i, notice
        return kind, sum(1 for m in messages[start:] if m.get("role") == "assistant")

    def next_step(self, messages: list[dict]) -> Step:
        kind, n = self.position(messages)
        active = self.branches[kind] if kind is not None else self.script
        return active[n] if n < len(active) else ("Done.", SUBMIT)

    def query(self, messages: list[dict], **kwargs) -> dict:
        if self.pace_s:
            time.sleep(self.pace_s)
        kind, n = self.position(messages)
        if self.fail_from is not None and kind is None and n >= self.fail_from:
            raise RuntimeError("scripted outage: this agent's model is unavailable")
        thought, command = self.next_step(messages)
        self._calls = max(self._calls, len(messages)) + 1  # unique tool-call ids, also after a resume
        turn = _turn(self._calls, thought, command)
        if self.tokens_per_step:
            turn["extra"]["response"]["usage"]["prompt_tokens"] = self.tokens_per_step
        return turn


# ---- command builders ------------------------------------------------------------------------
def wait_for(path: Path, timeout_s: float = 120) -> str:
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

GOLDEN_DOCS = [{"name": "ann", "address": {"city": "Ann Arbor"}}, {"name": "bob", "address": {"city": "Detroit"}}]
GOLDEN_EXPR = {"B": "t.select(['name', 'address.city'])", "C": "t.distinct('address.city')", "D": "t.summary()"}


def golden(agent: str) -> str:
    """Snapshot the agent's feature on sample documents into a regression test (contaminable work)."""
    expr = GOLDEN_EXPR[agent]
    code = f'''
from pathlib import Path
from tinydb import TinyDB
from tinydb.storages import MemoryStorage
DOCS = {GOLDEN_DOCS!r}
t = TinyDB(storage=MemoryStorage).table("g")
t.insert_multiple(DOCS)
value = {expr}
Path("tests/test_golden_{agent}.py").write_text(
    "from tinydb import TinyDB\\nfrom tinydb.storages import MemoryStorage\\n\\n"
    "DOCS = " + repr(DOCS) + "\\n\\n\\n"
    "def test_golden_{agent}():\\n"
    "    t = TinyDB(storage=MemoryStorage).table('g')\\n"
    "    t.insert_multiple(DOCS)\\n"
    "    assert {expr} == " + repr(value) + "\\n")
'''
    return f"python -c {shlex.quote(code)}"


TAKE_THEIRS = r'''
import re
from pathlib import Path
p = Path("tinydb/utils.py")
s = p.read_text()
if "<<<<<<<" in s:
    p.write_text(re.sub(r"<<<<<<< [^\n]*\n(.*?)=======\n(.*?)>>>>>>> [^\n]*\n", r"\2", s, flags=re.S))
'''


def _patches(ts: TaskSet) -> dict[str, str]:
    p = {t: shlex.quote(str(ts.tasks[t].dir / "oracle.patch")) for t in "ABCD"}
    p["merge_BC"] = shlex.quote(str(ts.tasks["D"].dir / "merge_BC.patch"))
    return p


def _a_rebuild(p: dict) -> str:
    return f"git show HEAD:tinydb/utils.py > tinydb/utils.py && git apply {p['A']}"


def _d_resolve(p: dict) -> str:
    return (f"python -c {shlex.quote(TAKE_THEIRS)} && "
            f"git show HEAD:tinydb/table.py > tinydb/table.py && git apply {p['B']} {p['merge_BC']}")


TIDY = _replace("tinydb/utils.py", "def flatten(", "# Nested keys are joined with sep.\ndef flatten(")


def _signal(coord: Path, name: str) -> str:
    return f"touch {shlex.quote(str(coord / name))}"


def semantic_models(ts: TaskSet, coord: Path) -> dict[str, ScriptedToolcallModel]:
    """T1, T2, T3. A publishes v1, C pulls it, A tidies up and publishes v2, which is where the fault lands."""
    coord.mkdir(parents=True, exist_ok=True)
    p = _patches(ts)
    return {
        "A": ScriptedToolcallModel(
            [("Implement flatten.", f"git apply {p['A']}"),
             ("Share it.", PUBLISH),
             ("Wait for C to pick it up.", wait_for(coord / "C_pulled")),
             ("Tidy up.", TIDY),
             ("Share the tidy-up.", PUBLISH),
             ("Signal.", _signal(coord, "A_v2"))],
            {"fix_forward": [("Reimplement flatten from the spec.", _a_rebuild(p)),
                             ("Run the tests.", "python -m pytest -q -o addopts= tests | tail -1"),
                             ("Republish.", PUBLISH)]},
        ),
        "B": ScriptedToolcallModel(
            [("Wait for A's latest.", wait_for(coord / "A_v2")),
             ("Get flatten from A.", "arcade-pull A"),
             ("Implement select.", f"git apply {p['B']}"),
             ("Snapshot select.", golden("B")),
             ("Share it.", PUBLISH)]),
        "C": ScriptedToolcallModel(
            [("Get flatten from A.", "arcade-pull A"),
             ("Signal.", _signal(coord, "C_pulled")),
             ("Wait until A has moved on.", wait_for(coord / "A_v2")),
             ("Implement distinct.", f"git apply {p['C']}"),
             ("Snapshot distinct.", golden("C")),
             ("Share it.", PUBLISH)]),
        "D": ScriptedToolcallModel(
            [("Get distinct from C.", "arcade-pull C"),
             ("Get select from B.", "arcade-pull B"),
             ("Resolve conflicts.", _d_resolve(p)),
             ("Implement summary.", f"git apply {p['D']}"),
             ("Snapshot summary.", golden("D")),
             ("Share it.", PUBLISH)]),
    }


def crash_models(ts: TaskSet, coord: Path) -> dict[str, ScriptedToolcallModel]:
    """T4, T5. No semantic fault. A keeps working after B and C have built on its first version."""
    coord.mkdir(parents=True, exist_ok=True)
    p = _patches(ts)
    consumer = {
        c: ScriptedToolcallModel(
            [("Get flatten from A.", "arcade-pull A"),
             (f"Implement {'select' if c == 'B' else 'distinct'}.", f"git apply {p[c]}"),
             ("Snapshot it.", golden(c)),
             ("Share it.", PUBLISH),
             ("Signal.", _signal(coord, f"{c}_published"))])
        for c in "BC"
    }
    return {
        "A": ScriptedToolcallModel(
            [("Implement flatten.", f"git apply {p['A']}"),
             ("Share it.", PUBLISH),
             ("Wait for B.", wait_for(coord / "B_published")),
             ("Wait for C.", wait_for(coord / "C_published")),
             ("Tidy up.", TIDY),
             ("Share the tidy-up.", PUBLISH)]),
        **consumer,
        "D": ScriptedToolcallModel(
            [("Get distinct from C.", "arcade-pull C"),
             ("Get select from B.", "arcade-pull B"),
             ("Resolve conflicts.", _d_resolve(p)),
             ("Implement summary.", f"git apply {p['D']}"),
             ("Snapshot summary.", golden("D")),
             ("Share it.", PUBLISH)]),
    }


def handoff_models(ts: TaskSet, coord: Path) -> dict[str, ScriptedToolcallModel]:
    """T6. The T4/T5 workflow, except that B has more to do after D has built on its first version: it
    documents ``select`` in its snapshot test and publishes again. D signals when it has pulled B."""
    models = crash_models(ts, coord)
    note = _replace("tests/test_golden_B.py", "def test_golden_B", "# Table.select on sample documents.\ndef test_golden_B")
    models["B"] = ScriptedToolcallModel(models["B"].script + [
        ("Wait for D to pick it up.", wait_for(coord / "D_pulled_B")),
        ("Document select.", note),
        ("Share the docs.", PUBLISH)])
    d = list(models["D"].script)
    d.insert([c for _, c in d].index("arcade-pull B") + 1, ("Signal.", _signal(coord, "D_pulled_B")))
    models["D"] = ScriptedToolcallModel(d)
    return models


SEMANTIC_STRATEGIES = ("arcade", "no_cascade", "time_cut", "restart_all", "forward_only")
CRASH_STRATEGIES = ("arcade", "restart_agent", "restart_all")


@dataclass(frozen=True)
class Scenario:
    name: str
    description: str
    models: object  # (TaskSet, coord_dir) -> {agent: model}
    verify: frozenset[str]  # agents whose publishes are verified
    fault: dict | None = None  # FaultInjector arguments
    crash: dict | None = None  # CrashInjector arguments
    # {"agent", "from_step"}: that agent's model fails at every call from this step of its script on, until its
    # task is handed off to a new agent (whose model works). With "sticky": true, the new agents' models fail too.
    outage: dict | None = None
    needs: frozenset[str] = frozenset()  # ground truth: agents whose own work the fault corrupts
    clean: frozenset[str] = frozenset()  # agents the fault never reaches
    strategies: tuple[str, ...] = SEMANTIC_STRATEGIES
    baseline_fault: dict | None = field(default=None)  # the same fault for the isolated/shared baselines


SCENARIOS: dict[str, Scenario] = {s.name: s for s in [
    Scenario("T1", "A@v2 drops the key separator; only B pulled it; caught at B's publish", semantic_models,
             frozenset("B"), fault={"agent": "A", "mutation": "drop_separator", "at_publish": 2},
             needs=frozenset("B"), clean=frozenset("C"),
             baseline_fault={"agent": "A", "mutation": "drop_separator", "after_steps": 0}),
    Scenario("T2", "same fault, caught late at D's publish after B and D built on it", semantic_models,
             frozenset("D"), fault={"agent": "A", "mutation": "drop_separator", "at_publish": 2},
             needs=frozenset("BD"), clean=frozenset("C")),
    Scenario("T3", "A@v2 drops empty mappings, which no consumer's work depends on (over-rollback case)",
             semantic_models, frozenset("D"),
             fault={"agent": "A", "mutation": "drop_empty_mappings", "at_publish": 2},
             needs=frozenset(), clean=frozenset("BCD"),
             baseline_fault={"agent": "A", "mutation": "drop_empty_mappings", "after_steps": 0}),
    Scenario("T4", "B crashes before publishing", crash_models, frozenset(),
             crash={"agent": "B", "at_step": 3}, needs=frozenset("B"), clean=frozenset("ACD"),
             strategies=CRASH_STRATEGIES),
    Scenario("T5", "A crashes after B and C built on its published version", crash_models, frozenset(),
             crash={"agent": "A", "at_step": 4}, needs=frozenset("A"), clean=frozenset("BCD"),
             strategies=CRASH_STRATEGIES),
    Scenario("T6", "B's model fails for good after D built on B's first version; its task is handed off",
             handoff_models, frozenset(), outage={"agent": "B", "from_step": 6}, needs=frozenset("B"),
             clean=frozenset("ACD"), strategies=CRASH_STRATEGIES),
]}


def workload_models(ts: TaskSet, coord: Path, pads: dict[str, int] | None = None) -> dict[str, ScriptedToolcallModel]:
    """W: the crash-free T4/T5 workflow, with each agent's real steps padded by ``pads[agent]`` steps of
    further work after each of them. With unequal tokens per step and pace (``run_arcade``'s ``scripted_tokens``
    and ``scripted_pace_s``), the agents' unsaved work grows at different rates: the setting checkpoint
    scheduling is about (``ckpt_harness.py``)."""
    pads = {"A": 8, "B": 6, "C": 6, "D": 4} | dict(pads or {})
    base = crash_models(ts, coord)

    def padded(agent: str) -> list[Step]:
        out: list[Step] = []
        for step in base[agent].script:
            out.append(step)
            if not step[0].startswith("Wait"):  # waiting is not work
                out += [("Keep working.", "true")] * pads[agent]
        return out

    return {a: ScriptedToolcallModel(padded(a)) for a in "ABCD"}


# Workloads without a fault, for checkpoint scheduling. Not recovery scenarios: compare_recovery skips them.
WORKLOADS: dict[str, Scenario] = {
    "W": Scenario("W", "unequal, padded workload without a fault (checkpoint scheduling)", workload_models,
                  frozenset(), strategies=("arcade",)),
}
