"""Reading the Part 2 manager snapshot: task-level fault signals and the coarse recovery set."""

import pytest

from arcade_bench.manager import AgentManager, AgentState, EventKind, StateEvent
from arcade_bench.recovery.snapshot_adapter import ManagerView

DAG = {"A": [], "B": ["A"], "C": ["A"], "D": ["B", "C"]}


def event(agent, kind, state, t):
    return StateEvent(agent_id=agent, task_id=agent, kind=kind, state=state, timestamp=t)


def manager_after_a_fails():
    m = AgentManager(DAG, assignments={t: t for t in DAG})
    m.ingest(event("A", EventKind.START, AgentState.WORKING_CODEBASE, 1000.0))
    m.ingest(event("B", EventKind.START, AgentState.WORKING_CODEBASE, 1000.0))
    m.ingest(event("C", EventKind.START, AgentState.WORKING_CODEBASE, 1000.0))
    m.ingest(event("B", EventKind.END, AgentState.WORKING_CODEBASE, 1009.0))  # B worked 9 s
    m.ingest(event("B", EventKind.START, AgentState.WAITING_AGENT, 1009.0))
    m.ingest(event("C", EventKind.END, AgentState.WORKING_CODEBASE, 1002.0))  # C worked 2 s
    m.ingest(event("C", EventKind.START, AgentState.WAITING_AGENT, 1002.0))
    m.ingest(event("A", EventKind.END, AgentState.WORKING_CODEBASE, 1005.0))
    m.ingest(event("A", EventKind.START, AgentState.DONE, 1005.0))
    m.record_task_result("A", successful=False, details={"hidden_ok": False})
    return m


def test_failed_result_is_the_fault_signal_and_descendants_follow_the_dag():
    view = ManagerView.from_snapshot(manager_after_a_fails().snapshot())
    assert view.failed_tasks() == ["A"]
    assert view.descendants("A") == ["B", "C", "D"]
    assert view.descendants("B") == ["D"]


def test_task_level_rollback_redoes_started_descendants_upstream_first_by_work_at_stake():
    view = ManagerView.from_snapshot(manager_after_a_fails().snapshot())
    coarse = view.task_level_rollback("A")
    assert coarse["redo"] == ["A", "B", "C"]  # B has more work at stake than C; D never started
    assert coarse["untouched"] == ["D"]


def test_unknown_schema_is_rejected():
    snap = manager_after_a_fails().snapshot()
    with pytest.raises(ValueError, match="schema"):
        ManagerView.from_snapshot(snap | {"schema_version": 3})


def test_legacy_snapshot_still_loads_without_exchange_history():
    snap = manager_after_a_fails().snapshot()
    del snap["versions"], snap["pulls"]
    view = ManagerView.from_snapshot(snap | {"schema_version": 1})
    assert view.failed_tasks() == ["A"] and view.versions == {} and view.pulls == []


def test_part1_cost_outranks_working_time_as_work_at_stake():
    snap = manager_after_a_fails().snapshot()
    snap["tasks"]["C"]["metrics"] = {"cost_usd": 0.9, "tokens_total": 50_000}  # C did less time but more spend
    snap["tasks"]["B"]["metrics"] = {"cost_usd": 0.2, "tokens_total": 9_000}
    assert ManagerView.from_snapshot(snap).task_level_rollback("A")["redo"] == ["A", "C", "B"]
