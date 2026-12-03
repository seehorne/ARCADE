"""The comparison's key claims, on TinyDB with injected faults (scripted, zero cost)."""

import pytest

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
    assert not no_cascade["pass"] and rolled(no_cascade) == ["B"]  # D's golden snapshot stays wrong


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
