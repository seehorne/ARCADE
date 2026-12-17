"""Handing off a task with its checkpoint (#3): Part 1's release, Part 2's two-phase transfer, Part 3's restore."""

import json
import os
import subprocess
import sys

import pytest

from arcade_bench.manager import AgentManager, AgentState, ManagerError
from arcade_bench.tracker import AgentTracker


def tracker_log(run_dir, task, agent):
    path = run_dir / "agents" / task / ("states.jsonl" if agent == task else f"states.{agent}.jsonl")
    return [json.loads(line) for line in path.read_text().splitlines()]


def snapshot(run_dir):
    return json.loads((run_dir / "manager" / "snapshot.json").read_text())


# ---- Part 1 and Part 2, without the harness ---------------------------------------------------------
def test_release_ends_the_state_without_finishing_so_the_task_can_be_transferred():
    manager = AgentManager({"A": [], "B": ["A"]}, assignments={"A": "A", "B": "B"})
    old = AgentTracker("B", "B", sink=manager.ingest)
    old.begin()
    manager.register_agent("B-w2")
    t = manager.request_transfer("B", source_agent="B", target_agent="B-w2", reason="test")
    with pytest.raises(ManagerError, match="must end its active state"):
        manager.complete_transfer(t["transfer_id"], handoff={"checkpoint": "c003"})
    old.release(reason="handed B to B-w2")
    assert old.events[-1]["kind"] == "end" and old.events[-1]["details"]["released"] == "handed B to B-w2"
    snap = manager.snapshot()
    assert snap["agents"]["B"]["state"] is None and snap["tasks"]["B"]["status"] != "completed"
    done = manager.complete_transfer(t["transfer_id"], handoff={"checkpoint": "c003"})
    assert done["status"] == "completed" and manager.snapshot()["tasks"]["B"]["owner"] == "B-w2"
    new = AgentTracker("B-w2", "B", sink=manager.ingest)
    new.begin({"trigger": "handoff"})
    new.finish(exit_status="Submitted")
    assert not new.errors and manager.snapshot()["agents"]["B-w2"]["state"] == AgentState.DONE.value


def test_a_released_agent_whose_transfer_is_cancelled_can_still_finish():
    manager = AgentManager({"A": [], "B": ["A"]}, assignments={"A": "A", "B": "B"})
    old = AgentTracker("B", "B", sink=manager.ingest)
    old.begin()
    manager.register_agent("B-w2")
    t = manager.request_transfer("B", source_agent="B", target_agent="B-w2", reason="test")
    old.release(reason="handing B over")
    manager.cancel_transfer(t["transfer_id"], reason="the handoff failed")
    old.finish(exit_status="RuntimeError", error="outage")
    snap = manager.snapshot()
    assert not old.errors and snap["agents"]["B"]["state"] == AgentState.DONE.value
    assert snap["tasks"]["B"]["owner"] == "B" and snap["tasks"]["B"]["status"] == "completed"


def test_release_without_an_open_state_emits_nothing():
    t = AgentTracker("B", "B")
    t.release(reason="never started")
    assert t.events == [] and t.state is None


# ---- in the harness (T6) -----------------------------------------------------------------------------
@pytest.mark.testbed
def test_an_agent_that_keeps_crashing_hands_its_task_and_latest_checkpoint_to_a_new_agent(tmp_path):
    from arcade_bench.recovery.run_arcade import run_arcade

    rd = tmp_path / "arcade"
    r = run_arcade(scripted="T6", run_dir=rd)
    assert r["pass"]
    b = r["agents"]["B"]
    assert b["exit_status"] == "Submitted" and b["agent_ids"] == ["B", "B-w2"]
    rec = b["recovery"]
    assert rec["crashes"] == 3 and rec["notices"] == ["crash", "crash", "handoff"] and rec["discarded_steps"] == 0
    (h,) = rec["handoffs"]
    assert h["from"] == "B" and h["to"] == "B-w2" and h["checkpoint"] != "c000"
    assert "tests/test_golden_B.py" in h["files"]
    assert r["recovery"]["latest_versions"]["B"] == "B@v2"  # the new agent finished B's remaining work
    # Nobody else was disturbed: D had built on B@v1, and keeps it.
    assert all(r["agents"][a]["recovery"]["rollbacks"] == 0 for a in "ACD")
    # Part 2: one completed transfer, with the checkpoint in its handoff record; B-w2 owns the task.
    snap = snapshot(rd)
    (t,) = snap["transfers"]
    assert (t["status"], t["source_agent"], t["target_agent"]) == ("completed", "B", "B-w2")
    assert t["handoff"]["checkpoint"] == h["checkpoint"] and t["handoff"]["workspace"].endswith("workspaces/B")
    assert snap["tasks"]["B"]["owner"] == "B-w2" and snap["tasks"]["B"]["status"] == "completed"
    assert snap["agents"]["B"]["task_id"] is None and snap["agents"]["B"]["state"] is None
    # Part 1: B's log ends with the release of its last state; B-w2's ends with done.
    old, new = tracker_log(rd, "B", "B"), tracker_log(rd, "B", "B-w2")
    assert old[-1]["kind"] == "end" and "released" in old[-1]["details"]
    assert (new[-1]["kind"], new[-1]["state"]) == ("start", "done")
    assert not any("sink_error" in e for e in old + new)


@pytest.mark.testbed
def test_restart_agent_hands_over_the_first_checkpoint_so_the_task_starts_over(tmp_path):
    from arcade_bench.recovery.run_arcade import run_arcade

    r = run_arcade(scripted="T6", strategy="restart_agent", run_dir=tmp_path / "restart")
    assert r["pass"]
    (h,) = r["agents"]["B"]["recovery"]["handoffs"]
    assert h["checkpoint"] == "c000"
    assert r["agents"]["D"]["recovery"]["rollbacks"] > 0  # B's versions were withdrawn, so D redid its work


@pytest.mark.testbed
def test_without_handoffs_the_agent_exits_and_its_remaining_work_is_lost(tmp_path):
    from arcade_bench.recovery.run_arcade import run_arcade

    rd = tmp_path / "no-handoff"
    r = run_arcade(scripted="T6", run_dir=rd, handoff=False)
    b = r["agents"]["B"]
    assert b["exit_status"] == "RuntimeError" and b["agent_ids"] == ["B"] and b["recovery"]["handoffs"] == []
    assert r["recovery"]["latest_versions"]["B"] == "B@v1"  # B@v2 was never made
    assert snapshot(rd)["transfers"] == []


@pytest.mark.testbed
def test_a_task_is_handed_off_at_most_once_so_an_outage_for_every_agent_ends(tmp_path, monkeypatch):
    from dataclasses import replace

    from arcade_bench.recovery import scripted
    from arcade_bench.recovery.run_arcade import run_arcade

    t6 = scripted.SCENARIOS["T6"]
    monkeypatch.setitem(scripted.SCENARIOS, "T6-sticky",
                        replace(t6, name="T6-sticky", outage={**t6.outage, "sticky": True}))
    rd = tmp_path / "sticky"
    r = run_arcade(scripted="T6-sticky", run_dir=rd)
    b = r["agents"]["B"]
    assert b["exit_status"] == "RuntimeError" and b["agent_ids"] == ["B", "B-w2"]
    rec = b["recovery"]
    assert rec["crashes"] == 6 and [h["to"] for h in rec["handoffs"]] == ["B-w2"]  # B-w2 used its restarts, then exited
    snap = snapshot(rd)
    assert [(t["status"], t["target_agent"]) for t in snap["transfers"]] == [("completed", "B-w2")]
    assert snap["tasks"]["B"]["owner"] == "B-w2" and "B-w3" not in snap["agents"]
    assert not any("sink_error" in e for e in tracker_log(rd, "B", "B") + tracker_log(rd, "B", "B-w2"))


@pytest.mark.testbed
@pytest.mark.parametrize("failure", ["rejected", "complete_fails"])
def test_a_failed_handoff_is_cancelled_and_the_agent_exits(tmp_path, monkeypatch, failure):
    from arcade_bench.recovery.run_arcade import run_arcade

    if failure == "rejected":
        monkeypatch.setattr(AgentManager, "_transfer_rejection", lambda self, task, source, target: "test refusal")
    else:
        def refuse(self, transfer_id, **kw):
            raise ManagerError("test refusal")
        monkeypatch.setattr(AgentManager, "complete_transfer", refuse)
    rd = tmp_path / failure
    r = run_arcade(scripted="T6", run_dir=rd)
    b = r["agents"]["B"]
    assert b["exit_status"] == "RuntimeError" and b["agent_ids"] == ["B"]
    (t,) = snapshot(rd)["transfers"]
    assert t["status"] == ("rejected" if failure == "rejected" else "cancelled")
    assert snapshot(rd)["tasks"]["B"]["owner"] == "B"
    assert not any("sink_error" in e for e in tracker_log(rd, "B", "B"))


@pytest.mark.testbed
def test_a_run_killed_after_a_handoff_resumes_with_the_new_agent(tmp_path):
    from arcade_bench.recovery.run_arcade import run_arcade

    rd = tmp_path / "killed"
    p = subprocess.run([sys.executable, "-m", "arcade_bench.recovery.run_arcade", "--scripted", "T6",
                        "--kill", "B:11", "--run-dir", str(rd)], capture_output=True, text=True, env=os.environ,
                       timeout=300)
    assert p.returncode == 137, p.stderr[-2000:]
    state = json.loads((rd / "recovery" / "state.json").read_text())
    assert state["slots"]["B"]["worker"] == "B-w2"  # killed after the handoff
    r = run_arcade(resume=True, run_dir=rd)
    assert r["pass"] and r["agents"]["B"]["agent_ids"] == ["B", "B-w2"]
    assert r["recovery"]["latest_versions"]["B"] == "B@v2"
    snap = snapshot(rd)  # the resumed manager replayed the transfer before B-w2's events
    assert [(t["status"], t["target_agent"]) for t in snap["transfers"]] == [("completed", "B-w2")]
    assert snap["tasks"]["B"]["owner"] == "B-w2" and snap["agents"]["B-w2"]["state"] == "done"
    assert not any("sink_error" in e for e in tracker_log(rd, "B", "B-w2"))


_DIE_DURING_HANDOFF = r'''
import os, sys
from pathlib import Path
from arcade_bench.manager import AgentManager
from arcade_bench.tracker import AgentTracker
from arcade_bench.recovery.run_arcade import run_arcade

point = sys.argv[1]
if point == "released":  # the old agent's state has ended; the transfer is approved, not completed
    release = AgentTracker.release
    def die_after_release(self, **kw):
        release(self, **kw)
        os._exit(137)
    AgentTracker.release = die_after_release
elif point == "completed":  # the manager completed the transfer; the controller has not saved its state yet
    complete = AgentManager.complete_transfer
    def die_after_complete(self, *a, **kw):
        complete(self, *a, **kw)
        os._exit(137)
    AgentManager.complete_transfer = die_after_complete
else:  # "saved": the controller saved the handoff; the new agent has not started
    begin = AgentTracker.begin
    def die_at_handoff_begin(self, details=None):
        if (details or {}).get("trigger") == "handoff":
            os._exit(137)
        return begin(self, details)
    AgentTracker.begin = die_at_handoff_begin
run_arcade(scripted="T6", run_dir=Path(sys.argv[2]))
'''


@pytest.mark.testbed
@pytest.mark.parametrize("point", ["released", "completed", "saved"])
def test_a_run_killed_during_the_handoff_resumes_consistently(tmp_path, point):
    from arcade_bench.recovery.run_arcade import run_arcade

    rd = tmp_path / point
    p = subprocess.run([sys.executable, "-c", _DIE_DURING_HANDOFF, point, str(rd)], capture_output=True, text=True,
                       env=os.environ, timeout=300)
    assert p.returncode == 137, p.stderr[-2000:]
    saved_worker = json.loads((rd / "recovery" / "state.json").read_text())["slots"]["B"]["worker"]
    assert saved_worker == ("B-w2" if point == "saved" else "B")
    r = run_arcade(resume=True, run_dir=rd)
    b = r["agents"]["B"]
    assert r["pass"] and b["exit_status"] == "Submitted" and b["agent_ids"] == ["B", "B-w2"]
    assert [h["to"] for h in b["recovery"]["handoffs"]] == ["B-w2"]
    assert r["recovery"]["latest_versions"]["B"] == "B@v2"
    snap = snapshot(rd)  # one transfer: replayed if it was saved, made again by B otherwise
    assert [(t["status"], t["source_agent"], t["target_agent"]) for t in snap["transfers"]] == [("completed", "B", "B-w2")]
    assert snap["tasks"]["B"]["owner"] == "B-w2" and snap["agents"]["B-w2"]["state"] == "done"
    assert snap["agents"]["B"]["state"] is None and snap["agents"]["B"]["task_id"] is None
    # Part 1 and Part 2 agree for both agents.
    journal = [json.loads(line) for line in (rd / "manager" / "events.jsonl").read_text().splitlines()]
    for agent in ("B", "B-w2"):
        log = tracker_log(rd, "B", agent)
        assert not any("sink_error" in e for e in log)
        mine = [((x.get("event", x))["kind"], (x.get("event", x))["state"]) for x in journal
                if (x.get("event", x))["agent_id"] == agent]
        assert [(e["kind"], e["state"]) for e in log] == mine, agent
    assert "released" in tracker_log(rd, "B", "B")[-1]["details"]


def test_recovery_holds_follow_the_task_to_its_new_agent():
    manager = AgentManager({"A": [], "B": ["A"], "D": ["B"]}, assignments={"A": "A", "B": "B", "D": "D"},
                           version_readiness=True)
    manager.record_publish("B", "B@v1", sequence=1)
    manager.apply_recovery(sequence=2, fault={"kind": "semantic", "version": "B@v1"}, targets={}, fix_forward=["B"],
                           holds={"D": ["B"]}, versions=["B@v1"], pulls=[])
    assert manager.recovery_hold("D") == {"B": 2}
    manager.register_agent("B-w2")
    t = manager.request_transfer("B", source_agent="B", target_agent="B-w2", reason="B's model is down")
    manager.complete_transfer(t["transfer_id"], handoff={"checkpoint": "c004"})
    assert manager.recovery_hold("D") == {"B-w2": 2}  # D now waits on B's task through its new agent
    assert not manager.release_recovery_hold("D")  # no replacement yet; before the fix this raised ManagerError
    manager.record_publish("B-w2", "B@v2", sequence=3)
    manager.record_version_result("B@v2", outcome="passed")
    assert manager.release_recovery_hold("D")
