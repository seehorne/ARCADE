"""Baseline recovery strategies: plan shape (pure). End-to-end comparisons are in compare_recovery and test_scenarios."""

from arcade_bench.recovery.baselines import plan_forward_only, plan_no_cascade, plan_restart_all, plan_time_cut
from arcade_bench.recovery.planner import FIX_FORWARD
from recovery_tests.test_planner import harness_fault_history


def test_no_cascade_rolls_back_direct_consumers_only():
    h, pre = harness_fault_history()
    plan = plan_no_cascade("A@v2", h.log.active())
    assert plan.affected == {"B"} and plan.targets["B"] == pre["B"]
    assert plan.blocked == {"A@v2"} and plan.notify == {"A": FIX_FORWARD}


def test_time_cut_sends_everyone_back_before_the_faulty_publish():
    h, _ = harness_fault_history()
    bad = next(p for p in h.log.publishes("A") if p.version == "A@v2")
    plan = plan_time_cut("A@v2", h.log.active())
    assert plan.affected == {"A", "B", "C", "D"}
    assert all(cp.seq < bad.seq for cp in plan.targets.values())
    assert plan.hold == {}  # no dependency graph, so no one knows whom to wait for


def test_restart_all_goes_to_init_and_forward_only_rolls_back_nobody():
    h, _ = harness_fault_history()
    assert {cp.reason for cp in plan_restart_all("A@v2", h.log.active()).targets.values()} == {"init"}
    fo = plan_forward_only("A@v2", h.log.active())
    assert fo.targets == {} and fo.notify == {"A": FIX_FORWARD}
