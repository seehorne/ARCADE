"""Unit tests for the Part 2 manager/controller."""

import json
from datetime import datetime, timedelta, timezone

import pytest

from arcade_bench.manager import (
    AgentManager,
    AgentState,
    EventKind,
    ManagerError,
    ManagerJournal,
    StateEvent,
)


T0 = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)


def event(agent, task, kind, state, seconds=0, details=None):
    return StateEvent(
        agent_id=agent,
        task_id=task,
        kind=EventKind(kind),
        state=AgentState(state),
        timestamp=T0 + timedelta(seconds=seconds),
        details=details or {},
    )


def manager(journal=None):
    return AgentManager(
        {"A": [], "B": ["A"], "C": ["A"], "D": ["B", "C"]},
        assignments={"agent-a": "A", "agent-b": "B", "agent-c": "C", "agent-d": "D"},
        journal=journal,
        clock=lambda: T0,
    )


def finish(mgr, agent, task, start=0, end=10, details=None):
    mgr.ingest(event(agent, task, "start", "working_codebase", start))
    mgr.ingest(event(agent, task, "end", "working_codebase", end, details))
    mgr.ingest(event(agent, task, "start", "done", end))


def test_lifecycle_aggregation_and_dag_wait_classification():
    mgr = manager()
    waiting = mgr.ingest(event(
        "agent-b", "B", "start", "waiting_io", 1,
        {"resource": "unspecified"},
    ))
    assert waiting["manager"]["wait"] == {
        "classification": "dependency",
        "blocking_tasks": ["A"],
        "blocking_agents": ["agent-a"],
        "ready": False,
    }
    mgr.ingest(event("agent-b", "B", "end", "waiting_io", 6))
    finish(mgr, "agent-a", "A", 2, 12, {
        "files": {
            "tinydb/utils.py": {"added": 8, "deleted": 1},
            "tests/test_utils.py": {"added": 3, "deleted": 0},
        },
        "metrics": {"complexity": 4, "progress": 0.75},
    })

    snapshot = mgr.snapshot(timestamp=T0 + timedelta(seconds=15))
    assert snapshot["agents"]["agent-b"]["state_durations_seconds"]["waiting_io"] == 5
    assert snapshot["agents"]["agent-a"]["file_changes"]["tinydb/utils.py"] == {
        "added": 8, "deleted": 1,
    }
    assert snapshot["agents"]["agent-a"]["metrics"] == {"complexity": 4, "progress": 0.75}
    assert snapshot["tasks"]["A"]["metrics"] == {"complexity": 4, "progress": 0.75}
    assert snapshot["tasks"]["A"]["file_changes"]["tinydb/utils.py"] == {
        "added": 8, "deleted": 1,
    }
    assert snapshot["tasks"]["A"]["state_durations_seconds"]["working_codebase"] == 10
    assert snapshot["tasks"]["A"]["status"] == "completed"
    assert snapshot["tasks"]["B"]["blocking_tasks"] == []
    ready = [d for d in snapshot["decisions"] if d["kind"] == "task_ready"]
    assert {d["context"]["task_id"] for d in ready} == {"B", "C"}


def test_state_machine_rejects_bad_or_out_of_order_events():
    mgr = manager()
    with pytest.raises(ManagerError, match="when none was active"):
        mgr.ingest(event("agent-a", "A", "end", "waiting_io", 1))

    mgr.ingest(event("agent-a", "A", "start", "working_codebase", 2))
    with pytest.raises(ManagerError, match="before ending"):
        mgr.ingest(event("agent-a", "A", "start", "waiting_io", 3))
    with pytest.raises(ManagerError, match="but 'working_codebase' is active"):
        mgr.ingest(event("agent-a", "A", "end", "waiting_io", 4))
    with pytest.raises(ManagerError, match="out-of-order"):
        mgr.ingest(event("agent-a", "A", "end", "working_codebase", 1))


def test_file_change_schema_is_validated():
    mgr = manager()
    mgr.ingest(event("agent-a", "A", "start", "working_codebase", 0))
    with pytest.raises(ManagerError, match="must be integers"):
        mgr.ingest(event(
            "agent-a", "A", "end", "working_codebase", 1,
            {"files": [{"path": "tinydb/a.py", "added": None, "deleted": 0}]},
        ))
    snapshot = mgr.snapshot()
    assert snapshot["agents"]["agent-a"]["state"] == "working_codebase"
    assert snapshot["agents"]["agent-a"]["state_durations_seconds"] == {}


def test_two_phase_transfer_changes_owner_only_after_handoff():
    mgr = manager()
    finish(mgr, "agent-a", "A", 0, 5)
    approved = mgr.request_transfer(
        "B", source_agent="agent-b", target_agent="agent-a",
        reason="move ready work to an available agent", timestamp=T0 + timedelta(seconds=6),
    )
    assert approved["status"] == "approved"
    assert mgr.snapshot()["tasks"]["B"]["owner"] == "agent-b"
    assert mgr.snapshot()["tasks"]["B"]["status"] == "transferring"
    competing = mgr.request_transfer(
        "C", source_agent="agent-c", target_agent="agent-a",
        reason="competing reservation", timestamp=T0 + timedelta(seconds=6),
    )
    assert competing["status"] == "rejected"
    assert "target is reserved" in competing["detail"]

    completed = mgr.complete_transfer(
        approved["transfer_id"],
        handoff={"checkpoint": "checkpoints/B-0042", "files": ["tinydb/table.py"]},
        timestamp=T0 + timedelta(seconds=7),
    )
    assert completed["status"] == "completed"
    snapshot = mgr.snapshot(timestamp=T0 + timedelta(seconds=8))
    assert snapshot["tasks"]["B"]["owner"] == "agent-a"
    assert snapshot["agents"]["agent-b"]["task_id"] is None
    assert snapshot["agents"]["agent-a"]["task_id"] == "B"
    assert snapshot["agents"]["agent-a"]["state"] is None

    mgr.ingest(event("agent-a", "B", "start", "working_codebase", 8))


def test_transfer_rejects_busy_target_and_active_source_handoff():
    mgr = manager()
    rejected = mgr.request_transfer(
        "B", source_agent="agent-b", target_agent="agent-c", reason="rebalance",
    )
    assert rejected["status"] == "rejected"
    assert "unfinished task 'C'" in rejected["detail"]

    finish(mgr, "agent-a", "A", 0, 2)
    mgr.ingest(event("agent-b", "B", "start", "working_codebase", 3))
    approved = mgr.request_transfer(
        "B", source_agent="agent-b", target_agent="agent-a", reason="rebalance",
        timestamp=T0 + timedelta(seconds=4),
    )
    with pytest.raises(ManagerError, match="must end its active state"):
        mgr.complete_transfer(approved["transfer_id"], handoff={"checkpoint": "cp"})


def test_verification_failure_becomes_recovery_input():
    mgr = manager()
    mgr.ingest(event("agent-b", "B", "start", "waiting_agent", 0))
    finish(mgr, "agent-a", "A", 0, 2)
    mgr.record_task_result(
        "A", successful=False, details={"hidden_test": "failed"},
        timestamp=T0 + timedelta(seconds=3),
    )
    snapshot = mgr.snapshot()
    assert snapshot["tasks"]["A"]["status"] == "failed"
    assert snapshot["tasks"]["B"]["blocking_tasks"] == ["A"]
    assert snapshot["tasks"]["C"]["blocking_tasks"] == ["A"]
    assert snapshot["agents"]["agent-b"]["wait"]["ready"] is False
    assert snapshot["next_actions"]["dependency_blocked_agents"] == ["agent-b"]
    assert any(decision["kind"] == "task_blocked" for decision in snapshot["decisions"])


def test_version_readiness_tracks_verified_publications_and_retracted_reads():
    mgr = AgentManager({"A": [], "B": ["A"]}, assignments={"a": "A", "b": "B"},
                       version_readiness=True)
    mgr.ingest(event("b", "B", "start", "waiting_agent"))
    mgr.record_publish("a", "A@v1", sequence=1)
    assert mgr.select_version("A") is None
    assert mgr.select_version("A", optimistic=True) == "A@v1"
    mgr.record_version_result("A@v1", outcome="passed")
    mgr.record_pull("b", "A@v1", sequence=2)
    snap = mgr.snapshot()
    assert snap["tasks"]["A"]["finished_at"] is None and snap["tasks"]["A"]["result"] is None
    assert snap["tasks"]["A"]["latest_verified_version"] == "A@v1"
    assert snap["tasks"]["B"]["blocking_tasks"] == [] and snap["agents"]["b"]["wait"]["ready"]

    mgr.record_publish("a", "A@v2", sequence=3)
    mgr.record_version_result("A@v2", outcome="error", detail="grader unavailable")
    assert mgr.select_version("A") == "A@v1"
    mgr.retract_exchange(versions=["A@v1"], pulls=[2], reason="rollback")
    mgr.record_publish("a", "A@v3", sequence=4, verification_pending=False)
    mgr.record_publish("a", "A@v4", sequence=5)
    mgr.retract_exchange(versions=["A@v4"], reason="rollback")
    mgr.record_version_result("A@v4", outcome="passed")  # a late pass cannot restore it
    assert mgr.select_version("A") is None
    assert mgr.select_version("A", allow_unchecked=True) == "A@v3"
    snap = mgr.snapshot()
    assert snap["versions"]["A@v1"]["status"] == "withdrawn"
    assert snap["versions"]["A@v1"]["verification"]["status"] == "passed"
    assert snap["versions"]["A@v2"]["verification"]["detail"] == "grader unavailable"
    assert snap["versions"]["A@v3"]["verification"]["status"] == "unchecked"
    assert snap["versions"]["A@v4"]["status"] == "withdrawn"
    assert snap["tasks"]["B"]["blocking_tasks"] == ["A"]
    assert snap["pulls"][0]["version"] == "A@v1" and snap["pulls"][0]["retracted"]


def test_recovery_gate_waits_for_a_new_pass_and_audits_reopen_and_release():
    mgr = AgentManager({"A": [], "B": ["A"]}, assignments={"a": "A", "b": "B"},
                       version_readiness=True, clock=lambda: T0)
    for seq in (1, 2):
        mgr.record_publish("a", f"A@v{seq}", sequence=seq)
        mgr.record_version_result(f"A@v{seq}", outcome="passed")
    mgr.ingest(event("a", "A", "start", "done", details={"successful": True}))
    mgr.apply_recovery(sequence=3, fault={"kind": "semantic", "version": "A@v2"},
                       targets={"b": "c001"}, fix_forward=["a"], holds={"b": ["a"]},
                       versions=["A@v2"], pulls=[])
    mgr.reopen_task("A", reason="fix forward")
    snap = mgr.snapshot()
    assert snap["tasks"]["A"]["finished_at"] is None and snap["tasks"]["A"]["result"] is None
    assert snap["tasks"]["B"]["blocking_tasks"] == ["A"]
    assert snap["agents"]["b"]["recovery_hold"] == {"a": 3}
    assert mgr.select_version("A", optimistic=True) is None  # A@v1 passed before recovery
    mgr.record_publish("a", "A@v3", sequence=4)
    assert not mgr.release_recovery_hold("b")
    assert mgr.select_version("A", optimistic=True) is None  # replacement still pending
    mgr.record_version_result("A@v3", outcome="passed")
    assert mgr.release_recovery_hold("b")
    assert mgr.select_version("A") == "A@v3"
    decisions = mgr.snapshot()["decisions"]
    reopened = next(d for d in decisions if d["kind"] == "task_reopened")
    assert reopened["context"]["previous_result"] == "succeeded"
    assert decisions[-1]["kind"] == "recovery_resume" and decisions[-1]["outcome"] == "verified"

    mgr.apply_recovery(sequence=5, fault={"kind": "semantic", "version": "A@v3"},
                       targets={"b": "c001"}, fix_forward=["a"], holds={"b": ["a"]},
                       versions=["A@v3"], pulls=[])
    mgr.record_publish("a", "A@v4", sequence=6, verification_pending=False)
    assert mgr.unchecked_replacements() == ["A@v4"]
    assert mgr.release_recovery_hold("b", interrupted="timed_out")
    assert mgr.select_version("A", optimistic=True) is None
    assert mgr.snapshot()["decisions"][-1]["outcome"] == "timed_out"


def test_jsonl_journal_and_snapshot_are_persisted(tmp_path):
    journal = ManagerJournal(tmp_path / "manager")
    mgr = manager(journal)
    finish(mgr, "agent-a", "A", 0, 2)
    transfer = mgr.request_transfer(
        "B", source_agent="agent-b", target_agent="agent-a", reason="journal test",
        timestamp=T0 + timedelta(seconds=3),
    )
    mgr.complete_transfer(
        transfer["transfer_id"], handoff={"checkpoint": "checkpoints/B-1"},
        timestamp=T0 + timedelta(seconds=4),
    )
    path = mgr.write_snapshot()

    assert path == tmp_path / "manager" / "snapshot.json"
    snapshot = json.loads(path.read_text())
    assert snapshot["schema_version"] == 2
    assert snapshot["event_count"] == 3
    event_lines = (tmp_path / "manager" / "events.jsonl").read_text().splitlines()
    decision_lines = (tmp_path / "manager" / "decisions.jsonl").read_text().splitlines()
    transfer_lines = (tmp_path / "manager" / "transfers.jsonl").read_text().splitlines()
    assert [json.loads(line)["sequence"] for line in event_lines] == [1, 2, 3]
    assert any(json.loads(line)["kind"] == "task_finished" for line in decision_lines)
    assert [json.loads(line)["status"] for line in transfer_lines] == ["approved", "completed"]


@pytest.mark.parametrize("dependencies", [
    {"A": ["missing"]},
    {"A": ["B"], "B": ["A"]},
    {"A": ["A"]},
])
def test_invalid_dag_is_rejected(dependencies):
    with pytest.raises(ManagerError):
        AgentManager(dependencies)
