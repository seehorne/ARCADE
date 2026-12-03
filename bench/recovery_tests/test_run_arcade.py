"""End to end: the arcade mode on TinyDB with scenario T1, compared with the task-level view."""

import json
from pathlib import Path

import pytest

from arcade_bench import TESTBED
from arcade_bench.recovery.checkpoint import git
from arcade_bench.recovery.run_arcade import run_arcade
from arcade_bench.recovery.snapshot_adapter import ManagerView

pytestmark = pytest.mark.testbed


@pytest.fixture(scope="module")
def t1(tmp_path_factory):
    return run_arcade(scripted="T1", run_dir=tmp_path_factory.mktemp("t1") / "run")


def test_t1_passes_and_recovers_only_what_depended_on_the_bad_version(t1):
    assert t1["pass"] and t1["tasks_passed"] == 4
    summary = json.loads(Path(t1["run_dir"], "recovery", "summary.json").read_text())
    assert summary["faults"] == 1
    plan = summary["recoveries"][0]["plan"]
    assert plan["fault"]["version"] == "A@v2"  # blamed upstream, although B@v1's check is what failed
    assert list(plan["targets"]) == ["B"] and plan["notify"] == {"A": "fix_forward"} and plan["hold"] == {"B": ["A"]}
    assert set(plan["blocked"]) == {"A@v2", "B@v1"}
    rec = {a: r["recovery"] for a, r in t1["agents"].items()}
    # B published, kept going and submitted while B@v1 was verified in the background; all of that is discarded.
    assert rec["B"]["rollbacks"] == 1 and rec["B"]["discarded_steps"] == 5
    assert rec["A"]["rollbacks"] == 0 and rec["A"]["notices"] == ["fix_forward"]
    assert rec["C"] == rec["C"] | {"rollbacks": 0, "discarded_steps": 0, "notices": []}  # C keeps all its work
    assert rec["D"]["rollbacks"] == 0
    assert t1["recovery"]["latest_versions"] == {"A": "A@v3", "B": "B@v2", "C": "C@v1", "D": "D@v1"}


def test_t1_gate_waits_for_checked_versions_and_manager_records_exact_pulls(t1):
    events = json.loads(Path(t1["run_dir"], "recovery", "events.json").read_text())["events"]
    d_pulls = [e["version"] for e in events if e["type"] == "Pull" and e["agent"] == "D"]
    assert d_pulls == ["C@v1", "B@v2"]  # D waited for B@v1's verification, which failed, then got B@v2
    view = ManagerView.load(t1["run_dir"] + "/manager/snapshot.json")
    assert view.schema_version == 2
    assert [(p["agent_id"], p["version"], p["sequence"], p["retracted"]) for p in view.pulls] == [
        (e["agent"], e["version"], e["seq"], e["retracted"]) for e in events if e["type"] == "Pull"
    ]
    assert view.versions["A@v1"]["verification"]["status"] == "unchecked"
    assert view.versions["A@v2"]["verification"]["status"] == "failed"
    assert view.versions["B@v1"]["status"] == "withdrawn"
    assert view.versions["B@v1"]["verification"]["status"] == "inconclusive"
    assert view.versions["B@v2"]["status"] == "available"
    fix = view.versions["A@v3"]["verification"]
    recovered_pull = next(p for p in view.pulls if p["agent_id"] == "B" and p["version"] == "A@v3")
    assert fix["status"] == "passed" and fix["recorded_at"] <= recovered_pull["pulled_at"]
    decisions = json.loads(Path(t1["run_dir"], "manager", "snapshot.json").read_text())["decisions"]
    resume = next(d for d in decisions if d["kind"] == "recovery_resume" and d["context"]["agent_id"] == "B")
    assert resume["outcome"] == "verified" and resume["context"]["versions"] == {"A": "A@v3"}


def test_t1_d_meets_the_real_table_py_conflict(t1):
    pulls = [c for c in t1["agents"]["D"]["commands"] if c.get("arcade") and c["command"] == "arcade-pull B"]
    assert len(pulls) == 1 and "MERGE CONFLICT in: tinydb/table.py" in pulls[0]["output_tail"]
    assert t1["agents"]["D"]["metrics"]["reported_conflict_command_count"] == 1


def test_t1_manager_snapshot_is_consistent_and_task_level_recovery_would_redo_everything(t1):
    view = ManagerView.load(t1["run_dir"] + "/manager/snapshot.json")
    assert {t.status for t in view.tasks.values()} == {"completed"} and view.failed_tasks() == []
    coarse = view.task_level_rollback("A")  # the task-only comparison
    assert coarse["redo"][0] == "A" and set(coarse["redo"]) == {"A", "B", "C", "D"}


def test_t1_cleans_up_its_worktrees_and_refs(t1):
    assert git(TESTBED, "for-each-ref", f"refs/arcade/{t1['run_id']}") == ""
    assert t1["run_dir"] not in git(TESTBED, "worktree", "list")


def test_t1_uses_the_part1_tracker_and_does_not_credit_pulled_code(t1):
    snap = json.loads(Path(t1["run_dir"], "manager", "snapshot.json").read_text())
    for a, rec in t1["agents"].items():
        assert rec["tracking"]["sink_errors"] == []
        assert Path(t1["run_dir"], "agents", a, "states.jsonl").is_file()
        assert snap["agents"][a]["metrics"]["model_calls"] == rec["n_steps"]  # never rewound by rollback
    own = {a: set(v["file_changes"]) for a, v in snap["agents"].items()}
    assert own == {"A": {"tinydb/utils.py"}, **{x: {"tinydb/table.py", f"tests/test_golden_{x}.py"} for x in "BCD"}}
    # nobody is credited with A's flatten except A, and each golden snapshot belongs to its author
    external = {a: rec["recovery"]["external_changes"]["lines_by_reason"] for a, rec in t1["agents"].items()}
    assert external["C"] == {"pull": {"added": 19, "deleted": 1}}
    assert set(external["B"]) == {"pull", "restore"} and external["A"] == {}
