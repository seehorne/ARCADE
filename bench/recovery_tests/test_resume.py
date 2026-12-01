"""Durability: the event log round-trips, and a run whose process is killed resumes and finishes."""

import json
import subprocess
import sys

import pytest

from arcade_bench import BENCH, TESTBED
from arcade_bench.recovery.checkpoint import git
from arcade_bench.recovery.log import EventLog
from arcade_bench.recovery.planner import plan_semantic
from recovery_tests.helpers import History


def test_event_log_state_round_trips():
    h = History("AB")
    h.pub("A")
    h.ck("B", "pre-pull")
    h.pull("B", "A@v1")
    h.pub("B")
    log = h.log
    log.apply_plan(plan_semantic("A@v1", log.active()))
    back = EventLog.from_state(json.loads(json.dumps(log.to_state())))
    assert back.events == log.events and back.retracted == log.retracted and back.blocked == log.blocked
    assert back.now == log.now and back.to_json()["plans"] == log.to_json()["plans"]


@pytest.mark.testbed
def test_killed_mid_recovery_then_resumed(tmp_path):
    run_dir = tmp_path / "run"
    base = [sys.executable, "-m", "arcade_bench.recovery.run_arcade"]
    first = subprocess.run(base + ["--scripted", "T1", "--run-dir", str(run_dir), "--kill", "B:6"],
                           cwd=BENCH, capture_output=True, text=True, timeout=300)
    assert first.returncode == 137 and not (run_dir / "result.json").exists()
    second = subprocess.run(base + ["--resume", str(run_dir)], cwd=BENCH, capture_output=True, text=True,
                            timeout=300)
    assert second.returncode == 0, second.stderr[-2000:]
    r = json.loads((run_dir / "result.json").read_text())
    assert r["pass"] and r["resumed"]["C"] == "parked"
    assert r["recovery"]["latest_versions"] == {"A": "A@v3", "B": "B@v2", "C": "C@v1", "D": "D@v1"}
    assert all(not a["tracking"]["sink_errors"] for a in r["agents"].values())
    snap = json.loads((run_dir / "manager" / "snapshot.json").read_text())
    assert {t["status"] for t in snap["tasks"].values()} == {"completed"}
    assert (run_dir / "manager.pre-crash-0" / "events.jsonl").is_file()
    assert git(TESTBED, "for-each-ref", f"refs/arcade/{r['run_id']}") == ""
