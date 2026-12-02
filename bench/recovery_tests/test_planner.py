"""Hand-written planner cases on the A -> {B, C} -> D task graph (TinyDB diamond: B and C pull A, D pulls B and C)."""

import pytest

from arcade_bench.recovery.planner import FIX_FORWARD, ROLLBACK, plan_crash, plan_semantic
from recovery_tests.helpers import History, assert_order_respects_hold


def harness_fault_history(c_pulls_bad=False):
    """A@v2 has a flipped sign. B pulls v2; C pulls v1 (or v2 if ``c_pulls_bad``); D pulls B and C."""
    h = History("ABCD")
    h.pub("A")  # A@v1
    h.ck("A", "post-publish")
    if not c_pulls_bad:
        c_pre = h.ck("C", "pre-pull")
        h.pull("C", "A@v1")
    h.ck("D", "pre-pull")
    h.pull("D", "A@v1")
    h.pub("A")  # A@v2 (faulty)
    h.ck("A", "post-publish")
    b_pre = h.ck("B", "pre-pull")
    h.pull("B", "A@v2")
    if c_pulls_bad:
        c_pre = h.ck("C", "pre-pull")
        h.pull("C", "A@v2")
    h.pub("C")  # C@v1
    h.ck("C", "post-publish")
    h.pub("B")  # B@v1
    h.ck("B", "post-publish")
    d_pre_b = h.ck("D", "pre-pull")
    h.pull("D", "B@v1")
    h.ck("D", "pre-pull")
    h.pull("D", "C@v1")
    h.pub("D")  # D@v1
    return h, {"B": b_pre, "C": c_pre, "D": d_pre_b}


def test_s2_harness_fault_rolls_back_b_and_d_only():
    h, pre = harness_fault_history()
    plan = plan_semantic("A@v2", h.log.active())
    assert plan.affected == {"B", "D"}
    assert plan.targets["B"] == pre["B"]  # right before B pulled A@v2
    assert plan.targets["D"] == pre["D"]  # right before D pulled B@v1 (keeps its earlier A@v1 pull)
    assert plan.blocked == {"A@v2", "B@v1", "D@v1"}
    assert plan.notify == {"A": FIX_FORWARD}
    assert plan.hold == {"B": {"A"}, "D": {"B"}}
    assert plan.order == ["A", "B", "D"]
    assert_order_respects_hold(plan)


def test_s1_fault_in_b_rolls_back_only_d():
    h, pre = harness_fault_history()
    plan = plan_semantic("B@v1", h.log.active())
    assert plan.affected == {"D"}
    assert plan.targets["D"] == pre["D"]
    assert plan.notify == {"B": FIX_FORWARD}
    assert plan.hold == {"D": {"B"}}


def test_s3_b_and_c_both_pulled_bad():
    h, pre = harness_fault_history(c_pulls_bad=True)
    plan = plan_semantic("A@v2", h.log.active())
    assert plan.affected == {"B", "C", "D"}
    assert plan.targets["C"] == pre["C"]
    assert plan.hold["D"] == {"B", "C"}
    assert plan.order[0] == "A" and plan.order[-1] == "D"


def test_rollback_policy_also_restores_the_producer():
    h, _ = harness_fault_history()
    plan = plan_semantic("A@v2", h.log.active(), producer_policy=ROLLBACK)
    assert plan.affected == {"A", "B", "D"}
    # A goes back to its post-publish checkpoint after v1, i.e. before it published v2.
    a_v2 = next(p for p in h.log.publishes("A") if p.version == "A@v2")
    assert plan.targets["A"].seq < a_v2.seq
    assert plan.notify == {}


def test_later_versions_of_faulty_producer_are_blocked():
    h, _ = harness_fault_history()
    h.pub("A")  # A@v3, built on the same (buggy) code
    assert "A@v3" in plan_semantic("A@v2", h.log.active()).blocked
    assert "A@v3" not in plan_semantic("A@v2", h.log.active(), taint_later_versions=False).blocked


def test_s4_crash_with_post_publish_checkpoint_does_not_cascade():
    h, _ = harness_fault_history()
    h.ck("B", "manual")
    plan = plan_crash("B", h.log.active())
    assert plan.affected == {"B"}
    assert plan.blocked == frozenset()


def test_crash_without_post_publish_checkpoint_cascades():
    h = History("BD")
    h.pub("B")  # B@v1, no checkpoint afterwards
    pre = h.ck("D", "pre-pull")
    h.pull("D", "B@v1")
    plan = plan_crash("B", h.log.active())
    assert plan.affected == {"B", "D"}
    assert plan.targets["D"] == pre
    assert plan.blocked == {"B@v1"}


def test_s5_finished_agent_is_still_rolled_back():
    h, pre = harness_fault_history()
    h.ck("D", "post-publish")  # D already submitted
    plan = plan_semantic("A@v2", h.log.active())
    assert plan.targets["D"] == pre["D"]


def test_est_lost_cost_orders_independent_agents():
    h = History("ABC")
    h.pub("A")
    b = h.ck("B", "pre-pull", cost=1.0)
    h.pull("B", "A@v1")
    c = h.ck("C", "pre-pull", cost=2.0)
    h.pull("C", "A@v1")
    plan = plan_semantic("A@v1", h.log.active(), current_cost={"A": 5, "B": 9.0, "C": 3.0})
    assert plan.est_lost_cost == {"B": 8.0, "C": 1.0}
    assert plan.order == ["A", "B", "C"]  # A first (upstream); then B (lost 8) before C (lost 1)


def test_missing_init_checkpoint_is_an_error():
    from arcade_bench.recovery.log import EventLog

    log = EventLog()
    log.record_publish("A", "A@v1")
    log.record_pull("B", "A@v1", "A")
    with pytest.raises(ValueError, match="init"):
        plan_semantic("A@v1", log.active())


def test_mutual_pulls_do_not_deadlock_hold():
    h = History("AB")
    h.pub("A")
    h.pub("B")
    h.pull("A", "B@v1")
    h.pull("B", "A@v1")
    h.pub("A")
    h.pub("B")
    plan = plan_semantic("A@v1", h.log.active(), producer_policy=ROLLBACK)
    assert_order_respects_hold(plan)
