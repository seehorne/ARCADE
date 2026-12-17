"""The comparison's key claims, on TinyDB with injected faults (scripted, zero cost)."""

import pytest

from arcade_bench.recovery.compare_recovery import stale_tests
from arcade_bench.recovery.faults import FaultInjector
from arcade_bench.recovery.run_arcade import run_arcade
from arcade_bench.run_parallel import run_parallel

pytestmark = pytest.mark.testbed


def run(tmp_path, scenario, strategy):
    return run_arcade(scripted=scenario, strategy=strategy, run_dir=tmp_path / f"{scenario}-{strategy}")


def rolled(r):
    return sorted(a for a, rec in r["agents"].items() if rec["recovery"]["rollbacks"])


def test_t2_late_detection_needs_the_cascade(tmp_path):
    arcade, no_cascade = run(tmp_path, "T2", "arcade"), run(tmp_path, "T2", "no_cascade")
    assert arcade["pass"] and rolled(arcade) == ["B", "D"]  # C, which only pulled A@v1, keeps its work
    # D is never rolled back, so its golden snapshot of B@v1 stays wrong. Grading ignores agent-written tests, so
    # the product passes, but the snapshot is corrupted work left behind.
    assert rolled(no_cascade) == ["B"] and stale_tests(no_cascade) == 1 and stale_tests(arcade) == 0



def test_t1_forward_only_leaves_b_out_of_the_final_product(tmp_path):
    arcade, forward = run(tmp_path, "T1", "arcade"), run(tmp_path, "T1", "forward_only")
    # B@v1 was built on the faulty A@v2. Its check fails, so D's pull of B never gets it. forward_only only tells A
    # to fix, so B never publishes again, and the final integration cannot merge B@v1 into D's version: B's own work
    # (its golden snapshot) is missing. The product passes only because D's scripted merge writes B's method itself.
    assert forward["pass"] and rolled(forward) == [] and forward["integration"]["skipped"] == ["B@v1"]
    assert arcade["pass"] and rolled(arcade) == ["B"] and arcade["integration"]["skipped"] == []

def test_t4_is_the_honest_counter_case(tmp_path):
    arcade, forward = run(tmp_path, "T3", "arcade"), run(tmp_path, "T3", "forward_only")
    assert forward["pass"] and rolled(forward) == []  # nobody's own work depends on the bug
    assert arcade["pass"] and rolled(arcade) == ["B", "D"]  # version-level taint rolls them back anyway


def test_t6_a_crash_after_publishing_does_not_cascade(tmp_path):
    arcade, restart = run(tmp_path, "T5", "arcade"), run(tmp_path, "T5", "restart_agent")
    assert arcade["pass"] and rolled(arcade) == ["A"]
    assert arcade["agents"]["A"]["recovery"]["discarded_steps"] <= 1
    assert restart["pass"] and rolled(restart) == ["A", "B", "C", "D"]  # A's version is retracted: cascade


def test_the_same_fault_breaks_the_shared_baseline(tmp_path):
    injector = FaultInjector(agent="A", mutation="drop_separator", after_steps=0)
    r = run_parallel("shared", scripted=True, run_dir=tmp_path / "shared", agent_hooks={"A": [injector.step_hook]})
    assert injector.fired and r["tasks_passed"] == 0
