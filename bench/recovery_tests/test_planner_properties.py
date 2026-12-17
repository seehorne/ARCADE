"""Property tests: the planner must equal the brute-force greatest consistent cut on random histories."""

import pytest

pytest.importorskip("hypothesis")

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from arcade_bench.recovery.planner import FIX_FORWARD, ROLLBACK, plan_crash, plan_semantic
from recovery_tests.helpers import History, assert_order_respects_hold, assert_plan_matches, oracle_crash, oracle_semantic

AGENTS = "ABCD"
SETTINGS = settings(max_examples=300, deadline=None, suppress_health_check=[HealthCheck.too_slow])


def random_ops(draw, h: History, agents: str, n_ops: int) -> None:
    for _ in range(n_ops):
        kind = draw(st.sampled_from(["ck", "pub", "pull", "pull"]))
        a = draw(st.sampled_from(agents))
        if kind == "ck":
            h.ck(a)
        elif kind == "pub":
            h.pub(a)
        else:
            versions = [p.version for p in h.log.publishes() if p.agent != a and p.version not in h.log.blocked]
            if versions:
                h.pull(a, draw(st.sampled_from(versions)))


@st.composite
def histories(draw):
    agents = AGENTS[: draw(st.integers(2, 4))]
    h = History(agents)
    random_ops(draw, h, agents, draw(st.integers(1, 22)))
    return h, agents


@given(data=st.data())
@SETTINGS
def test_semantic_plan_equals_oracle(data):
    h, _ = data.draw(histories())
    versions = [p.version for p in h.log.publishes()]
    if not versions:
        return
    bad = data.draw(st.sampled_from(versions))
    policy = data.draw(st.sampled_from([FIX_FORWARD, ROLLBACK]))
    later = data.draw(st.booleans())
    events = h.log.active()

    plan = plan_semantic(bad, events, producer_policy=policy, taint_later_versions=later)
    assert_plan_matches(plan, oracle_semantic(bad, events, producer_policy=policy, taint_later_versions=later))
    assert bad in plan.blocked
    assert_order_respects_hold(plan)


@given(data=st.data())
@SETTINGS
def test_crash_plan_equals_oracle(data):
    h, agents = data.draw(histories())
    crashed = data.draw(st.sampled_from(agents))
    events = h.log.active()
    plan = plan_crash(crashed, events)
    assert_plan_matches(plan, oracle_crash(crashed, events))
    assert_order_respects_hold(plan)


@given(data=st.data())
@SETTINGS
def test_replanning_after_apply_is_a_noop(data):
    """Idempotence: once a plan is applied, the same fault needs no further rollback."""
    h, _ = data.draw(histories())
    versions = [p.version for p in h.log.publishes()]
    if not versions:
        return
    bad = data.draw(st.sampled_from(versions))
    policy = data.draw(st.sampled_from([FIX_FORWARD, ROLLBACK]))
    h.log.apply_plan(plan_semantic(bad, h.log.active(), producer_policy=policy))
    again = plan_semantic(bad, h.log.active(), producer_policy=policy)
    assert again.targets == {}


@given(data=st.data())
@SETTINGS
def test_second_fault_after_recovery_equals_oracle(data):
    """Two faults in a row: the second plan only sees the active (non-retracted) timeline (PLAN D7)."""
    h, agents = data.draw(histories())
    versions = [p.version for p in h.log.publishes()]
    if not versions:
        return
    h.log.apply_plan(plan_semantic(data.draw(st.sampled_from(versions)), h.log.active()))
    random_ops(data.draw, h, agents, data.draw(st.integers(1, 12)))  # the recovered timeline continues
    live = [p.version for p in h.log.publishes() if p.version not in h.log.blocked]
    if not live:
        return
    bad2 = data.draw(st.sampled_from(live))
    events = h.log.active()
    plan = plan_semantic(bad2, events)
    assert_plan_matches(plan, oracle_semantic(bad2, events, producer_policy=FIX_FORWARD, taint_later_versions=True))
