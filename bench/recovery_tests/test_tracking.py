"""Part 1 tracker integration: foreign file changes are absorbed, waits and done are reported once."""

import subprocess

import pytest

from arcade_bench.manager import AgentManager
from arcade_bench.recovery.tracking import TrackerBridge
from arcade_bench.tracker import AgentTracker, WorkspaceObserver

pytestmark = pytest.mark.testbed


def tracked(wd, sink=None):
    tracker = AgentTracker("B", "B", sink=sink, observer=WorkspaceObserver(wd))
    tracker.begin()
    return tracker


def cat(tracker, wd):
    with tracker.track_command("cat tinydb/utils.py", workdir=wd) as r:
        r["output"] = {"returncode": 0}


def pull_like_change(ts, wd):
    subprocess.run(["git", "apply", str(ts.tasks["A"].dir / "oracle.patch")], cwd=wd, check=True)


def test_without_absorb_pulled_code_is_credited_to_the_next_command(ts, worktrees):
    """The problem the bridge fixes, shown on the unmodified Part 1 tracker."""
    wd = worktrees("B")
    tracker = tracked(wd)
    pull_like_change(ts, wd)
    cat(tracker, wd)
    assert tracker.metrics()["lines_added"] == 19


def test_absorbed_pull_is_reported_as_external_not_as_the_agents_work(ts, worktrees):
    wd = worktrees("B")
    tracker = tracked(wd)
    bridge = TrackerBridge({"B": tracker})
    pull_like_change(ts, wd)
    assert bridge.absorb("B", "pull") == {"tinydb/utils.py": {"added": 19, "deleted": 1}}
    cat(tracker, wd)
    assert tracker.metrics()["lines_added"] == 0 and tracker.files == {}
    assert bridge.external_summary("B") == {"events": 1, "lines_by_reason": {"pull": {"added": 19, "deleted": 1}}}


def test_waits_and_done_reach_the_manager_as_valid_events(worktrees):
    wd = worktrees("B")
    manager = AgentManager({"A": [], "B": ["A"]}, assignments={"A": "A", "B": "B"})
    tracker = tracked(wd, sink=manager.ingest)
    bridge = TrackerBridge({"B": tracker})
    bridge("B", "pulling", {"waiting_on_agent": "A", "reason": "pull"})
    bridge("B", "running", {})
    bridge("B", "parked", {"reason": "submitted"})
    assert manager.snapshot()["tasks"]["B"]["status"] == "completed"
    bridge("B", "running", {})  # reopened by recovery
    assert manager.snapshot()["tasks"]["B"]["finished_at"] is None
    bridge("B", "parked", {"reason": "submitted"})
    bridge("B", "exited", {"exit_status": "Submitted"})
    assert tracker.errors == []
    states = [(e["kind"], e["state"]) for e in tracker.events]
    assert states.count(("start", "waiting_agent")) == 1
    assert states.count(("start", "done")) == 2 and states[-1] == ("start", "done")
    assert states.count(("reopen", "done")) == 1
    assert manager.snapshot()["agents"]["B"]["state"] == "done"
