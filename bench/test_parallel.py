"""Zero-cost tests: real mini-swe-agent loops, no API requests."""

import json

import pytest

from arcade_bench.run_parallel import (
    command_metrics,
    contention_metrics,
    parallel_prompt,
    run_parallel,
)
from arcade_bench.scripted import scripted_model
from arcade_bench.tasks import TaskSet


@pytest.mark.parametrize("mode", ["isolated", "shared"])
def test_real_parallel_baselines(tmp_path, mode):
    run_dir = tmp_path / mode
    r = run_parallel(mode, scripted=True, run_dir=run_dir)
    assert r["cost_usd"] == 0
    assert set(r["agents"]) == {"A", "B", "C", "D"}
    assert len({a["workspace"] for a in r["agents"].values()}) == (4 if mode == "isolated" else 1)
    starts = [a["started_at"] for a in r["agents"].values()]
    ends = [a["finished_at"] for a in r["agents"].values()]
    assert max(starts) < min(ends), "All four agent runs must overlap"
    assert r["parallel_agent_wall_time_s"] > 0
    manager_snapshot = json.loads((run_dir / "manager" / "snapshot.json").read_text())
    assert manager_snapshot["schema_version"] == 2
    assert manager_snapshot["readiness_policy"] == "task_completion"
    assert manager_snapshot["versions"] == {} and manager_snapshot["pulls"] == []
    assert manager_snapshot["event_count"] == 12
    assert set(manager_snapshot["agents"]) == {"A", "B", "C", "D"}
    assert all(a["state"] == "done" for a in manager_snapshot["agents"].values())
    assert (run_dir / "manager" / "events.jsonl").is_file()
    assert (run_dir / "manager" / "decisions.jsonl").is_file()
    # Part 1 tracking: real line counts reach the manager, every event accepted.
    for tid, agent in r["agents"].items():
        assert agent["tracking"]["sink_errors"] == []
        assert (run_dir / "agents" / tid / "states.jsonl").is_file()
        assert manager_snapshot["agents"][tid]["metrics"]["commands"] == 2
    lines = sum(
        f["added"] for a in manager_snapshot["agents"].values() for f in a["file_changes"].values()
    )
    assert lines > 0
    if mode == "isolated":
        assert "tinydb/utils.py" in manager_snapshot["agents"]["A"]["file_changes"]
    assert r["artifacts"]["manager"] == "manager/snapshot.json"
    for tid, agent in r["agents"].items():
        assert agent["pass"]
        assert agent["error"] is None
        assert agent["exit_status"] == "Submitted"
        assert agent["test"]["regression"]["passed"] == 228
        assert agent["metrics"]["failed_command_count"] == 0
        assert agent["metrics"]["wasted_tokens"] is None
        assert agent["commands"][0]["returncode"] == 0
        assert agent["limits"] == {"steps": 50, "cost_usd": 3.0, "wall_time_s": 900}
        assert (run_dir / "agents" / tid / "trajectory.json").is_file()
        assert json.loads((run_dir / "agents" / tid / "result.json").read_text()) == agent
    assert not (run_dir / "workspaces" / ("A" if mode == "isolated" else "shared")).exists()
    saved = json.loads((run_dir / "result.json").read_text())
    assert saved["mode"] == mode
    if mode == "shared":
        assert r["pass"] and r["tasks_passed"] == 4
        assert all(task["result"] == "succeeded" for task in manager_snapshot["tasks"].values())
        assert r["integration"]["patch_rejection_count"] == 0
        assert r["contention"]["overlapping_source_change_window_count"] > 0
        assert all(a["grading_scope"] == "shared_final_workspace" for a in r["agents"].values())
    else:
        # Each task passes alone; whole patches repeat prerequisite changes.
        assert not r["pass"] and r["tasks_passed"] == 1
        assert r["integration"]["patch_rejection_count"] == 3
        assert manager_snapshot["tasks"]["A"]["result"] == "succeeded"
        assert all(manager_snapshot["tasks"][tid]["result"] == "failed" for tid in "BCD")
        assert [a["status"] for a in r["integration"]["attempts"]] == [
            "applied", "rejected", "rejected", "rejected",
        ]
        assert r["contention"]["overlapping_source_change_window_count"] == 0


def test_metrics_do_not_claim_exact_waste_or_overwrites():
    steps = [
        {"input_tokens": 10, "output_tokens": 2, "cache_read_tokens": 3, "cache_creation_tokens": 4},
        {"input_tokens": 20, "output_tokens": 5, "cache_read_tokens": 0, "cache_creation_tokens": 0},
    ]
    commands = [
        {"step": 0, "returncode": 1, "started_at": 1, "finished_at": 3,
         "changed_source_files": ["tinydb/table.py"], "output_tail": "error: patch does not apply"},
        {"step": 0, "returncode": 2, "started_at": 2, "finished_at": 4,
         "changed_source_files": ["tinydb/table.py"]},
        {"step": 1, "returncode": None, "started_at": 4, "finished_at": 5,
         "changed_source_files": []},
    ]
    metrics = command_metrics(commands, steps)
    assert metrics["failed_command_count"] == 2
    assert metrics["failed_command_step_count"] == 1
    assert metrics["reported_conflict_command_count"] == 1
    assert metrics["failed_command_step_tokens"]["total_tokens"] == 12
    assert metrics["wasted_tokens"] is None
    records = {"A": {"commands": commands[:1]}, "B": {"commands": commands[1:]}}
    contention = contention_metrics(records, "shared")
    assert contention["overlapping_source_change_window_count"] == 1
    assert contention["confirmed_overwrite_count"] is None
    assert contention_metrics(records, "isolated")["overlapping_source_change_window_count"] == 0


def test_dependency_prompt_and_invalid_input(tmp_path):
    ts = TaskSet.load()
    prompt = parallel_prompt(ts, "D", "shared", tmp_path)
    for tid in "ABC":
        assert f"Task {tid} (prerequisite)" in prompt
    assert "Task D (your assignment)" in prompt
    assert "oracle.patch" not in prompt
    with pytest.raises(ValueError, match="unknown baseline"):
        run_parallel("invalid")
    with pytest.raises(ValueError, match="one scripted model"):
        run_parallel("shared", models={})


def test_failed_agent_commands_are_logged(tmp_path):
    models = {tid: scripted_model([("Deliberately fail.", "false")]) for tid in "ABCD"}
    r = run_parallel("shared", model_name="scripted-failure", models=models,
                     run_dir=tmp_path / "failure")
    assert not r["pass"] and r["tasks_passed"] == 0
    for agent in r["agents"].values():
        assert agent["metrics"]["failed_command_count"] == 1
        assert not agent["pass"]
        assert agent["test"]["regression"]["passed"] == 228


def test_setup_error_is_persisted_and_worktrees_cleaned(tmp_path, monkeypatch):
    def fail_build(*args, **kwargs):
        raise RuntimeError("intentional setup failure")

    monkeypatch.setattr("arcade_bench.run_parallel.build_agent", fail_build)
    run_dir = tmp_path / "setup-failure"
    with pytest.raises(RuntimeError, match="intentional setup failure"):
        run_parallel("isolated", scripted=True, run_dir=run_dir)
    error = json.loads((run_dir / "error.json").read_text())
    assert error["exit_status"] == "RuntimeError"
    assert "intentional setup failure" in error["error"]
    assert not (run_dir / "result.json").exists()
    assert not any((run_dir / "workspaces" / tid).exists() for tid in "ABCD")
