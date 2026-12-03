"""Test helpers: a tiny history builder and a brute-force oracle for the greatest consistent cut."""

from __future__ import annotations

from collections import defaultdict
from itertools import product

from arcade_bench.recovery.events import Checkpoint, Publish, Pull
from arcade_bench.recovery.log import EventLog
from arcade_bench.recovery.planner import ROLLBACK

INF = float("inf")


class History:
    """Builds event logs in which every agent starts with an ``init`` checkpoint."""

    def __init__(self, agents):
        self.log = EventLog()
        self._n = defaultdict(int)
        self._v = defaultdict(int)
        for a in agents:
            self.ck(a, "init")

    def ck(self, agent, reason="manual", cost=0.0) -> Checkpoint:
        self._n[agent] += 1
        return self.log.record_checkpoint(agent, f"{agent}-ck{self._n[agent]}", reason=reason, cost=cost)

    def pub(self, agent, paths=()) -> Publish:
        self._v[agent] += 1
        return self.log.record_publish(agent, f"{agent}@v{self._v[agent]}", paths)

    def pull(self, agent, version) -> Pull:
        return self.log.record_pull(agent, version, version.split("@")[0])


def _split(events):
    pubs = [e for e in events if isinstance(e, Publish)]
    pulls = [e for e in events if isinstance(e, Pull)]
    ckpts = defaultdict(list)
    for e in events:
        if isinstance(e, Checkpoint):
            ckpts[e.agent].append(e.seq)
    return pubs, pulls, ckpts


def _greatest_consistent(agents, choices, pubs, pulls, base_bad, extra_ok=lambda r: True):
    consistent = []
    for combo in product(*(choices[a] for a in agents)):
        r = dict(zip(agents, combo))
        if not extra_ok(r):
            continue
        retracted = {p.version for p in pubs if p.seq > r.get(p.agent, INF)}
        badset = base_bad | retracted
        if any(p.seq < r.get(p.agent, INF) and p.version in badset for p in pulls):
            continue
        consistent.append(r)
    assert consistent, "the all-init cut should always be consistent"
    best = {a: max(r[a] for r in consistent) for a in agents}
    assert best in consistent, "consistent cuts must be closed under component-wise max (lattice)"
    return best


def oracle_semantic(bad, events, *, producer_policy, taint_later_versions):
    pubs, pulls, ckpts = _split(events)
    agents = sorted(ckpts)
    choices = {a: [INF] + sorted(ckpts[a], reverse=True) for a in agents}
    bad_pub = next((p for p in pubs if p.version == bad), None)
    base_bad = {bad}
    if bad_pub and taint_later_versions:
        base_bad |= {p.version for p in pubs if p.agent == bad_pub.agent and p.seq > bad_pub.seq}

    def ok(r):
        return not (producer_policy == ROLLBACK and bad_pub and not r[bad_pub.agent] < bad_pub.seq)

    return _greatest_consistent(agents, choices, pubs, pulls, base_bad, ok)


def oracle_crash(agent, events):
    pubs, pulls, ckpts = _split(events)
    agents = sorted(ckpts)
    choices = {a: [INF] + sorted(ckpts[a], reverse=True) for a in agents}
    choices[agent] = sorted(ckpts[agent], reverse=True)  # the crashed agent must restore
    return _greatest_consistent(agents, choices, pubs, pulls, set())


def assert_plan_matches(plan, cut):
    for a, s in cut.items():
        if s == INF:
            assert a not in plan.targets, f"{a} should keep running, plan restores it to {plan.targets[a]}"
        else:
            assert a in plan.targets, f"{a} must restore to seq {s}"
            assert plan.targets[a].seq == s, f"{a}: plan seq {plan.targets[a].seq} != oracle seq {s}"


def assert_order_respects_hold(plan):
    assert set(plan.order) == set(plan.targets) | set(plan.notify)
    pos = {a: i for i, a in enumerate(plan.order)}
    for a, ups in plan.hold.items():
        for b in ups:
            assert pos[b] < pos[a], f"{b} must resume before {a}"
