"""Unit tests for Part 1 agent tracking, fed into the real Part 2 manager."""

import json
import subprocess
from datetime import datetime, timedelta, timezone

import pytest

from arcade_bench.manager import AgentManager, AgentState
from arcade_bench.tracker import (
    AgentTracker,
    WorkspaceObserver,
    classify_command,
    cyclomatic_complexity,
    dag_metrics,
    line_delta,
)

T0 = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
DAG = {"A": [], "B": ["A"], "C": ["A"], "D": ["B", "C"]}


class Clock:
    def __init__(self):
        self.now = T0

    def __call__(self):
        return self.now

    def tick(self, seconds):
        self.now += timedelta(seconds=seconds)


class Tokens:
    def __init__(self):
        self.value = {"tokens": {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0,
                                 "cache_creation_tokens": 0, "total_tokens": 0},
                      "cost_usd": 0.0, "model_calls": 0}

    def spend(self, inp, out):
        t = self.value["tokens"]
        t["input_tokens"] += inp
        t["output_tokens"] += out
        t["total_tokens"] += inp + out
        self.value["model_calls"] += 1

    def __call__(self):
        return json.loads(json.dumps(self.value))


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "mod.py").write_text("def f(x):\n    return x\n")
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    return root


@pytest.mark.parametrize("command,state", [
    ("sed -i 's/a/b/' tinydb/table.py", AgentState.WORKING_CODEBASE),
    ("cat > tinydb/x.py <<'EOF'\nx = 1\nEOF", AgentState.WORKING_CODEBASE),
    ("sleep 0.2; git apply /p/oracle.patch", AgentState.WORKING_CODEBASE),
    ("grep -n select tinydb/table.py", AgentState.WORKING_CODEBASE),
    ("python -m pytest -q -o addopts= tests 2>&1 | tail -5", AgentState.WAITING_IO),
    ("pip install foo", AgentState.WAITING_IO),
    ("echo hello", AgentState.WORKING_NON_CODEBASE),
    ("which python", AgentState.WORKING_NON_CODEBASE),
])
def test_classify_command(command, state):
    assert classify_command(command).state is state


def test_classify_cd_outside_workdir(tmp_path):
    assert classify_command(f"cd {tmp_path.parent} && ls", tmp_path).state is AgentState.WORKING_NON_CODEBASE
    assert classify_command(f"cd {tmp_path}/pkg && ls", tmp_path).state is AgentState.WORKING_CODEBASE


def test_line_delta_and_complexity():
    assert line_delta(["a", "b", "c"], ["a", "B", "c", "d"]) == (2, 1)
    assert line_delta(None, ["x"]) == (1, 0)
    assert cyclomatic_complexity("def f(x):\n    if x and x > 1:\n        return 1\n    return 0\n") == 4
    assert cyclomatic_complexity("def (") is None


def test_dag_metrics():
    assert dag_metrics(DAG, "A") == {"dag_upstream_tasks": 0, "dag_downstream_tasks": 3,
                                     "dag_direct_dependents": 2}
    assert dag_metrics(DAG, "D") == {"dag_upstream_tasks": 3, "dag_downstream_tasks": 0,
                                     "dag_direct_dependents": 0}


def make(repo, clock, tokens, tmp_path, sink=None):
    return AgentTracker(
        "agent-a", "A", sink=sink, log_path=tmp_path / "states.jsonl",
        observer=WorkspaceObserver(repo), token_source=tokens,
        static_metrics=dag_metrics(DAG, "A"), clock=clock,
    )


def test_state_changes_feed_manager(repo, tmp_path):
    clock, tokens = Clock(), Tokens()
    mgr = AgentManager(DAG, assignments={"agent-a": "A", "agent-b": "B", "agent-c": "C",
                                         "agent-d": "D"}, clock=clock)
    tr = make(repo, clock, tokens, tmp_path, sink=mgr.ingest)

    tr.begin()                                        # t=0 working_codebase
    clock.tick(5); tr.on_step(); tokens.spend(100, 10)
    clock.tick(2)
    with tr.track_command("python -m pytest -q tests"):   # back-dated to t=5
        clock.tick(3)                                 # waiting_io 5..10
    clock.tick(1); tr.on_step(); tokens.spend(200, 50)
    with tr.track_command("python - <<EOF ...") as cmd:  # back-dated to t=11
        (repo / "pkg" / "mod.py").write_text("def f(x):\n    if x:\n        return 1\n    return x\n")
        (repo / "pkg" / "new.py").write_text("y = 2\n")
        cmd["output"] = {"returncode": 0}
    clock.tick(4); tr.on_step(); tokens.spend(10, 1)
    with tr.track_command("echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"):
        pass                                          # submission is not a state change
    tr.finish(exit_status="Submitted")                # t=15 done

    assert tr.errors == []
    kinds = [(e["kind"], e["state"]) for e in tr.events]
    assert kinds == [
        ("start", "working_codebase"), ("end", "working_codebase"),
        ("start", "waiting_io"), ("end", "waiting_io"),
        ("start", "working_codebase"), ("end", "working_codebase"),
        ("start", "done"),
    ]
    io_start, io_end, cb_end = tr.events[2], tr.events[3], tr.events[5]
    assert io_start["timestamp"] == (T0 + timedelta(seconds=5)).isoformat()
    assert io_start["details"]["resource"] == "pytest"
    assert io_end["details"]["elapsed_seconds"] == 6
    assert io_end["details"]["tokens"]["total_tokens"] == 110
    assert cb_end["details"]["files"] == [
        {"path": "pkg/mod.py", "added": 2, "deleted": 0},
        {"path": "pkg/new.py", "added": 1, "deleted": 0},
    ]
    assert cb_end["details"]["attribution"] == "exclusive"
    assert cb_end["details"]["tokens"]["total_tokens"] == 261

    snap = mgr.snapshot(timestamp=clock())
    agent = snap["agents"]["agent-a"]
    assert agent["state"] == "done"
    assert agent["state_durations_seconds"] == {"waiting_io": 6, "working_codebase": 9}
    assert agent["file_changes"]["pkg/mod.py"] == {"added": 2, "deleted": 0}
    m = agent["metrics"]
    assert m["tokens_total"] == 371 and m["model_calls"] == 3
    assert m["lines_added"] == 3 and m["files_touched"] == 2
    assert m["code_complexity_delta"] == 2 and m["dag_downstream_tasks"] == 3
    assert snap["tasks"]["A"]["status"] == "completed"
    logged = [json.loads(l) for l in (tmp_path / "states.jsonl").read_text().splitlines()]
    assert logged == tr.events


def test_waiting_on_agent_and_dependency_classification(repo, tmp_path):
    clock = Clock()
    mgr = AgentManager(DAG, assignments={"a": "A", "b": "B"}, clock=clock)
    tr = AgentTracker("b", "B", sink=mgr.ingest, observer=WorkspaceObserver(repo), clock=clock)
    tr.begin()
    clock.tick(1)
    with tr.waiting_on_agent("a", reason="needs flatten()"):
        assert mgr.snapshot()["agents"]["b"]["wait"]["classification"] == "dependency"
        clock.tick(4)
    assert tr.state is AgentState.WORKING_CODEBASE
    assert tr.events[2]["details"]["waiting_on_agent"] == "a"
    assert tr.events[3]["details"]["elapsed_seconds"] == 4
    assert tr.errors == []


def test_io_command_that_writes_is_reclassified(repo, tmp_path):
    clock = Clock()
    mgr = AgentManager(DAG, assignments={"a": "A"}, clock=clock)
    tr = AgentTracker("a", "A", sink=mgr.ingest, observer=WorkspaceObserver(repo), clock=clock)
    tr.begin()
    with tr.track_command("pytest tests"):
        clock.tick(2)
        (repo / "pkg" / "mod.py").write_text("changed\n")
    assert tr.state is AgentState.WORKING_CODEBASE
    assert tr.reclassified_commands == 1
    tr.finish()
    assert mgr.snapshot()["agents"]["a"]["file_changes"]["pkg/mod.py"] == {"added": 1, "deleted": 2}
    assert tr.errors == []


def test_shared_overlap_is_counted_once_and_flagged(repo):
    obs = WorkspaceObserver(repo)
    clock = Clock()
    a = AgentTracker("a", "A", observer=obs, clock=clock)
    b = AgentTracker("b", "B", observer=obs, clock=clock)
    a.begin(); b.begin()
    ha = a.command_started("sed -i x pkg/mod.py")
    hb = b.command_started("sed -i y pkg/mod.py")
    (repo / "pkg" / "mod.py").write_text("def f(x):\n    return x\nz = 1\n")
    a.command_finished(ha)
    b.command_finished(hb)
    a.finish(); b.finish()
    assert a.files == {"pkg/mod.py": {"added": 1, "deleted": 0}}
    assert b.files == {}
    assert a.events[-2]["details"]["attribution"] == "ambiguous"


def test_sink_errors_never_raise(repo):
    def bad_sink(event):
        raise RuntimeError("manager down")

    tr = AgentTracker("a", "A", sink=bad_sink, clock=Clock())
    tr.begin()
    tr.finish()
    assert len(tr.errors) == 3 and tr.events[0]["sink_error"]
