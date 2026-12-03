"""Durability: the event log round-trips, and a run whose process is killed resumes and finishes."""

import json
import subprocess
import sys

import pytest

from arcade_bench import BENCH, TESTBED
from arcade_bench.recovery.checkpoint import git
from arcade_bench.recovery.log import EventLog
from arcade_bench.recovery.planner import plan_semantic
from arcade_bench.recovery.run_arcade import _restore_tracker_log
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
    assert snap["versions"]["A@v2"]["status"] == "withdrawn"
    assert snap["versions"]["A@v2"]["verification"]["status"] == "failed"
    assert any(p["agent_id"] == "B" and p["version"] == "A@v2" and p["retracted"]
               for p in snap["pulls"])
    assert (run_dir / "manager.pre-crash-0" / "events.jsonl").is_file()
    assert git(TESTBED, "for-each-ref", f"refs/arcade/{r['run_id']}") == ""
    # Part 1's logs and the manager agree again: same events, and every state that was started is ended.
    journal = [json.loads(x) for x in (run_dir / "manager" / "events.jsonl").read_text().splitlines()]
    for a in "ABCD":
        log = [json.loads(x) for x in (run_dir / "agents" / a / "states.jsonl").read_text().splitlines()]
        assert [(e["kind"], e["state"]) for e in log] == [(e["kind"], e["state"]) for e in journal
                                                           if e["agent_id"] == a]
        assert all(x["kind"] != y["kind"] for x, y in zip(log, log[1:]))


@pytest.mark.testbed
def test_killed_while_held_counts_discarded_steps_once(tmp_path):
    # At A's 10th step A is about to republish its fix, and B has been rolled back past its pull of A@v2 and
    # is held until then. The resume restores B to that same checkpoint, so nothing more is discarded: 5 steps,
    # as without a kill. (If B had not applied its rollback yet, the resume applies it: also 5.)
    run_dir = tmp_path / "run"
    base = [sys.executable, "-m", "arcade_bench.recovery.run_arcade"]
    first = subprocess.run(base + ["--scripted", "T1", "--run-dir", str(run_dir), "--kill", "A:10"],
                           cwd=BENCH, capture_output=True, text=True, timeout=300)
    assert first.returncode == 137
    # Exercise the migration path from a recovery checkpoint written before manager snapshot v2.
    state_path = run_dir / "recovery" / "state.json"
    state = json.loads(state_path.read_text())
    del state["manager_exchange"]
    state_path.write_text(json.dumps(state))
    second = subprocess.run(base + ["--resume", str(run_dir)], cwd=BENCH, capture_output=True, text=True,
                            timeout=300)
    assert second.returncode == 0, second.stderr[-2000:]
    r = json.loads((run_dir / "result.json").read_text())
    assert r["pass"] and r["resumed"]["B"] in ("restored", "pending")
    assert r["agents"]["B"]["recovery"]["discarded_steps"] == 5
    snap = json.loads((run_dir / "manager" / "snapshot.json").read_text())
    assert snap["versions"]["A@v2"]["verification"]["status"] == "failed"
    assert snap["versions"]["B@v1"]["status"] == "withdrawn"


def _event(kind, state, second, **extra):
    return {"agent_id": "A", "task_id": "A", "kind": kind, "state": state, "details": {},
            "timestamp": f"2026-12-01T00:00:{second:02d}+00:00"} | extra


def test_restore_tracker_log_appends_what_only_the_manager_saw(tmp_path):
    states = tmp_path / "states.jsonl"
    logged = [_event("start", "working_codebase", 1),
              _event("start", "waiting_io", 2, sink_error="ManagerError('rejected')")]
    states.write_text("".join(json.dumps(e) + "\n" for e in logged))
    accepted = [_event("start", "working_codebase", 1), _event("end", "working_codebase", 3),
                _event("start", "waiting_agent", 3), _event("end", "waiting_agent", 9)]  # the last is a closure
    assert _restore_tracker_log(states, accepted) == 3
    log = [json.loads(x) for x in states.read_text().splitlines()]
    assert [(e["kind"], e["state"]) for e in log[2:]] == [("end", "working_codebase"), ("start", "waiting_agent"),
                                                          ("end", "waiting_agent")]
    assert all(e["restored_from"] == "manager_journal" for e in log[2:])
    assert _restore_tracker_log(states, accepted) == 0  # idempotent


def test_restore_tracker_log_replaces_a_torn_last_line(tmp_path):
    # The process died halfway through appending the second record.
    states = tmp_path / "states.jsonl"
    states.write_text(json.dumps(_event("start", "working_codebase", 1)) + "\n" + '{"agent_id": "A", "ki')
    accepted = [_event("start", "working_codebase", 1), _event("end", "working_codebase", 2)]
    assert _restore_tracker_log(states, accepted) == 1
    log = [json.loads(x) for x in states.read_text().splitlines()]
    assert [(e["kind"], e["state"]) for e in log] == [("start", "working_codebase"), ("end", "working_codebase")]


def test_restore_tracker_log_leaves_a_log_that_disagrees_alone(tmp_path):
    states = tmp_path / "states.jsonl"
    states.write_text(json.dumps(_event("start", "waiting_io", 1)) + "\n")
    before = states.read_text()
    assert _restore_tracker_log(states, [_event("start", "working_codebase", 1)]) == 0
    assert states.read_text() == before
